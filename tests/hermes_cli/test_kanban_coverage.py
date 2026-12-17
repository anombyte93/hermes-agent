"""Coverage lifetime and the success boundary of stranded delivery."""
import json
import time

import pytest

from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from hermes_cli import kanban_coverage as coverage, kanban_db as kb, kanban_db_connect as db


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "HERMES_HOME", "HERMES_KANBAN_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_KANBAN_DISPATCH_IN_GATEWAY"):
        monkeypatch.delenv(key, raising=False)
    kb.create_board("reports")


def test_gateway_covers_every_board_only_during_ownership(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {"dispatch_in_gateway": True}})
    gateway = GatewayKanbanWatchersMixin()
    assert not coverage.has_dispatcher("reports")
    assert gateway._kanban_dispatcher_boot()
    try:
        assert coverage.has_dispatcher("default") and coverage.has_dispatcher("reports")
        kb.create_board("new")
        assert coverage.has_dispatcher("new")
    finally:
        gateway._release_kanban_dispatcher_lock()
    assert not coverage.has_dispatcher("default") and not coverage.has_dispatcher("reports")


def test_failed_delivery_retries_then_stays_quiet(monkeypatch):
    from tools import send_message_tool
    with db.connect_closing(board="reports") as conn:
        tid = kb.create_task(conn, title="private")
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (int(time.time()) - 601, tid))
        conn.commit()
    sent = []

    def send(args):
        sent.append(args)
        return json.dumps({"success": len(sent) > 1})

    monkeypatch.setattr(send_message_tool, "send_message_tool", send)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"kanban": {"stranded_notify": {"*": "telegram:42"}}})
    coverage.notify_stranded()
    coverage.notify_stranded()
    coverage.notify_stranded()
    assert len(sent) == 2 and sent[0] == sent[1]
    assert sent[0]["target"] == "telegram:42" and tid in sent[0]["message"]
