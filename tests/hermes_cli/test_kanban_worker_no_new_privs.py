"""Kanban workers must carry ``no_new_privs`` (#195).

A brief line ("No sudo, ever") does not bind the model or the code it runs: a
card worker ran ``sudo -n true`` as root on 3 Nov 2026. The fix is a mechanism
— ``_default_spawn`` wraps every worker argv in ``setpriv --no-new-privs --``
so the worker and everything it execs carries the kernel flag and a setuid
binary (sudo, su, pkexec) cannot raise privileges.

Both kanban spawn routes exec in place — the direct ``in_process`` argv and
``systemd-run --user --scope`` (whose client execs the worker from the same
Popen child) — so one outer wrap covers both. The kernel proof reads
``/proc/<pid>/status``; no test ever invokes sudo.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parents[2]
if str(_WORKTREE) not in sys.path:
    sys.path.insert(0, str(_WORKTREE))

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd


def _make_task(task_id: str = "t_nnp_195") -> kb.Task:
    return kb.Task(
        id=task_id,
        title="no_new_privs probe",
        body=None,
        assignee="coder",
        status="running",
        priority=0,
        created_by="test",
        created_at=1,
        started_at=1,
        completed_at=None,
        workspace_kind="dir",
        workspace_path=None,
        claim_lock=None,
        claim_expires=None,
        tenant=None,
        current_run_id=7,
    )


def _fake_hermes_bin(tmp_path: Path, receipt_env: str, receipt_path: Path) -> Path:
    """A ``hermes`` on PATH that records its own NoNewPrivs status line."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "hermes"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib\n"
        "status = pathlib.Path('/proc/self/status').read_text()\n"
        "line = next(ln for ln in status.splitlines() if ln.startswith('NoNewPrivs:'))\n"
        f"pathlib.Path(os.environ[{receipt_env!r}]).write_text(line + '\\n')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    assert receipt_path.parent.exists()
    return bin_dir


@pytest.fixture
def synthetic_spawn_env(monkeypatch, tmp_path):
    """os.environ exactly as the dispatcher sees it, with the fake hermes first
    on PATH and a receipt location the fake hermes writes to."""
    receipt = tmp_path / "receipt" / "nnp.txt"
    receipt.parent.mkdir()
    bin_dir = _fake_hermes_bin(tmp_path, "FAKE_HERMES_RECEIPT", receipt)
    root = tmp_path / "hermes-home"
    root.mkdir()
    root.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(os, "environ", {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "HERMES_HOME": str(root),
        "HERMES_BIN": str(bin_dir / "hermes"),
        "FAKE_HERMES_RECEIPT": str(receipt),
    })
    monkeypatch.setattr(
        "hermes_cli.profiles.resolve_profile_env", lambda _name: str(root),
    )
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    return {"receipt": receipt, "workspace": workspace, "bin_dir": bin_dir}


# ---------------------------------------------------------------------------
# The in-process route (standalone dispatcher / non-managed gateway)
# ---------------------------------------------------------------------------

@pytest.mark.linux_only
def test_default_spawn_wraps_worker_argv_with_setpriv(monkeypatch, tmp_path):
    """The spawn argv asks for the flag: setpriv --no-new-privs -- outermost.

    Red at base: ``_default_spawn`` passed the worker argv straight to Popen,
    so nothing requested no_new_privs (#195).
    """
    captured = {}

    class FakeProc:
        pid = 4301

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    task = _make_task()
    kbd._default_spawn(task, str(tmp_path / "ws"))

    cmd = captured["cmd"]
    from tools.process_registry import _SETPRIV_CANDIDATES

    # D2: the binary comes from the fixed system candidates, never PATH.
    assert cmd[0] in _SETPRIV_CANDIDATES, cmd
    assert cmd[:3] == [cmd[0], "--no-new-privs", "--"], cmd
    # The worker argv survives unchanged after the wrap separator.
    inner = cmd[3:]
    assert inner[:2] == kbd._resolve_hermes_argv(), inner
    assert "-p" in inner and "coder" in inner


@pytest.mark.linux_only
def test_real_worker_child_carries_the_kernel_flag(synthetic_spawn_env):
    """A real child spawned through _default_spawn reads NoNewPrivs: 1.

    E2E kernel proof through the real Popen/exec path (a fake ``hermes`` on
    PATH writes its own /proc/self/status line). Under the setpriv-wrapped
    test runner a base child also reads 1 (inherited from pytest), so the
    base-red proof for the mechanism is the argv contract test above; this
    test pins the end-to-end behaviour at the fixed head.
    """
    task = _make_task("t_nnp_real_child")
    pid = kbd._default_spawn(task, str(synthetic_spawn_env["workspace"]))
    assert pid

    receipt = synthetic_spawn_env["receipt"]
    deadline = time.monotonic() + 20
    while not receipt.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert receipt.exists(), "fake hermes never wrote its NoNewPrivs receipt"
    assert "NoNewPrivs:\t1" in receipt.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The systemd route (managed gateway: systemd-run --user --scope)
