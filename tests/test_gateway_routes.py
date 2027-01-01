import asyncio
from unittest.mock import patch

import pytest


def test_chat_tool_returns_result_after_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOL_SERVER_CONFIG_SOURCE", "file")
    from main import ChatRequest, chat_tool

    req = ChatRequest(session_id="test", model="test", messages=[{}])
    result = {"reply": "ok"}
    with (
        patch("main.get_app_container"),
        patch("main.verify_capability", return_value=True),
        patch("main.invoke_connector_chat", return_value={"result": result}),
        patch("main.emit_audit_event") as emit,
    ):
        assert asyncio.run(chat_tool(req)) == result
    assert [call.kwargs["event_type"] for call in emit.await_args_list] == [
        "CHAT_REQUEST_RECEIVED",
        "CHAT_TOOL_CALL",
        "CHAT_TOOL_RESULT",
        "CHAT_RESPONSE_SENT",
    ]


def test_governance_logs_forward_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOL_SERVER_CONFIG_SOURCE", "file")
    from src.routers.admin import get_governance_logs

    result = {"entries": [{"trace_id": "t1"}]}
    with patch("requests.post") as post:
        post.return_value.json.return_value = {"result": result}
        assert asyncio.run(get_governance_logs("t1", 7, "test")) == result
    post.return_value.raise_for_status.assert_called_once()
    assert post.call_args.kwargs["json"]["params"] == {"trace_id": "t1", "limit": 7}
