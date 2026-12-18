"""Durable SQLite-backed session store for tracking, reconnecting, and cancelling workers."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from local_ai_config import EndpointConfig, RoleConfig, sanitize_output

_ORPHAN_MSG = "MCP server exited before this session completed; inspect git status/diff before retrying."


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid(pid: int) -> bool:
    if not _pid_alive(pid):
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)

    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return True


@dataclass
class LiveSessionHandle:
    session_id: str
    started_mono: float
    done_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancel_cb: Callable[[], None] | None = None
    worker_pid: int | None = None


class SessionStore:
    """Thread-safe SQLite session store with live process handles and cross-restart orphan recovery."""

    def __init__(
        self,
        db_path: Path,
        *,
        server_pid: int | None = None,
        max_finished_rows: int = 100,
    ) -> None:
        self.db_path = db_path.expanduser()
        self.server_pid = int(server_pid if server_pid is not None else os.getpid())
        self.max_finished_rows = max(10, int(max_finished_rows))
        self._lock = threading.RLock()
        self._seq = 0
        self._live: dict[str, LiveSessionHandle] = {}

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    server_pid INTEGER NOT NULL,
                    worker_pid INTEGER,
                    tool TEXT NOT NULL,
                    task_id TEXT,
                    role TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    model TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    effort TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    prompt_preview TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_s REAL,
                    exit_code INTEGER,
                    metrics_json TEXT,
                    output_text TEXT,
                    output_preview TEXT
                );
                """
            )
            self._conn.commit()
            self.reconcile_orphans()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def reconcile_orphans(self) -> None:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT session_id, server_pid, worker_pid, status
                FROM sessions
                WHERE status IN ('running', 'orphaned_running') AND server_pid != ?
                """,
                (self.server_pid,),
            ).fetchall()
            if not rows:
                return
            now_iso = _utc_now_iso()
            changed = False
            for row in rows:
                sid = row["session_id"]
                srv_pid = row["server_pid"]
                wrk_pid = row["worker_pid"]
                cur_status = row["status"]
                if wrk_pid is not None and _pid_alive(int(wrk_pid)):
                    if cur_status != "orphaned_running":
                        self._conn.execute(
                            "UPDATE sessions SET status = 'orphaned_running' WHERE session_id = ?",
                            (sid,),
                        )
                        changed = True
                elif not _pid_alive(int(srv_pid)):
                    self._conn.execute(
                        """
                        UPDATE sessions
                        SET status = 'orphaned',
                            phase = 'finished',
                            finished_at = COALESCE(finished_at, ?),
                            output_text = COALESCE(output_text, ?),
                            output_preview = COALESCE(output_preview, ?)
                        WHERE session_id = ?
                        """,
                        (now_iso, _ORPHAN_MSG, _ORPHAN_MSG, sid),
                    )
                    changed = True
            if changed:
                self._conn.commit()

    def register(
        self,
        *,
        tool: str,
        role: RoleConfig,
        endpoint: EndpointConfig,
        backend: str,
        cwd: Any,
        prompt: str,
        effort: str,
        task_id: str | None = None,
        phase: str = "starting",
    ) -> tuple[str, LiveSessionHandle]:
        with self._lock:
            self._seq += 1
            seq = self._seq
            session_id = f"wave-{self.server_pid}-{seq}:{task_id}" if task_id else f"run-{self.server_pid}-{seq}"
            started_at = _utc_now_iso()
            handle = LiveSessionHandle(session_id=session_id, started_mono=time.monotonic())
            self._live[session_id] = handle
            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, server_pid, worker_pid, tool, task_id,
                    role, mode, endpoint, model, backend, effort, cwd,
                    prompt_preview, status, phase, started_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    session_id,
                    self.server_pid,
                    tool,
                    task_id,
                    role.name,
                    role.mode,
                    endpoint.name,
                    role.model,
                    backend,
                    effort,
                    str(cwd),
                    sanitize_output(prompt, max_chars=180),
                    phase,
                    started_at,
                ),
            )
            self._conn.commit()
            return session_id, handle

    def update_phase(self, session_id: str, phase: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET phase = ? WHERE session_id = ? AND phase != 'finished'",
                (phase, session_id),
            )
            self._conn.commit()

    def attach_process(
        self,
        session_id: str,
        worker_pid: int | None,
        cancel_cb: Callable[[], None] | None,
    ) -> None:
        cb_to_invoke: Callable[[], None] | None = None
        with self._lock:
            handle = self._live.get(session_id)
            if handle is not None:
                handle.worker_pid = worker_pid
                handle.cancel_cb = cancel_cb
                if handle.cancel_event.is_set() and cancel_cb is not None:
                    cb_to_invoke = cancel_cb
            if worker_pid is not None:
                self._conn.execute(
                    "UPDATE sessions SET worker_pid = ? WHERE session_id = ?",
                    (int(worker_pid), session_id),
                )
                self._conn.commit()
        if cb_to_invoke is not None:
            try:
                cb_to_invoke()
            except Exception:  # noqa: BLE001
                pass

    def finish(
        self,
        session_id: str,
        *,
        ok: bool,
        exit_code: int,
        duration_s: float,
        output: str,
        metrics: dict[str, Any] | None = None,
        cancelled: bool = False,
    ) -> None:
        with self._lock:
            handle = self._live.get(session_id)
            was_cancelled = cancelled or (handle is not None and handle.cancel_event.is_set())
            existing = self._conn.execute(
                "SELECT phase FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is None:
                if handle is not None:
                    self._live.pop(session_id, None)
                    handle.done_event.set()
                return
            if existing["phase"] == "finished":
                if handle is not None:
                    self._live.pop(session_id, None)
                    handle.done_event.set()
                return

            if was_cancelled:
                status = "cancelled"
            elif ok:
                status = "completed"
            elif exit_code == 124:
                status = "timed_out"
            else:
                status = "failed"

            metrics_json = json.dumps(metrics) if metrics is not None else None
            output_preview = sanitize_output(output, max_chars=1500)
            self._conn.execute(
                """
                UPDATE sessions
                SET status = ?,
                    phase = 'finished',
                    finished_at = ?,
                    duration_s = ?,
                    exit_code = ?,
                    metrics_json = ?,
                    output_text = ?,
                    output_preview = ?
                WHERE session_id = ?
                """,
                (
                    status,
                    _utc_now_iso(),
                    float(duration_s),
                    int(exit_code),
                    metrics_json,
                    output,
                    output_preview,
                    session_id,
                ),
            )
            self._conn.execute(
                """
                DELETE FROM sessions
                WHERE phase = 'finished'
                  AND session_id NOT IN (
                    SELECT session_id FROM sessions
                    WHERE phase = 'finished'
                    ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                    LIMIT ?
                  )
                """,
                (self.max_finished_rows,),
            )
            self._conn.commit()
            if handle is not None:
                self._live.pop(session_id, None)
                handle.done_event.set()

    def _row_to_dict(self, row: sqlite3.Row, *, include_full_output: bool) -> dict[str, Any]:
        metrics: Any = None
        raw_metrics = row["metrics_json"]
        if isinstance(raw_metrics, str) and raw_metrics:
            try:
                metrics = json.loads(raw_metrics)
            except json.JSONDecodeError:
                metrics = None

        data: dict[str, Any] = {
            "session_id": row["session_id"],
            "server_pid": row["server_pid"],
            "worker_pid": row["worker_pid"],
            "tool": row["tool"],
            "task_id": row["task_id"],
            "role": row["role"],
            "mode": row["mode"],
            "endpoint": row["endpoint"],
            "model": row["model"],
            "backend": row["backend"],
            "effort": row["effort"],
            "cwd": row["cwd"],
            "prompt_preview": row["prompt_preview"],
            "status": row["status"],
            "phase": row["phase"],
            "started_at": row["started_at"],
        }

        if row["status"] in ("running", "orphaned_running"):
            handle = self._live.get(row["session_id"])
            if handle is not None:
                data["elapsed_s"] = round(max(0.0, time.monotonic() - handle.started_mono), 1)
            else:
                started_dt = _parse_iso_utc(row["started_at"])
                if started_dt is not None:
                    data["elapsed_s"] = round(
                        max(0.0, (datetime.now(timezone.utc) - started_dt).total_seconds()),
                        1,
                    )
        else:
            data["finished_at"] = row["finished_at"]
            data["duration_s"] = row["duration_s"]
            data["exit_code"] = row["exit_code"]
            data["metrics"] = metrics
            data["output_preview"] = row["output_preview"]
            if include_full_output:
                data["output_text"] = row["output_text"]
        return data

    def get(self, session_id: str, *, include_full_output: bool = True) -> dict[str, Any] | None:
        with self._lock:
            self.reconcile_orphans()
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_dict(row, include_full_output=include_full_output)

    def wait(self, session_id: str, wait_seconds: int) -> dict[str, Any] | None:
        wait_cap = max(0, int(wait_seconds))
        handle: LiveSessionHandle | None = None
        orphan_pid: int | None = None

        with self._lock:
            self.reconcile_orphans()
            row = self._conn.execute(
                "SELECT status, worker_pid FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            handle = self._live.get(session_id)
            if handle is None and row["status"] == "orphaned_running" and row["worker_pid"] is not None:
                orphan_pid = int(row["worker_pid"])

        if wait_cap > 0:
            if handle is not None:
                handle.done_event.wait(timeout=float(wait_cap))
            elif orphan_pid is not None:
                deadline = time.monotonic() + float(wait_cap)
                while time.monotonic() < deadline:
                    if not _pid_alive(orphan_pid):
                        break
                    time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))

        return self.get(session_id, include_full_output=True)

    def cancel(self, session_id: str) -> tuple[bool, str, dict[str, Any] | None]:
        cb: Callable[[], None] | None = None
        orphan_pid: int | None = None

        with self._lock:
            handle = self._live.get(session_id)
            if handle is not None:
                handle.cancel_event.set()
                cb = handle.cancel_cb
            else:
                self.reconcile_orphans()
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    return False, f"Unknown session_id '{session_id}'.", None
                if row["status"] == "orphaned_running" and row["worker_pid"] is not None:
                    orphan_pid = int(row["worker_pid"])
                else:
                    return (
                        True,
                        f"Session '{session_id}' is already {row['status']}.",
                        self._row_to_dict(row, include_full_output=False),
                    )

        if handle is not None:
            if cb is not None:
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    pass
            row_dict = self.get(session_id, include_full_output=False)
            return True, f"Cancellation requested for active session '{session_id}'.", row_dict

        assert orphan_pid is not None
        _terminate_pid(orphan_pid)
        with self._lock:
            row = self._conn.execute(
                "SELECT started_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            started_dt = _parse_iso_utc(row["started_at"]) if row is not None else None
            duration_s = (
                round(max(0.0, (datetime.now(timezone.utc) - started_dt).total_seconds()), 2)
                if started_dt is not None
                else 0.0
            )
            msg = "Cancelled orphaned worker process."
            self._conn.execute(
                """
                UPDATE sessions
                SET status = 'cancelled',
                    phase = 'finished',
                    finished_at = ?,
                    duration_s = ?,
                    exit_code = 130,
                    output_text = ?,
                    output_preview = ?
                WHERE session_id = ?
                """,
                (_utc_now_iso(), duration_s, msg, msg, session_id),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            row_dict = self._row_to_dict(updated, include_full_output=False) if updated is not None else None
        return True, f"Cancelled orphaned worker process for session '{session_id}'.", row_dict

    def known_session_ids(self, limit: int = 10) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id FROM sessions ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r["session_id"]) for r in rows]

    def snapshot(self, recent_limit: int = 15) -> dict[str, Any]:
        limit = max(1, min(int(recent_limit), 100))
        with self._lock:
            self.reconcile_orphans()
            active_rows = self._conn.execute(
                """
                SELECT * FROM sessions
                WHERE status IN ('running', 'orphaned_running')
                ORDER BY started_at DESC, rowid DESC
                """
            ).fetchall()
            recent_rows = self._conn.execute(
                """
                SELECT * FROM sessions
                WHERE phase = 'finished'
                ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            active = [self._row_to_dict(r, include_full_output=False) for r in active_rows]
            recent = [self._row_to_dict(r, include_full_output=False) for r in recent_rows]

        return {
            "db_path": str(self.db_path),
            "active_count": len(active),
            "active": active,
            "recent": recent,
            "note": (
                "Client-side MCP timeouts or disconnects do NOT cancel running server-side workers. "
                "Use worker_session(action='attach', session_id=...) to reconnect and retrieve full output/metrics "
                "(or action='cancel' to terminate a stuck worker) before spawning replacement workers on overlapping files."
            ),
        }