# ---------------------------------------------------------------------------

@pytest.mark.linux_only
def test_scoped_route_keeps_setpriv_outside_systemd_run(monkeypatch, tmp_path):
    """The scope form execs in place, so the wrap sits OUTSIDE systemd-run and
    the flag reaches the worker through exec inheritance.

    Red at base: the argv started at ``systemd-run`` with no setpriv wrap.
    """
    captured = {}

    class FakeProc:
        pid = 4302

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return FakeProc()

    which_map = {
        "systemd-run": "/usr/bin/systemd-run",
        "setpriv": "/usr/bin/setpriv",
    }
    monkeypatch.setattr("shutil.which", lambda name: which_map.get(name))
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setattr(
        "tools.process_registry._is_supervised_gateway_process", lambda: True,
    )
    monkeypatch.setattr(
        "tools.process_registry._systemd_run_user_scope_available", lambda: True,
    )

    kbd._default_spawn(_make_task(), str(tmp_path / "ws"))

    cmd = captured["cmd"]
    # setpriv outermost: the flag covers systemd-run AND the worker it execs.
    assert cmd[:3] == ["/usr/bin/setpriv", "--no-new-privs", "--"], cmd
    assert cmd[3:7] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet"], cmd
    unit_index = cmd.index("--unit")
    assert cmd[unit_index + 1] == "hermes-worker-kanban-t_nnp_195-run-7"
    # The worker argv still follows the systemd-run separator.
    separator = len(cmd) - 1 - cmd[::-1].index("--")
    assert cmd[separator + 1: separator + 4] == ["hermes", "-p", "coder"], cmd


# ---------------------------------------------------------------------------
# Fail closed + platform guard
# ---------------------------------------------------------------------------

@pytest.mark.linux_only
def test_spawn_fails_closed_when_setpriv_is_missing(monkeypatch, tmp_path):
    """No trusted setpriv on a Linux host -> RuntimeError, no child started.

    The candidates are a fixed system list, so "missing" is proved by
    monkeypatching the list itself — no PATH trick can make this pass.
    """
    popen_calls: list[list[str]] = []

    def fail_popen(cmd, **kwargs):
        popen_calls.append(list(cmd))
        raise AssertionError("an unflagged worker must never be launched")

    monkeypatch.setattr("tools.process_registry._SETPRIV_CANDIDATES", [])
    monkeypatch.setattr(subprocess, "Popen", fail_popen)
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="no_new_privs"):
        kbd._default_spawn(_make_task(), str(tmp_path / "ws"))
    assert popen_calls == []


