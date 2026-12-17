"""The default daemon has no messaging platforms. Exercise a real stdin hook."""
import asyncio
import json
import os
import sqlite3
import sys
import threading
import time
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    for key in ("HOME", "HERMES_HOME", "HERMES_KANBAN_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_KANBAN_DISPATCH_IN_GATEWAY"):
        monkeypatch.delenv(key, raising=False)
    kb.init_db()
    kb.create_board("other")
    return tmp_path


def seed(slug, count=1):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    with db.connect_closing(board=slug) as conn:
        ids = [kb.create_task(conn, title="private title") for _ in range(count)]
        conn.execute("UPDATE tasks SET created_at=1")
        conn.commit()
    return ids


def test_command_gets_one_bounded_digest_outside_receipt_transaction(home, monkeypatch):
    from hermes_cli import kanban_coverage as coverage
    output = home / "alerts"
    hook = home / "hook.py"
    hook.write_text(
        "import sqlite3, sys, pathlib\n"
        "with sqlite3.connect(sys.argv[1], timeout=0) as db:\n"
        "    db.execute('BEGIN IMMEDIATE')\n"
        "    out = pathlib.Path(sys.argv[2])\n"
        "    with out.open('a') as f: f.write(sys.stdin.read()+'\\n')\n"
        "    sys.exit(int(len(out.read_text().splitlines()) == 1))\n"
    )
    command = [sys.executable, str(hook), str(home / "kanban" / "stranded-notices.db"), str(output)]
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"kanban": {"stranded_alert": {"command": command}}})
    monkeypatch.setattr(coverage, "_owner_target", lambda *_: None)
    seed("default", 101)
    seed("other", 101)
    for _ in range(3):
        coverage.notify_stranded()
    assert output.exists(), "no hook invocation"
    first, retry = output.read_text().splitlines()
    assert first == retry and "private title" not in first
    digest = json.loads(first)
    assert digest["total"] == 202 and 0 < len(digest["alerts"]) <= 100
    assert len(digest["message"]) <= 1800 and "dispatcher" in digest["message"]
    assert "default" in digest["message"] and "other" in digest["message"]


def test_failed_hook_logs_exit_code_and_only_stderr_tail(monkeypatch, caplog):
    from hermes_cli import kanban_coverage as coverage
    tail = "x" * 479 + " HTTP 422 robotic-dump"
    command = [sys.executable, "-c", f"import sys; print('discard' + {tail!r}, file=sys.stderr); sys.exit(7)"]
    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda: {"kanban": {"stranded_alert": {"command": command}}})
    seed("default")
    coverage.notify_stranded()
    assert any("exited 7" in r.message and r.message.endswith(tail[-500:]) for r in caplog.records)
    assert "discard" not in caplog.text and tail[-501:] not in caplog.text
    assert "will retry" in caplog.text


@pytest.mark.parametrize("recover", [False, True])
def test_fallback_timeout_releases_scan_lock_without_reposting(monkeypatch, home, caplog, recover):
    from hermes_cli import kanban_coverage as coverage
    from tools import send_message_tool
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def send(args):
        calls.append(args)
        entered.set()
        release.wait(10)
        return '{"success":true}'

    def scan():
        coverage.notify_stranded()
        done.set()

    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda: {"kanban": {"stranded_notify": {"*": "telegram:42"}}})
    monkeypatch.setattr(send_message_tool, "send_message_tool", send)
    monkeypatch.setattr(coverage, "FALLBACK_TIMEOUT", 0.1, raising=False)
    tid, = seed("other")
    worker = threading.Thread(target=scan, daemon=True)
    worker.start()
    try:
        assert entered.wait(3) and done.wait(3)
        assert "timed out" in caplog.text
        with sqlite3.connect(home / "kanban" / "stranded-notices.db") as db:
            assert not db.execute("SELECT task_id FROM sent").fetchall()
        coverage.notify_stranded()  # still in flight
    finally:
        release.set()
        worker.join(3)
    if recover:
        with monkeypatch.context() as context:
            context.setattr(coverage, "has_dispatcher", lambda board: True)
            coverage.notify_stranded()  # this incident ended before we saw the late success
        monkeypatch.setattr(coverage, "FALLBACK_TIMEOUT", 3)
        coverage.notify_stranded()
        assert len(calls) == 2 and tid in calls[1]["message"]
        return
    # A late success should be collected, not repeated. A new card in the
    # same batch was never posted and must not inherit that receipt.
    new, = seed("other")
    monkeypatch.setattr(coverage, "FALLBACK_TIMEOUT", 3)
    coverage.notify_stranded()
    with sqlite3.connect(home / "kanban" / "stranded-notices.db") as db:
        assert db.execute("SELECT task_id FROM sent").fetchall() == [(tid,)]
    assert len(calls) == 1
    coverage.notify_stranded()
    assert len(calls) == 2 and new in calls[1]["message"] and tid not in calls[1]["message"]


