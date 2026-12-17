"""Dispatcher coverage and the read-only stranded-card report.

Standalone services hold an exclusive flock (.dispatcher.lock for default,
.dispatcher-<slug>.lock otherwise). The gateway also holds an all-boards lock.
A leftover file, a PID, or a stuck process holding a lock proves nothing.
"""
from __future__ import annotations

import contextlib
from concurrent.futures import Future, wait
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from hermes_cli import kanban_db as kb

log = logging.getLogger(__name__)
STRANDED_SECONDS = 600
SCAN_INTERVAL = 900
HEARTBEAT_TTL = 300
HOOK_TIMEOUT = 135  # Allow 120s for a rate-limited relay POST, 5s for GET, plus startup.
FALLBACK_TIMEOUT = 30
# Accessed under the per-home notice lock. A timed-out synchronous send can
# still succeed; collect it on the next scan rather than starting a second one.
_fallback_sends: dict[Path, tuple[Future, set[tuple[str, str]]]] = {}


def board_lock(board: str) -> Path:
    slug = kb._require_slug(board)
    path = kb.kanban_db_path(slug)
    if os.environ.get("HERMES_KANBAN_DB", "").strip():
        # A custom DB is not covered by an unrelated standard board daemon.
        own = kb._board_path(None, slug, ("kanban.db",), "kanban.db")
        if path.resolve() != own.resolve():
            return path.resolve().with_suffix(".dispatcher.lock")
    suffix = "" if slug == kb.DEFAULT_BOARD else f"-{slug}"
    return kb.kanban_home() / "kanban" / f".dispatcher{suffix}.lock"


def gateway_lock() -> Path:
    return kb.kanban_home() / "kanban" / ".dispatcher.all.lock"


def heartbeat(path: Path, *, active: bool = True) -> None:
    """Use the held lock's mtime. A pause withdraws coverage immediately."""
    # Match the test clock as well as the host clock used by file creation.
    now = time.time() if active else 0
    try:
        os.utime(path, (now, now))
    except OSError as exc:
        log.warning("Cannot update dispatcher heartbeat %s: %s", path, exc)


def _held(path: Path) -> bool:
    # Don't create files in a probe. POSIX shared probes cannot see one
    # another as dispatchers. Only genuine contention counts as coverage.
    try:
        if os.name == "nt":
            from gateway.status import _try_acquire_file_lock
            with path.open("r+", encoding="utf-8") as handle:
                return not _try_acquire_file_lock(handle)
        import fcntl
        with path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def _live(path: Path) -> bool:
    if not _held(path):
        return False
    # A gateway starting up may briefly contend, then relinquish ownership.
    for _ in range(2):
        time.sleep(0.01)
        if not _held(path):
            return False
    try:
        return abs(time.time() - path.stat().st_mtime) <= HEARTBEAT_TTL
    except OSError:
        return False


def has_dispatcher(board: str) -> bool:
    path = board_lock(board)
    if _live(path):
        return True
    return (path.parent == gateway_lock().parent and _live(gateway_lock())
            and not kb.read_board_metadata(board).get("archived"))


class NoDispatcherError(ValueError):
    """Admission failed; only the CLI offers an explicit parking override."""
    def __init__(self, board: str):
        self.board = board
        super().__init__(f"board {board!r} has no running dispatcher. "
                         "Set the `board` argument to a board with a running dispatcher.")


def require_dispatcher(board: str) -> None:
    if not has_dispatcher(board):
        raise NoDispatcherError(board)


def stranded_on(conn, board: str, now: int, *, for_notice: bool = False) -> list[dict]:
    if has_dispatcher(board):
        return []
    # Diagnostics still show deliberately parked workers. Only suppress the
    # notification, using the intent recorded atomically with the insert.
    exclude_parked = """AND NOT EXISTS (
        SELECT 1 FROM task_events e WHERE e.task_id = tasks.id AND e.kind = 'created'
        AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload, '$.allow_undispatched') END = 1
    )""" if for_notice else ""
    return [dict(board=board, task_id=tid, status=status, created_at=created)
            for tid, status, created in conn.execute(
                "SELECT id, status, created_at FROM tasks WHERE status IN ('ready','todo') "
                "AND execution_kind='worker' AND created_at < ? " + exclude_parked +
                " ORDER BY created_at, id", (now - STRANDED_SECONDS,))]


