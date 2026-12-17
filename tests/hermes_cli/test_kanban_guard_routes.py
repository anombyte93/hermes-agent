"""Cross-surface invariants for worker admission, expiry and review dispatch."""
import argparse
import json
import os
import time

import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    for key in ("HOME", "HERMES_HOME", "HERMES_KANBAN_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "one")
    kb.init_db()
    kb.create_board("other")
    kb.set_current_board("other")
    return tmp_path


def command(*args):
    from hermes_cli import kanban
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    return kanban.kanban_command(parser.parse_args(["kanban", *args]))


def cards(slug):
    from hermes_cli import kanban_db_connect as db
    with db.connect_closing(board=slug) as conn:
        return {row[0] for row in conn.execute("SELECT id FROM tasks")}


def create(route, capsys):
    if route == "cli":
        if command("create", "task", "--assignee", "default", "--json"):
            raise ValueError(capsys.readouterr().err)
        return json.loads(capsys.readouterr().out)["id"]
    if route == "tool":
        from tools.kanban_tools import _handle_create
        result = json.loads(_handle_create({"title": "task", "assignee": "default"}))
        if "error" in result:
            raise ValueError(result["error"])
        return result["task_id"]
    if route == "dashboard":
        from plugins.kanban.dashboard import plugin_api as api
        try:
            return api.create_task(api.CreateTaskBody(title="task", assignee="default"), board=None)["task"]["id"]
        except api.HTTPException as exc:
            assert exc.status_code == 400
            raise ValueError(exc.detail) from exc
    from hermes_cli import kanban_db_connect as db, kanban_swarm as swarm
    with db.connect_closing() as conn:
        return swarm.create_swarm(
            conn, goal="test", workers=[swarm.SwarmWorkerSpec(profile="default", title="task", body="go")],
            verifier_assignee="default", synthesizer_assignee="default",
        ).worker_ids[0]


@pytest.mark.parametrize("route", ["cli", "tool", "dashboard", "swarm"])
def test_refusal_is_atomic_and_expiry_applies_to_all_routes(route, capsys, monkeypatch):
    from hermes_cli import kanban_db as kb
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    handle, state = _acquire_singleton_lock(kb.kanban_home() / "kanban" / ".dispatcher.lock")
    assert state == "held"
    try:
        with pytest.raises(ValueError, match="other.*dispatcher"):
            create(route, capsys)
        assert not cards("other") and not cards("default")
        monkeypatch.setenv("HERMES_SESSION_ID", "two")
        assert create(route, capsys) in cards("default")
        assert not cards("other")
    finally:
        _release_singleton_lock(handle)


def test_tool_refusal_suggests_the_board_argument_not_cli_flags():
    from tools.kanban_tools import _handle_create
    error = json.loads(_handle_create({"title": "task", "assignee": "default"}))["error"]
    assert "other" in error and "no running dispatcher" in error
    assert "`board`" in error and "--" not in error
    assert not cards("other")


@pytest.mark.skipif(not hasattr(os, "getsid"), reason="POSIX terminal sessions")
def test_new_terminal_explains_discarded_switch_on_stderr(monkeypatch, capsys):
    from hermes_cli import kanban_db as kb
    monkeypatch.delenv("HERMES_SESSION_ID")
    original = os.getsid(0)
    kb.set_current_board("other")
    monkeypatch.setattr(os, "getsid", lambda pid: original + 1)
    assert command("create", "new terminal", "--allow-undispatched", "--json") == 0
    stdout, stderr = capsys.readouterr()
    assert json.loads(stdout)["id"] in cards("default")
    assert "board switch is per terminal session; this session uses default" in stderr
    assert "Pass --board other" in stderr
    assert command("--board", "other", "create", "explicit", "--allow-undispatched") == 0
    assert "terminal session" not in capsys.readouterr().err


@pytest.mark.parametrize("expire", ["session", "age"])
def test_show_list_and_create_agree_after_expiry(expire, monkeypatch, capsys):
    from hermes_cli import kanban_db as kb
    if expire == "session":
        monkeypatch.setenv("HERMES_SESSION_ID", "two")
    else:
        old = time.time() - 86400
        os.utime(kb.current_board_path(), (old, old))
    assert command("create", "expired", "--allow-undispatched", "--json") == 0
    tid = json.loads(capsys.readouterr().out)["id"]
    assert tid in cards("default")
    assert command("show", tid, "--json") == 0
    assert tid in capsys.readouterr().out
    assert command("list", "--json") == 0
    assert tid in capsys.readouterr().out
    assert command("--board", "other", "list", "--json") == 0
    assert tid not in capsys.readouterr().out


@pytest.mark.parametrize("options", [("--execution-kind", "external_session"), ("--triage",),
                                      ("--initial-status", "blocked", "--block-reason", "waiting")])
def test_non_dispatchable_cards_need_no_dispatcher(options):
    assert command("create", "parked", *options) == 0
    assert len(cards("other")) == 1


def test_only_worker_cards_raise_notices_and_parking_is_durable(monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, kanban_coverage as coverage
    from tools import send_message_tool
    assert command("create", "parked", "--allow-undispatched") == 0
    parked, = cards("other")
    with db.connect_closing() as conn:
        external = kb.create_task(conn, title="external", execution_kind="external_session")
        ordinary = kb.create_task(conn, title="ordinary")
        conn.execute("UPDATE tasks SET created_at=1")
        conn.commit()
    messages = []
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"kanban": {"stranded_notify": {"*": "telegram:42"}}})
    monkeypatch.setattr(send_message_tool, "send_message_tool", lambda args: messages.append(args) or '{"success":true}')
    coverage.notify_stranded()
    assert len(messages) == 1 and ordinary in messages[0]["message"]
    assert parked not in messages[0]["message"]
    assert external not in {row["task_id"] for row in coverage.stranded_cards()}