def test_first_daemon_scan_baselines_once_then_only_reports_new_cards(monkeypatch, home):
    from hermes_cli import kanban_db_dispatch as dispatch
    from tools import send_message_tool
    messages = []
    monkeypatch.setattr(dispatch.signal, "signal", lambda *_: None)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"kanban": {"stranded_notify": {"*": "telegram:42"}}})
    monkeypatch.setattr(send_message_tool, "send_message_tool", lambda args: messages.append(args["message"]) or '{"success":true}')

    def restart():
        stop = threading.Event()
        dispatch.run_daemon(interval=0, stop_event=stop, on_tick=lambda _: stop.set())

    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")  # standalone service pin, not a worker
    old, = seed("other")
    restart()
    assert not messages
    with sqlite3.connect(home / "kanban" / "stranded-notices.db") as receipts:
        assert receipts.execute("SELECT task_id FROM sent").fetchall() == [(old,)]
    new, = seed("other")
    restart()
    restart()
    assert len(messages) == 1 and old not in messages[0] and new in messages[0]


def test_gateway_dispatch_loop_scans_once_per_interval_and_pause_withdraws_coverage(monkeypatch):
    from gateway import kanban_watchers as watchers
    from hermes_cli import kanban_coverage as coverage
    gateway = watchers.GatewayKanbanWatchersMixin()
    gateway._running = True
    scans, live = [], []
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {"dispatch_in_gateway": True}})
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(watchers, "_kanban_dispatch_allowed", lambda: len(live) < 1)
    monkeypatch.setattr(coverage, "notify_stranded", lambda: scans.append(threading.get_ident()))

    async def tick(_):
        live.append(coverage.has_dispatcher("other"))
        gateway._running = len(live) < 2

    monkeypatch.setattr(gateway, "_sleep_between_ticks", tick)
    try:
        asyncio.run(gateway._kanban_dispatcher_watcher())
    finally:
        gateway._release_kanban_dispatcher_lock()
    assert len(scans) == 1 and scans[0] != threading.get_ident()
    assert live == [True, False]


def test_gateway_keeps_dispatching_and_refreshing_heartbeat_during_hung_scan(monkeypatch):
    from gateway import kanban_watchers as watchers
    from hermes_cli import kanban_coverage as coverage
    gateway = watchers.GatewayKanbanWatchersMixin()
    gateway._running = True
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    ticks = []

    def hung_scan():
        entered.set()
        release.wait(5)  # fail safely even if the watcher waits for this call
        finished.set()

    def dispatch(_):
        ticks.append((entered.is_set(), finished.is_set(), coverage.has_dispatcher("other")))
        coverage.heartbeat(coverage.gateway_lock(), active=False)  # require the next tick to renew it
        return []

    async def next_tick(_):
        gateway._running = len(ticks) < 2

    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {"dispatch_in_gateway": True}})
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(watchers, "_kanban_dispatch_allowed", lambda: True)
    monkeypatch.setattr(coverage, "scan_stranded", hung_scan)
    monkeypatch.setattr(watchers._KanbanDispatcher, "tick_once", dispatch)
    monkeypatch.setattr(gateway, "_sleep_between_ticks", next_tick)
    try:
        asyncio.run(gateway._kanban_dispatcher_watcher())
        assert ticks == [(True, False, True)] * 2
    finally:
        release.set()
        gateway._release_kanban_dispatcher_lock()
        assert finished.wait(5)


def test_recovery_rearms_only_observed_boards(monkeypatch):
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    from hermes_cli import kanban_coverage as coverage
    first, = seed("default")
    second, = seed("other")
    sent = []
    monkeypatch.setattr(coverage, "_deliver", lambda rows: sent.append({r["task_id"] for r in rows}) or rows)
    coverage.notify_stranded()
    handle, state = _acquire_singleton_lock(coverage.board_lock("other"))
    assert state == "held"
    try:
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "other")
        coverage.notify_stranded()
    finally:
        _release_singleton_lock(handle)
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    coverage.notify_stranded()
    coverage.notify_stranded()
    assert sent == [{first, second}, {second}]


def test_hung_holder_is_not_live_and_transient_contention_is_rechecked(monkeypatch):
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    from hermes_cli import kanban_coverage as coverage
    path = coverage.board_lock("other")
    handle, state = _acquire_singleton_lock(path)
    assert state == "held"
    try:
        old = time.time() - 3600
        os.utime(path, (old, old))
        assert not coverage.has_dispatcher("other")
        path.touch()
        assert coverage.has_dispatcher("other")
        original = coverage._held
        checks = []

        def contended_once(probe):
            checks.append(probe)
            return len(checks) == 1 and original(probe)

        monkeypatch.setattr(coverage, "_held", contended_once)
        assert not coverage.has_dispatcher("other")
        assert checks.count(path) >= 2
    finally:
        _release_singleton_lock(handle)
