"""Real CLI routing, real dispatcher locks, disposable board stores. No outbound sends."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
from hermes_cli import kanban as cli, kanban_db as kb, kanban_db_connect as db, kanban_db_dispatch as dispatch


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "HERMES_HOME", "HERMES_KANBAN_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_BIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "first")
    kb.init_db()
    kb.create_board("other")
    return tmp_path


def command(*args):
    parser = argparse.ArgumentParser()
    cli.build_parser(parser.add_subparsers())
    return cli.kanban_command(parser.parse_args(["kanban", *args]))


@contextmanager
def live(board):
    suffix = "" if board == "default" else f"-{board}"
    handle, state = _acquire_singleton_lock(kb.kanban_home() / "kanban" / f".dispatcher{suffix}.lock")
    assert state == "held"
    now = time.time()  # match the simulated clock in the strict-age tests
    os.utime(handle.name, (now, now))
    try:
        yield
    finally:
        _release_singleton_lock(handle)


def ids(board):
    with db.connect_closing(board=board) as conn:
        return {r[0] for r in conn.execute("SELECT id FROM tasks")}


def test_refuses_before_insert_even_with_default_dispatch_and_stale_named_lock(capsys):
    with live("other"):
        assert command("--board", "other", "create", "covered", "--json") == 0
    before = ids("other")
    capsys.readouterr()
    with live("default"):
        assert command("--board", "other", "create", "lost", "--assignee", "coder", "--json") != 0
    err = capsys.readouterr().err
    assert all(word in err for word in ("other", "dispatcher", "--board", "--allow-undispatched"))
    assert ids("other") == before
    assert command("create", "default also needs coverage") != 0
    assert not ids("default")


def test_deliberate_parking(capsys):
    assert command("--board", "other", "create", "park", "--allow-undispatched", "--json") == 0
    assert ids("other") == {json.loads(capsys.readouterr().out)["id"]}


def test_switch_warns(capsys):
    assert command("boards", "switch", "other") == 0
    err = capsys.readouterr().err
    assert "other" in err and "dispatcher" in err


@pytest.mark.parametrize("pin", ["HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB"])
def test_every_implicit_nondefault_including_worker_pins(pin, monkeypatch, capsys):
    monkeypatch.setenv(pin, "other" if pin.endswith("BOARD") else str(kb.kanban_db_path("other")))
    with live("other"):
        for title in ("one", "two"):
            assert command("create", title, "--json") == 0
            out, err = capsys.readouterr()
            assert json.loads(out)["id"] in ids("other")
            assert "board 'other'" in err
        assert command("--board", "other", "create", "explicit", "--json") == 0
        assert not capsys.readouterr().err


@pytest.mark.parametrize("expire", ["age", "session"])
def test_expiry_routes_only_implicit_creates_to_default(expire, monkeypatch, capsys):
    with live("default"), live("other"):
        assert command("boards", "switch", "other") == 0
        capsys.readouterr()
        assert command("create", "fresh", "--json") == 0
        assert json.loads(capsys.readouterr().out)["id"] in ids("other")
        if expire == "age":
            then = time.time() - 86401
            os.utime(kb.current_board_path(), (then, then))
        else:
            monkeypatch.setenv("HERMES_SESSION_ID", "next")
        assert command("create", "expired", "--json") == 0
        out, err = capsys.readouterr()
        assert json.loads(out)["id"] in ids("default")
        assert "default" in err and "other" in err
        assert ("expired" in err) == (expire == "age")
        assert ("board switch is per terminal session" in err) == (expire == "session")
        assert command("--board", "other", "create", "explicit", "--json") == 0
        assert json.loads(capsys.readouterr().out)["id"] in ids("other")


def seed(board="other"):
    with db.connect_closing(board=board) as conn:
        result = []
        for age, status in [(601, "ready"), (602, "todo"), (600, "ready"), (900, "blocked")]:
            tid = kb.create_task(conn, title="private title")
            conn.execute("UPDATE tasks SET status=?,created_at=?,block_reason=? WHERE id=?",
                         (status, int(time.time()) - age, "held" if status == "blocked" else None, tid))
            result.append(tid)
        conn.commit()
        return result


def test_diagnostics_strict_age_status_and_board(monkeypatch, capsys):
    monkeypatch.setattr(time, "time", lambda: 1800000000)
    ready, todo, *_ = seed()

    def flagged(*args):
        assert command("--board", "other", "diagnostics", "--json", *args) == 0
        return {r["task_id"] for r in json.loads(capsys.readouterr().out)
                if any(d["kind"] == "no_dispatcher" and "other" in d["detail"] for d in r["diagnostics"])}

    assert flagged() == {ready, todo}
    assert flagged("--task", todo) == {todo}
    with live("other"):
        assert not flagged()


def test_auto_notify_once_on_default_ticks_without_touching_cards(monkeypatch):
    from tools import send_message_tool
    clock = [1800000000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(dispatch.signal, "signal", lambda *a: None)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._kanban_config_readonly", lambda: {"stranded_notify": {"other": "telegram:42"}})
    sent = []

    def record(args):
        sent.append((args["target"], args["message"], threading.get_ident()))
        return json.dumps({"success": True})

    monkeypatch.setattr(send_message_tool, "send_message_tool", record)
    from hermes_cli import kanban_coverage
    kanban_coverage.baseline_stranded()  # simulate installation before the incident
    ready, todo, young, blocked = seed()
    with db.connect_closing(board="other") as conn:
        before = list(conn.iterdump())
    stop = threading.Event()
    ticks = []

    def advance(_):
        ticks.append(len(sent))
        if len(ticks) == 4:
            stop.set()
        clock[0] += 450

    with live("default"):
        dispatch.run_daemon(interval=0, stop_event=stop, on_tick=advance)
        assert ticks == [1, 1, 2, 2]
        stop.clear()
        dispatch.run_daemon(interval=0, stop_event=stop, on_tick=lambda _: stop.set())
    assert len(sent) == 2
    assert all(target == "telegram:42" and "other" in msg and "dispatcher" in msg for target, msg, _ in sent)
    assert all(tid != threading.get_ident() for _, _, tid in sent)
    text = "\n".join(msg for _, msg, _ in sent)
    assert all(text.count(tid) == 1 for tid in (ready, todo, young))
    assert young in sent[1][1] and blocked not in text and "private title" not in text
    with db.connect_closing(board="other") as conn:
        assert list(conn.iterdump()) == before


def test_stranded_report_is_read_only_and_pins_stay_local(monkeypatch, capsys):
    monkeypatch.setattr(time, "time", lambda: 1800000000)
    ready, todo, *_ = seed()
    seed("default")
    with live("default"):
        assert command("diagnostics", "--stranded", "--json") == 0
        rows = json.loads(capsys.readouterr().out)
        assert {(r["board"], r["task_id"]) for r in rows} == {("other", ready), ("other", todo)}
        monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path("default")))
        assert command("diagnostics", "--stranded", "--json") == 0
        assert json.loads(capsys.readouterr().out) == []


def test_real_standalone_daemon_advertises_only_while_running(monkeypatch):
    monkeypatch.setattr(dispatch.signal, "signal", lambda *a: None)
    stop = threading.Event()
    seen = []

    def check(_):
        stop.set()
        seen.append(command("--board", "other", "create", "covered"))

    with kb.scoped_current_board("other"):
        dispatch.run_daemon(interval=0, stop_event=stop, on_tick=check)
    assert seen == [0]
    assert command("--board", "other", "create", "uncovered") != 0


@pytest.mark.parametrize("no_fallback", [True, False])
def test_worker_uses_dispatcher_parser_not_workspace_copy(home, monkeypatch, no_fallback):
    # A worker can be assigned a worktree of Hermes *older* than its dispatcher.
    old = home / "work" / "hermes_cli"
    old.mkdir(parents=True)
    (old / "__init__.py").touch()
    (old / "main.py").write_text("import sys\nsys.exit('hermes: error: unrecognized arguments: --no-fallback')\n")
    monkeypatch.setenv("PATH", str(home))  # shim-less service, not the developer's hermes
    with db.connect_closing() as conn:
        task = kb.get_task(conn, kb.create_task(conn, title="worker", assignee="default", no_fallback=no_fallback))
    assert task is not None
    argv = dispatch._worker_argv(task, "default", str(home))
    assert ("--no-fallback" in argv) == no_fallback
    # Unknown sentinel forces real argparse to stop before the agent can start.
    result = subprocess.run([*argv, "--parse-probe-only"], cwd=old.parent, timeout=30, text=True,
                            capture_output=True, env={"HOME": str(home), "HERMES_HOME": str(home),
                                                      "PYTHONPATH": str(old.parent), "PATH": os.defpath})
    assert "unrecognized arguments: --parse-probe-only" in result.stderr, result.stderr
    assert result.returncode == 2