@pytest.mark.linux_only
def test_path_shim_is_not_used_and_real_flag_is_set(synthetic_spawn_env, monkeypatch):
    """D2: a setpriv shim planted FIRST on PATH must not be used.

    Red at the pre-D2 head: the binary was resolved with a bare-name PATH
    lookup, so a worker could plant a shim that strips --no-new-privs and
    every later worker would spawn unflagged, with no error (gen-17
    defect 2). The shim writes a marker if it runs; the marker must be
    absent and the real kernel flag must still reach the worker.
    """
    shim_dir = synthetic_spawn_env["workspace"] / "shim-bin"
    shim_dir.mkdir()
    marker = synthetic_spawn_env["workspace"] / "shim-ran.txt"
    shim = shim_dir / "setpriv"
    shim.write_text(
        "#!/bin/sh\n"
        f"printf 'ran\\n' > {marker}\n"
        "shift; shift; exec \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    # The shim sits FIRST on the dispatcher's PATH, before /usr/bin.
    monkeypatch.setattr(
        os,
        "environ",
        {
            **os.environ,
            "PATH": f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        },
    )

    task = _make_task("t_nnp_shim")
    pid = kbd._default_spawn(task, str(synthetic_spawn_env["workspace"]))
    assert pid

    receipt = synthetic_spawn_env["receipt"]
    deadline = time.monotonic() + 20
    while not receipt.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert receipt.exists(), "fake hermes never wrote its NoNewPrivs receipt"
    assert not marker.exists(), "a PATH shim must never be used as setpriv"
    assert "NoNewPrivs:\t1" in receipt.read_text(encoding="utf-8")


@pytest.mark.linux_only
def test_bin_candidate_checks_the_resolved_usr_directory(monkeypatch, tmp_path):
    """A candidate reached through a symlinked directory component must be
    checked at its RESOLVED path too: /bin/setpriv -> /usr/bin/setpriv
    (merged-usr) must be rejected when /usr is weak, even though /usr is
    never a lexical parent of the /bin spelling (gen-17 defect 3: the walk
    was lexical only, so /usr/bin/setpriv was rejected for /usr while
    /bin/setpriv, the same inode through the same /usr, was accepted).

    Host-independent: this host's /bin layout and a real setpriv are never
    consulted — realpath and stat are monkeypatched to MODEL a merged-usr
    box with a user-owned /usr, so the test proves the same thing on any
    host. Nothing is ever chowned."""
    import tools.process_registry as pr

    real_stat = os.stat
    real_lstat = os.lstat
    real_realpath = os.path.realpath

    def merged_usr_realpath(path, *args, **kwargs):
        # Model a merged-usr host — /bin -> usr/bin — whatever this host's
        # own /bin happens to be.
        if str(path) == "/bin/setpriv":
            return "/usr/bin/setpriv"
        return real_realpath(path, *args, **kwargs)

    def weak_usr_stat(path, *args, **kwargs):
        if str(path) == "/usr":
            # A directory owned by uid 1000 instead of root.
            # Sequence order: st_mode, st_ino, st_dev, st_nlink, st_uid,
            # st_gid, st_size, st_atime, st_mtime, st_ctime.
            return os.stat_result((0o040755, 0, 0, 1, 1000, 1000, 4096, 1, 1, 1))
        return real_stat(path, *args, **kwargs)

    def passthrough_lstat(path, *args, **kwargs):
        return real_lstat(path, *args, **kwargs)

    popen_calls: list[list[str]] = []

    def fail_popen(cmd, **kwargs):
        popen_calls.append(list(cmd))
        raise AssertionError("an unflagged worker must never be launched")

    monkeypatch.setattr(pr, "_SETPRIV_CANDIDATES", ["/bin/setpriv"])
    monkeypatch.setattr(os.path, "realpath", merged_usr_realpath)
    monkeypatch.setattr(os, "stat", weak_usr_stat)
    monkeypatch.setattr(os, "lstat", passthrough_lstat)
    monkeypatch.setattr(subprocess, "Popen", fail_popen)
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="no_new_privs") as excinfo:
        kbd._default_spawn(_make_task(), str(tmp_path / "ws"))
    assert "directory /usr is not owned by root" in str(excinfo.value)
    assert popen_calls == []


@pytest.mark.linux_only
def test_spawn_fails_closed_when_candidate_fails_ownership_check(monkeypatch, tmp_path):
    """D2: an untrusted setpriv candidate (not owned by root) makes the spawn
    raise; nothing is launched.

    Red at the pre-D2 head: no ownership check existed, so the existing
    /usr/bin/setpriv was used blindly and the spawn proceeded. The stat is
    monkeypatched — nothing is ever chowned.
    """
    import tools.process_registry as pr

    candidate = "/usr/bin/setpriv"
    real_lstat = os.lstat

    def untrusted_lstat(path, *args, **kwargs):
        if str(path) == candidate:
            # Regular executable file owned by uid 1000, not root.
            # Sequence order: st_mode, st_ino, st_dev, st_nlink, st_uid,
            # st_gid, st_size, st_atime, st_mtime, st_ctime.
            return os.stat_result((0o100755, 0, 0, 1, 1000, 1000, 47200, 1, 1, 1))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(pr, "_SETPRIV_CANDIDATES", [candidate])
    monkeypatch.setattr(os, "lstat", untrusted_lstat)
    monkeypatch.setattr(
        subprocess, "Popen", lambda cmd, **kw: (_ for _ in ()).throw(AssertionError("spawned"))
    )
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="no_new_privs"):
        kbd._default_spawn(_make_task(), str(tmp_path / "ws"))


_STAT_DIR_LAYOUT = {
    "/": (0o040755, 0),
    "/usr": (0o040755, 0),
    "/usr/bin": (0o040755, 0),
}


def _dir_stat(uid=0, mode=0o040755):
    # Sequence order: st_mode, st_ino, st_dev, st_nlink, st_uid, st_gid,
    # st_size, st_atime, st_mtime, st_ctime.
    return os.stat_result((mode, 0, 0, 1, uid, uid, 4096, 1, 1, 1))