def stranded_cards(board: str | None = None, *, for_notice: bool = False) -> list[dict]:
    """No init, migrations, event writes, or subscription cursor changes."""
    return _scan_boards(board, for_notice=for_notice)[0]


def _scan_boards(board: str | None, *, for_notice: bool) -> tuple[list[dict], set[str]]:
    """Return stranded cards and successfully observed boards, including healthy ones."""
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    # A default service may pin its own queue via the environment, but its
    # notice scan still covers named boards. Never widen worker or DB pins.
    env_board = os.environ.get("HERMES_KANBAN_BOARD", "").strip()
    service_scan = for_notice and env_board.lower() == kb.DEFAULT_BOARD
    if board or pinned or os.environ.get("HERMES_KANBAN_TASK") or (env_board and not service_scan):
        boards = [board or kb.get_current_board()]
    else:
        boards = [b["slug"] for b in kb.list_boards(include_archived=False)]
    now = int(time.time())
    rows = []
    observed = set()
    for slug in boards:
        path = kb.kanban_db_path(slug)
        if not path.is_file():
            continue
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
                if pinned:
                    slug = kb.board_slug_for_conn(conn, slug)
                rows.extend(stranded_on(conn, slug, now, for_notice=for_notice))
                observed.add(slug)
        except (OSError, sqlite3.Error) as exc:
            log.warning("Cannot check stranded cards on %s: %s", slug, exc)
    return rows, observed


def _owner_target(board: str, routes: dict) -> str | None:
    # Only trusted operator configuration may redirect a board report. Never
    # send a board-wide list to an arbitrary card subscriber or board author.
    target = routes.get(board, routes.get("*"))
    if target is not None:
        return target.strip() if isinstance(target, str) else None
    from gateway.config import load_gateway_config
    config = load_gateway_config()
    homes = [p.value for p, settings in config.platforms.items()
             if settings.enabled and settings.home_channel and settings.home_channel.chat_id]
    return homes[0] if len(homes) == 1 else None


def _digest(rows: list[dict]) -> dict:
    by_board: dict[str, list[str]] = {}
    for row in rows:
        by_board.setdefault(row["board"], []).append(row["task_id"])
    message = (f"Kanban: {len(rows)} ready/todo workers older than 10 minutes on "
               f"{len(by_board)} board(s) with no running dispatcher. "
               "Full list: hermes kanban diagnostics --stranded")
    for board, ids in by_board.items():
        line = f"\n{board} ({len(ids)}): {', '.join(ids[:5])}"
        if len(message) + len(line) > 1800:
            break
        message += line
    return {"message": message, "total": len(rows), "alerts": rows[:100]}


def _deliver(rows: list[dict]) -> list[dict]:
    """Return the rows covered by ONE successful digest. No DB write lock here."""
    from hermes_cli.kanban_db_dispatch import _kanban_config_readonly, parse_alert_command
    config = _kanban_config_readonly() or {}
    if config.get("stranded_alert"):
        command = parse_alert_command(config["stranded_alert"])
        if not command:
            log.warning("Invalid kanban.stranded_alert.command")
            return []
        result = subprocess.run(command, input=json.dumps(_digest(rows)), text=True,
                                capture_output=True, timeout=HOOK_TIMEOUT, check=False)
        stderr = (result.stderr or "").strip()[-500:]
        if result.returncode:
            log.warning("kanban stranded_alert: command %r exited %s: %s",
                        command[0], result.returncode, stderr)
            return []
        if stderr:
            log.warning("kanban stranded_alert: command %r: %s", command[0], stderr)
        return rows

    # Never combine different owners' boards. Defer other targets to later
    # scans rather than leaking IDs or sending a burst of individual notices.
    routes = config.get("stranded_notify", {})
    targets = {slug: _owner_target(slug, routes) for slug in dict.fromkeys(r["board"] for r in rows)}
    target = next((value for value in targets.values() if value), None)
    if not target:
        log.warning("No unambiguous owner; configure kanban.stranded_alert.command or stranded_notify")
        return []
    batch = [row for row in rows if targets[row["board"]] == target]
    return _send_fallback(target, batch)