def review(conn, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True)
    monkeypatch.setattr(dispatch, "review_dispatch_enabled", lambda: True)
    tid = kb.create_task(conn, title="test", assignee="builder", model_override="build-model", provider_override="build-provider")
    run = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer", expected_run_id=run.current_run_id)
    spawned = []
    assert dispatch.dispatch_once(conn, spawn_fn=lambda task, workspace: spawned.append(task)).spawned
    return spawned[0]


def test_review_model_is_profile_local_and_does_not_raise_fallback(monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, kanban_db_dispatch as dispatch
    with db.connect_closing() as conn:
        task = review(conn, monkeypatch)
        assert task.assignee == "reviewer"
        assert task.model_override is None and task.provider_override is None
        assert kb.get_task(conn, task.id).model_override == "build-model"
        conn.execute("UPDATE task_runs SET model_used='review-model' WHERE id=?", (task.current_run_id,))
        conn.commit()
        assert not dispatch.notify_model_fallbacks(conn)


@pytest.mark.parametrize("entry", ["oneshot", "cli"])
def test_missing_review_skill_blocks_only_the_owning_run(entry, monkeypatch, capsys):
    from agent import skill_commands
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, kanban_db_dispatch as dispatch, oneshot
    with db.connect_closing() as conn:
        task = review(conn, monkeypatch)
        assert "sdlc-review" in task.skills
        monkeypatch.setenv("HERMES_KANBAN_TASK", task.id)
        monkeypatch.setenv("HERMES_PROFILE", task.assignee)
        monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path("other")))
        missing = ("", [], ["sdlc-review"])
        monkeypatch.setattr(skill_commands, "build_preloaded_skills_prompt", lambda skills: missing)
        for rid in (task.current_run_id - 1, task.current_run_id):
            monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(rid))
            with pytest.raises(ValueError, match="sdlc-review"):
                if entry == "oneshot":
                    oneshot._build_preloaded_skills_prompt(task.skills)
                else:
                    from cli import HermesCLI
                    from unittest.mock import Mock
                    worker = HermesCLI.__new__(HermesCLI)
                    worker._preload_skills_thread = Mock()
                    worker._preload_skills_result = missing
                    worker.finalize_preloaded_skills()
            if rid != task.current_run_id:
                assert kb.get_task(conn, task.id).status == "running"
        held = kb.get_task(conn, task.id)
        assert held.status == "blocked" and held.block_kind == "capability"
        assert "sdlc-review" in held.block_reason and "reviewer" in held.block_reason
        capsys.readouterr()
        assert command("diagnostics") == 0
        human = capsys.readouterr().out
        assert "sdlc-review" in human and "reviewer" in human
        assert command("diagnostics", "--json") == 0
        row, = json.loads(capsys.readouterr().out)
        assert row["task_id"] == task.id
        assert any(d["kind"] == "missing_skill" and d["detail"] == held.block_reason for d in row["diagnostics"])
        assert not dispatch.dispatch_once(conn, spawn_fn=lambda *_: pytest.fail("respawned")).spawned
        assert kb.unblock_task(conn, task.id)
        assert kb.get_task(conn, task.id).status == "review"
        assert command("diagnostics", "--json") == 0
        assert "missing_skill" not in capsys.readouterr().out
