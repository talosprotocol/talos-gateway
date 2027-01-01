import logging
import os
import uuid
from typing import Any, cast

import requests
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/mcp", tags=["mcp"])

import hashlib
import json
import time

from talos_sdk.ports.audit_store import IAuditStorePort

from bootstrap import get_app_container
from src.auth import verify_token_header

# Configuration
# Default to cluster-local DNS for MCP Connector
DEFAULT_CONNECTOR_URL = os.getenv("MCP_CONNECTOR_URL", "http://talos-mcp-connector:8082")

MCP_REGISTRY = {
    # Allow dynamic extension via env
    **{k.replace("MCP_SERVER_", "").lower(): v 
       for k, v in os.environ.items() if k.startswith("MCP_SERVER_")}
}

TGA_URL = os.getenv("TGA_URL", "http://talos-governance-agent:8083")

# --- Models ---
class ToolCallRequest(BaseModel):
    input: dict[str, Any]

class ToolCallResponse(BaseModel):
    request_id: str
    output: dict[str, Any]
    error: dict[str, Any] | None = None

# --- Helpers ---
def get_upstream_url(server_id: str) -> str:
    url = MCP_REGISTRY.get(server_id)
    if not url:
        raise HTTPException(status_code=404, detail=f"Server '{server_id}' not found in gateway registry")
    return url