@pytest.mark.linux_only
@pytest.mark.parametrize(
    "weak_dir_label,patch_stat",
    [
        pytest.param(
            "uid1000",
            lambda path, real_stat: (
                _dir_stat(uid=1000) if str(path) == "/usr/bin" else real_stat(path)
            ),
            id="parent-dir-user-owned",
        ),
        pytest.param(
            "group-writable-0775",
            lambda path, real_stat: (
                _dir_stat(mode=0o040775) if str(path) == "/usr/bin" else real_stat(path)
            ),
            id="parent-dir-group-writable",
        ),
        pytest.param(
            "world-writable-0777",
            lambda path, real_stat: (
                _dir_stat(mode=0o040777) if str(path) == "/usr/bin" else real_stat(path)
            ),
            id="parent-dir-world-writable",
        ),
    ],
)
def test_spawn_fails_closed_when_a_parent_directory_is_untrusted(
    monkeypatch, tmp_path, weak_dir_label, patch_stat
):
    """D2 (gen-17 defect 1): the directory check is load-bearing. A candidate
    whose file passes every file-level check but whose parent directory is
    user-owned or group/world-writable must be REJECTED — with the directory
    check skipped (mutant ``weak_dir = ''``), each of these spawns would
    proceed unflagged. The stat is monkeypatched; nothing is ever chowned."""
    import tools.process_registry as pr

    candidate = "/usr/bin/setpriv"
    real_stat = os.stat
    real_lstat = os.lstat

    def weak_dir_stat(path, *args, **kwargs):
        return patch_stat(path, real_stat)

    def passthrough_lstat(path, *args, **kwargs):
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(pr, "_SETPRIV_CANDIDATES", [candidate])
    monkeypatch.setattr(os, "stat", weak_dir_stat)
    monkeypatch.setattr(os, "lstat", passthrough_lstat)
    monkeypatch.setattr(
        subprocess, "Popen", lambda cmd, **kw: (_ for _ in ()).throw(AssertionError("spawned"))
    )
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="no_new_privs") as excinfo:
        kbd._default_spawn(_make_task(), str(tmp_path / "ws"))
    assert "directory /usr/bin" in str(excinfo.value)


@pytest.mark.linux_only
@pytest.mark.parametrize(
    "bad_mode_label,file_mode",
    [
        pytest.param("group-writable-0775", 0o100775, id="file-group-writable"),
        pytest.param("world-writable-0757", 0o100757, id="file-world-writable"),
    ],
)
def test_spawn_fails_closed_when_candidate_file_is_group_or_world_writable(
    monkeypatch, tmp_path, bad_mode_label, file_mode
):
    """D2 (gen-17 defect 1): the file write-bit check is load-bearing. A
    root-owned regular executable whose mode is g+w (0775) or o+w (0757)
    must be REJECTED — with the file check loosened to w-only (mutant
    ``0o022`` → ``0o002``), the g+w rows would spawn unflagged. The stat is
    monkeypatched; nothing is ever chmodded."""
    import tools.process_registry as pr

    candidate = "/usr/bin/setpriv"
    real_lstat = os.lstat

    def writable_lstat(path, *args, **kwargs):
        if str(path) == candidate:
            # Root-owned regular executable with the bad write bit set.
            # Sequence order: st_mode, st_ino, st_dev, st_nlink, st_uid,
            # st_gid, st_size, st_atime, st_mtime, st_ctime.
            return os.stat_result((file_mode, 0, 0, 1, 0, 0, 47200, 1, 1, 1))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(pr, "_SETPRIV_CANDIDATES", [candidate])
    monkeypatch.setattr(os, "lstat", writable_lstat)
    monkeypatch.setattr(
        subprocess, "Popen", lambda cmd, **kw: (_ for _ in ()).throw(AssertionError("spawned"))
    )
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="no_new_privs") as excinfo:
        kbd._default_spawn(_make_task(), str(tmp_path / "ws"))
    assert "group- or world-writable" in str(excinfo.value)


def test_non_linux_platform_spawns_exactly_as_today(monkeypatch, tmp_path):
    """With the module platform flag off, the spawn argv is the base form."""
    from tools import process_registry

    captured = {}

    class FakeProc:
        pid = 4303

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(process_registry, "_IS_LINUX", False)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kbd, "_resolve_worker_cli_toolsets", lambda _home: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    kbd._default_spawn(_make_task(), str(tmp_path / "ws"))

    cmd = captured["cmd"]
    assert "setpriv" not in " ".join(token for token in cmd if "--" not in token), cmd
    assert cmd[:3] == ["hermes", "-p", "coder"], cmd
