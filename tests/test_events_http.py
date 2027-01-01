from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.adapters.errors import AuditReadUnavailable


def test_list_events_audit_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOL_SERVER_CONFIG_SOURCE", "file")
    from main import list_events

    app = FastAPI()
    app.get("/api/events")(list_events)
    with patch("main.get_app_container") as container:
        store = container.return_value.resolve.return_value
        store.list.side_effect = AuditReadUnavailable("internal detail")
        response = TestClient(app).get("/api/events?cursor=42&outcome=OK")
        store.list.assert_called_once_with(before="42", limit=100, filters={"outcome": "OK"})
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "TALOS_AUDIT_UNAVAILABLE"}}