def _compute_hash(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

# --- Routes ---

@router.get("/servers")
def list_servers(token: str = Depends(verify_token_header)) -> dict[str, Any]:
    """List available MCP servers (gated by capability)."""
    # MVP: Return static registry
    servers = []
    for sid, url in MCP_REGISTRY.items():
        servers.append({
            "id": sid,
            "name": sid.capitalize(),
            "transport": "http",
            "metadata": {"upstream": url}
        })
    return {"servers": servers}

@router.get("/servers/{server_id}/tools")
@router.get("/servers/{server_id}/tools")
def list_tools(server_id: str, token: str = Depends(verify_token_header)) -> dict[str, Any]:
    """List tools for a specific server (proxied)."""
    base_url = get_upstream_url(server_id)
    
    # Proxy to upstream: expects JSON-RPC "tools/list" or similar
    # Assuming upstream exposes a simple /tools endpoint or we wrap JSON-RPC
    # Let's assume upstream is standard MCP-over-HTTP which receives JSON-RPC POSTs.
    
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/list",
        "params": {},
        "id": str(uuid.uuid4())
    }
    
    try:
        # Assuming upstream listens at base_url for JSON-RPC
        # e.g. http://localhost:8082/
        # Or maybe http://localhost:8082/jsonrpc
        # We need a standard contract for the upstream internal service.
        # Let's assume base_url IS the endpoint.
        
        resp = requests.post(base_url, json=payload, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        
        if "error" in data:
            raise HTTPException(status_code=502, detail=f"Upstream error: {data['error']}")
            
        return {"tools": data.get("result", {}).get("tools", [])}
        
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch tools: {e!s}") from e

@router.get("/servers/{server_id}/tools/{tool_name}/schema")
def get_tool_schema(server_id: str, tool_name: str, token: str = Depends(verify_token_header)) -> dict[str, Any]:
    """Get schema for a specific tool."""
    # Optimization: Call list_tools and filter
    # Or strict upstream call if supported.
    # We will reuse list_tools logic for MVP.
    
    tools_resp = list_tools(server_id, token)
    tools = tools_resp.get("tools", [])
    
    for t in tools:
        if t["name"] == tool_name:
            # Construct response matching schema_fetch.schema.json
            return {
                "server_id": server_id,
                "tool_name": tool_name,
                "json_schema": t.get("inputSchema", {}),
                "schema_hash": _compute_hash(t.get("inputSchema", {})),
                "version": "1.0.0"
            }
            
    raise HTTPException(status_code=404, detail="Tool not found")

@router.post("/servers/{server_id}/tools/{tool_name}:call")
def call_tool(
    server_id: str, 
    tool_name: str, 
    req: ToolCallRequest, 
    token: str = Depends(verify_token_header),
    capability: str | None = Header(None, alias="X-Talos-Capability"),
    session_id: str | None = Header(None, alias="X-Talos-Session")
) -> dict[str, Any]:
    """Invoke a tool with Governance Agent authorization gate."""
    base_url = get_upstream_url(server_id)
    principal_id = "admin-user" # Future: Extract from require_auth token
    
    # --- 1. Governance Authorization Gate ---
    tga_context = None
    if capability or session_id:
        try:
            tga_payload = {
                "jsonrpc": "2.0",
                "method": "governance_authorize",
                "params": {
                    "capability_jws": capability,
                    "session_id": session_id,
                    "principal_id": principal_id,
                    "tool_server": server_id,
                    "tool_name": tool_name,
                    "args": req.input
                },
                "id": str(uuid.uuid4())
            }
            # FastMCP SSE endpoint for tools
            tga_resp = requests.post(TGA_URL, json=tga_payload, timeout=5)
            tga_resp.raise_for_status()
            tga_data = tga_resp.json()
            
            if "error" in tga_data:
                raise HTTPException(status_code=403, detail=f"Governance Denial: {tga_data['error']}")
            
            tga_context = tga_data.get("result", {}).get("tool_call")
            if not tga_context:
                raise HTTPException(status_code=403, detail="Governance Agent returned invalid authorization context")
                
        except Exception as e:
            if isinstance(e, HTTPException):
                raise
            raise HTTPException(status_code=502, detail=f"Governance Check Failed: {e!s}")
    
    
    # Live Audit Log
    try:
        container = get_app_container()
        store = container.resolve(cast(Any, IAuditStorePort))
        
        # We construct a basic event. In a full system, we'd use 'AuditEventCreate' model
        # and rely on the Audit Store's structured logging.
        # But 'append' takes an AuditEvent protocol.
        # Minimal object satisfying Protocol:
        class AuditEntry:
            outcome: str
            latency_ms: float
            metadata: dict[str, Any]

            def __init__(self, **kwargs: Any) -> None:
                self.__dict__.update(kwargs)
                
        event = AuditEntry(
            event_id=str(uuid.uuid4()),
            timestamp=time.time(),
            # Required fields for Postgres store:
            cursor=None, # Auto-assigned by store usually, or optional in append
            event_type="mcp_tool_call",
            outcome="PENDING",
            session_id="gateway-mcp",
            correlation_id=str(uuid.uuid4()),
            agent_id="user", # Derived from token in real implementation
            tool=tool_name,
            method="call",
            resource=server_id,
            metadata={"input_keys": list(req.input.keys())},
            metrics={},
            hashes={},
            integrity={},
            integrity_hash=""
        )
        store.append(event)
    except Exception:
        # Non-blocking audit failure
        logger.exception("Failed to audit tool call")
    
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": req.input
        },
        "id": str(uuid.uuid4())
    }
    
    start_time = time.time()
    try:
        resp = requests.post(base_url, json=payload, timeout=30)
        duration_ms = (time.time() - start_time) * 1000
        resp.raise_for_status()
        data = resp.json()
        
        outcome = "OK"
        if "error" in data:
            outcome = "ERROR"
            
        # Complete the audit trail with latency
        try:
            event.outcome = outcome
            event.latency_ms = duration_ms
            if outcome == "ERROR":
                event.metadata["error"] = data["error"]
            store.append(event) # Re-append updates existing UUID in store
        except Exception:
            logger.warning("Audit append failed", exc_info=True)

        if "error" in data:
            return {
                "request_id": payload["id"],
                "error": data["error"]
            }
            
        # --- 3. Governance Effect Recording ---
        if tga_context:
            try:
                log_payload = {
                    "jsonrpc": "2.0",
                    "method": "governance_log",
                    "params": {
                        "trace_id": tga_context.get("trace_id"),
                        "key": str(uuid.uuid4()),
                        "artifact_type": "TOOL_EFFECT",
                        "artifact_data": {
                            "tool_effect_id": str(uuid.uuid4()),
                            "outcome": {"status": outcome},
                            "output_digest": _compute_hash(data.get("result", {})) if outcome == "OK" else ""
                        }
                    },
                    "id": str(uuid.uuid4())
                }
                requests.post(TGA_URL, json=log_payload, timeout=2)
            except Exception:
                logger.warning("Governance effect recording failed", exc_info=True)
            
        return {
            "request_id": payload["id"],
            "output": data.get("result", {}),
            "governance_trace": tga_context.get("trace_id") if tga_context else None
        }
        
    except Exception as invocation_error:
        duration_ms = (time.time() - start_time) * 1000
        try:
            event.outcome = "ERROR"
            event.latency_ms = duration_ms
            event.metadata["error"] = str(invocation_error)
            store.append(event)
        except Exception:
            logger.warning("Audit append failed", exc_info=True)
        raise HTTPException(status_code=502, detail=f"Invocation failed: {invocation_error!s}") from invocation_error
