"""Dispatcher coverage and the read-only stranded-card report.

The standalone services hold an exclusive flock (.dispatcher.lock for
'default', .dispatcher-<slug>.lock otherwise). The gateway uses the same
singleton as 'default' but serves *all* active boards, so also advertises that
fact on a distinct lock. A leftover lock file or a gateway PID proves nothing.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from hermes_cli import kanban_db as kb

log = logging.getLogger(__name__)
STRANDED_SECONDS = 600
SCAN_INTERVAL = 900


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


def has_dispatcher(board: str) -> bool:
    path = board_lock(board)
    if _held(path):
        return True
    return (path.parent == gateway_lock().parent and _held(gateway_lock())
            and not kb.read_board_metadata(board).get("archived"))


def stranded_on(conn, board: str, now: int) -> list[dict]:
    if has_dispatcher(board):
        return []
    return [dict(board=board, task_id=tid, status=status, created_at=created)
            for tid, status, created in conn.execute(
                "SELECT id, status, created_at FROM tasks WHERE status IN ('ready','todo') "
                "AND created_at < ? ORDER BY created_at, id", (now - STRANDED_SECONDS,))]


def stranded_cards(board: str | None = None) -> list[dict]:
    """No init, migrations, event writes, or subscription cursor changes."""
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if board or pinned or os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_KANBAN_BOARD", "").strip():
        boards = [board or kb.get_current_board()]
    else:
        boards = [b["slug"] for b in kb.list_boards(include_archived=False)]
    now = int(time.time())
    rows = []
    for slug in boards:
        path = kb.kanban_db_path(slug)
        if not path.is_file():
            continue
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
                if pinned:
                    slug = kb.board_slug_for_conn(conn, slug)
                rows.extend(stranded_on(conn, slug, now))
        except (OSError, sqlite3.Error) as exc:
            log.warning("Cannot check stranded cards on %s: %s", slug, exc)
    return rows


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


def notify_stranded() -> None:
    """One digest per board, with durable success receipts outside the boards."""
    from hermes_cli.kanban_db_dispatch import _kanban_config_readonly
    from tools.send_message_tool import send_message_tool
    routes = (_kanban_config_readonly() or {}).get("stranded_notify", {})
    batches: dict[str, list[str]] = {}
    for row in stranded_cards():
        batches.setdefault(row["board"], []).append(row["task_id"])
    if not batches:
        return
    ledger = kb.kanban_home() / "kanban" / "stranded-notices.db"
    with contextlib.closing(sqlite3.connect(ledger)) as receipts:
        receipts.execute("CREATE TABLE IF NOT EXISTS sent (board TEXT, task_id TEXT, PRIMARY KEY(board,task_id))")
        for board, ids in batches.items():
            try:
                with receipts:
                    receipts.execute("BEGIN IMMEDIATE")
                    seen = {r[0] for r in receipts.execute("SELECT task_id FROM sent WHERE board=?", (board,))}
                    pending = [tid for tid in ids if tid not in seen]
                    if not pending:
                        continue
                    target = _owner_target(board, routes)
                    if not target:
                        log.warning("No unambiguous owner for %s; set kanban.stranded_notify.%s", board, board)
                        continue
                    # Keep the digest under platform limits. Never include card bodies or titles.
                    for offset in range(0, len(pending), 100):
                        batch = pending[offset:offset + 100]
                        message = (f"Kanban board {board}: no running dispatcher. Ready/todo cards older "
                                   f"than 10 minutes: {', '.join(batch)}")
                        result = json.loads(send_message_tool({"target": target, "message": message}))
                        if not result.get("success") or result.get("skipped"):
                            log.warning("Stranded notice for %s not delivered; will retry", board)
                            break
                        receipts.executemany("INSERT INTO sent VALUES (?,?)", [(board, tid) for tid in batch])
            except Exception:
                log.exception("Stranded notice failed for %s", board)