def _send_fallback(target: str, batch: list[dict]) -> list[dict]:
    """Bound the scan's wait without piling up senders if an adapter hangs."""
    import threading
    from tools.send_message_tool import send_message_tool

    home = kb.kanban_home()
    previous = _fallback_sends.pop(home, None)
    if previous:
        future, covered = previous
    else:
        future = Future()
        covered = {(r["board"], r["task_id"]) for r in batch}
        args = {"target": target, "message": _digest(batch)["message"]}

        def send():
            try:
                future.set_result(send_message_tool(args))
            except Exception as exc:
                future.set_exception(exc)

        threading.Thread(target=send, name="kanban-stranded-send", daemon=True).start()
    if not wait([future], timeout=FALLBACK_TIMEOUT).done:
        _fallback_sends[home] = future, covered
        log.warning("kanban stranded_notify: send_message_tool timed out")
        return []
    response = json.loads(future.result())
    if not response.get("success") or response.get("skipped"):
        return []
    # Never receipt cards added while the earlier call was in flight.
    return [r for r in batch if (r["board"], r["task_id"]) in covered]


def _receipts():
    path = kb.kanban_home() / "kanban" / "stranded-notices.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return contextlib.closing(sqlite3.connect(path))


def _record(conn, rows: list[dict]) -> None:
    conn.executemany("INSERT OR IGNORE INTO sent VALUES (?,?)", [(r["board"], r["task_id"]) for r in rows])


def baseline_stranded() -> None:
    """One-time install migration. Idempotent even when the initial board is empty."""
    with _receipts() as conn, conn:
        if conn.execute("PRAGMA user_version").fetchone()[0]:
            return
        rows = stranded_cards(for_notice=True)
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("PRAGMA user_version").fetchone()[0]:
            conn.execute("CREATE TABLE IF NOT EXISTS sent (board TEXT, task_id TEXT, PRIMARY KEY(board,task_id))")
            _record(conn, rows)
            conn.execute("PRAGMA user_version = 1")


def notify_stranded() -> None:
    """Use a separate advisory lock, never hold a SQLite transaction during I/O."""
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    handle, state = _acquire_singleton_lock(kb.kanban_home() / "kanban" / ".stranded-notices.lock")
    if state != "held":
        return
    try:
        with _receipts() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS sent (board TEXT, task_id TEXT, PRIMARY KEY(board,task_id))")
            seen = set(conn.execute("SELECT board, task_id FROM sent"))
            rows, observed = _scan_boards(None, for_notice=True)
            # A receipt covers one continuous incident. A pin, missing store or
            # read error is not evidence of recovery on an unobserved board.
            current = {(r["board"], r["task_id"]) for r in rows}
            # A late fallback acknowledgement also belongs to one incident.
            home = kb.kanban_home()
            if flight := _fallback_sends.get(home):
                _, covered = flight
                covered.difference_update(key for key in covered - current if key[0] in observed)
                if not covered:
                    _fallback_sends.pop(home)
            recovered = [key for key in seen - current if key[0] in observed]
            if recovered:
                with conn:
                    conn.executemany("DELETE FROM sent WHERE board=? AND task_id=?", recovered)
            pending = [r for r in rows if (r["board"], r["task_id"]) not in seen]
            if not pending:
                return
            delivered = _deliver(pending)
            if not delivered:
                log.warning("Stranded digest not delivered; will retry")
                return
            with conn:
                _record(conn, delivered)
    finally:
        _release_singleton_lock(handle)


def start_stranded_scan() -> None:
    """Bound dispatch latency even if a transport hangs. The receipt lock fences sends."""
    import threading
    scan = threading.Thread(target=scan_stranded, name="kanban-stranded", daemon=True)
    scan.start()
    scan.join(timeout=1)


def scan_stranded() -> None:
    """Called outside dispatch transactions by the default service and gateway."""
    try:
        baseline_stranded()
        notify_stranded()
    except Exception:
        log.exception("Stranded-card scan failed; will retry")
