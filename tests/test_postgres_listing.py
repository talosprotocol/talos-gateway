from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from src.adapters.errors import AuditReadUnavailable
from src.adapters.postgres_store import PostgresAuditStore


@pytest.fixture
def reader() -> Iterator[tuple[PostgresAuditStore, MagicMock]]:
    store = object.__new__(PostgresAuditStore)
    with patch.object(store, "_get_cursor") as connection:
        yield store, connection.return_value.__enter__.return_value


def test_query_failure_and_retry_keep_cursor_and_filters(reader: tuple[PostgresAuditStore, MagicMock]) -> None:
    store, cursor = reader
    cursor.execute.side_effect = [RuntimeError("unavailable"), None]
    cursor.fetchall.return_value = []
    filters = {"session_id": "s1", "outcome": "OK"}
    with pytest.raises(AuditReadUnavailable) as error:
        store.list(before="b", limit=20, filters=filters)
    assert isinstance(error.value.__cause__, RuntimeError)
    cursor.fetchall.assert_not_called()

    result = store.list(before="b", limit=20, filters=filters)
    failed, retried = cursor.execute.call_args_list
    assert failed == retried
    assert retried.args[1] == ["b", "s1", "OK", 20]
    assert result.events == []
    assert result.next_cursor is None


def test_genuine_empty_history(reader: tuple[PostgresAuditStore, MagicMock]) -> None:
    store, cursor = reader
    cursor.fetchall.return_value = []
    result = store.list()
    assert result.events == []
    assert result.next_cursor is None
    cursor.execute.assert_called_once()
