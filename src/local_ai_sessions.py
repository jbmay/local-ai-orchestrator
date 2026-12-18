"""Durable SQLite-backed session store for tracking, reconnecting, cancelling, and streaming workers."""

from __future__ import annotations

import json
import os
import secrets
import signal
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from local_ai_config import (
    DashboardConfig,
    EndpointConfig,
    RoleConfig,
    default_host_id,
    http_request_json,
    parent_session_id_from_env,
    sanitize_output,
)

_ORPHAN_MSG = "MCP server exited before this session completed; inspect git status/diff before retrying."
_VERBOSE_EVENT_TYPES = frozenset({"text", "thinking", "tool_call", "tool_result", "stderr", "truncated"})
_REDACTED_TEXT = "[redacted: metadata_only]"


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


class LiveSessionHandle:
    def __init__(self, session_id: str, started_mono: float) -> None:
        self.session_id = session_id
        self.started_mono = started_mono
        self.done_event = threading.Event()
        self.cancel_event = threading.Event()
        self.cancel_cb: Callable[[], None] | None = None
        self.worker_pid: int | None = None


class _HubPusher:
    """Best-effort, fail-open asynchronous batch pusher from local SessionStore to a central hub."""

    def __init__(self, dashboard: DashboardConfig, host_id: str) -> None:
        self.push_url = str(dashboard.push_url or "").rstrip("/")
        self.host_id = host_id
        self.dashboard = dashboard
        self.interval_s = max(0.05, float(dashboard.push_interval_ms) / 1000.0)
        self.heartbeat_s = max(5.0, float(dashboard.heartbeat_seconds))
        self.metadata_only = bool(dashboard.metadata_only)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._sessions: dict[str, dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=2000)
        self._endpoints: dict[str, Any] | None = None
        self._active_ids: set[str] = set()
        self._last_heartbeat_mono = time.monotonic()
        self._stop = False
        self._idle = True
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        if self._thread is None and not self._stop:
            self._thread = threading.Thread(target=self._run, name="local-ai-hub-pusher", daemon=True)
            self._thread.start()

    def _sanitize_session(self, row: dict[str, Any]) -> dict[str, Any]:
        copied = dict(row)
        copied["host_id"] = copied.get("host_id") or self.host_id
        if self.metadata_only:
            copied["prompt_preview"] = _REDACTED_TEXT
            if copied.get("output_preview") is not None:
                copied["output_preview"] = _REDACTED_TEXT
            if copied.get("output_text") is not None:
                copied["output_text"] = _REDACTED_TEXT
        return copied

    def enqueue_session(self, row: dict[str, Any], *, is_active: bool) -> None:
        sid = str(row.get("session_id") or "")
        if not sid:
            return
        sanitized = self._sanitize_session(row)
        with self._cond:
            if self._stop:
                return
            self._ensure_started()
            self._sessions[sid] = sanitized
            if is_active:
                self._active_ids.add(sid)
            else:
                self._active_ids.discard(sid)
            self._idle = False
            self._cond.notify_all()

    def enqueue_event(self, event_row: dict[str, Any]) -> None:
        ev_type = str(event_row.get("event_type") or "")
        if self.metadata_only and ev_type in _VERBOSE_EVENT_TYPES:
            return
        with self._cond:
            if self._stop:
                return
            self._ensure_started()
            self._events.append(dict(event_row))
            self._idle = False
            self._cond.notify_all()

    def enqueue_endpoints(self, endpoints_report: dict[str, Any]) -> None:
        with self._cond:
            if self._stop:
                return
            self._ensure_started()
            self._endpoints = dict(endpoints_report)
            self._idle = False
            self._cond.notify_all()

    def _has_pending_locked(self) -> bool:
        return bool(self._sessions or self._events or self._endpoints is not None)

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = self.dashboard.resolved_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _drain_and_send(self) -> bool:
        with self._cond:
            now_mono = time.monotonic()
            need_hb = bool(self._active_ids) and (now_mono - self._last_heartbeat_mono >= self.heartbeat_s)
            if not self._has_pending_locked() and not need_hb:
                self._idle = True
                self._cond.notify_all()
                return False

            sessions = list(self._sessions.values())
            self._sessions.clear()
            events = list(self._events)
            self._events.clear()
            endpoints = self._endpoints
            self._endpoints = None
            heartbeats = sorted(self._active_ids) if need_hb else []
            if need_hb:
                self._last_heartbeat_mono = now_mono

        payload: dict[str, Any] = {
            "host_id": self.host_id,
            "sent_at": _utc_now_iso(),
            "sessions": sessions,
            "events": events,
            "heartbeats": heartbeats,
        }
        if endpoints is not None:
            payload["endpoints"] = endpoints

        try:
            http_request_json(
                f"{self.push_url}/api/v1/ingest",
                timeout=5.0,
                method="POST",
                headers=self._build_headers(),
                body=payload,
            )
        except Exception:  # noqa: BLE001
            pass

        with self._cond:
            if not self._has_pending_locked():
                self._idle = True
                self._cond.notify_all()
        return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and not self._has_pending_locked():
                    wait_s = self.heartbeat_s if self._active_ids else 5.0
                    self._cond.wait(timeout=wait_s)
                    if self._active_ids and (time.monotonic() - self._last_heartbeat_mono >= self.heartbeat_s):
                        break
                if self._stop and not self._has_pending_locked():
                    self._idle = True
                    self._cond.notify_all()
                    return
                if not self._stop:
                    # Coalesce rapid token/event bursts briefly before sending.
                    self._cond.wait(timeout=self.interval_s)
            self._drain_and_send()

    def flush(self, timeout: float = 1.5) -> None:
        with self._cond:
            if self._thread is None:
                return
            self._cond.notify_all()
            deadline = time.monotonic() + max(0.05, timeout)
            while not self._idle or self._has_pending_locked():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

    def stop(self, timeout: float = 1.5) -> None:
        thread: threading.Thread | None
        with self._cond:
            if self._thread is None:
                self._stop = True
                return
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.05, timeout))


class SessionStore:
    """Thread-safe SQLite session store with live event streaming, orphan recovery, and optional hub push."""

    def __init__(
        self,
        db_path: Path,
        *,
        server_pid: int | None = None,
        max_finished_rows: int = 100,
        host_id: str | None = None,
        max_event_bytes: int = 2_097_152,
        dashboard: DashboardConfig | None = None,
        reconcile_local_pids: bool = True,
    ) -> None:
        self.db_path = db_path.expanduser()
        self.server_pid = int(server_pid if server_pid is not None else os.getpid())
        self.max_finished_rows = max(10, int(max_finished_rows))
        self.max_event_bytes = max(4096, int(max_event_bytes))
        self.reconcile_local_pids = bool(reconcile_local_pids)
        self.host_id = (host_id or (dashboard.host_id if dashboard else "") or default_host_id()).strip()

        self._lock = threading.RLock()
        self._seq = 0
        self._live: dict[str, LiveSessionHandle] = {}
        self._event_seq: dict[str, int] = {}
        self._event_bytes: dict[str, int] = {}
        self._event_truncated: set[str] = set()

        self._pusher: _HubPusher | None = None
        if dashboard is not None and dashboard.push_url:
            self._pusher = _HubPusher(dashboard, self.host_id)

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
            self._init_schema_locked()
            if self.reconcile_local_pids:
                self.reconcile_orphans()

    def _init_schema_locked(self) -> None:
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
                output_preview TEXT,
                host_id TEXT NOT NULL DEFAULT '',
                wave_id TEXT,
                parent_session_id TEXT,
                last_heartbeat_at TEXT,
                event_bytes INTEGER NOT NULL DEFAULT 0,
                events_truncated INTEGER NOT NULL DEFAULT 0,
                active_slots INTEGER
            );
            """
        )

        existing_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        migrations = (
            ("host_id", "TEXT NOT NULL DEFAULT ''"),
            ("wave_id", "TEXT"),
            ("parent_session_id", "TEXT"),
            ("last_heartbeat_at", "TEXT"),
            ("event_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("events_truncated", "INTEGER NOT NULL DEFAULT 0"),
            ("active_slots", "INTEGER"),
        )
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def};")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);"
        )

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                ts TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE(session_id, seq)
            );
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_events_sid_seq ON session_events(session_id, seq);"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS host_endpoints (
                host_id TEXT NOT NULL,
                endpoint_name TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (host_id, endpoint_name)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        if self._pusher is not None:
            self._pusher.flush(timeout=1.5)
            self._pusher.stop(timeout=1.5)
        with self._lock:
            self._conn.close()

    def reconcile_orphans(self) -> None:
        if not self.reconcile_local_pids:
            return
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
            changed_ids: list[str] = []
            for row in rows:
                sid = row["session_id"]
                srv_pid = row["server_pid"]
                wrk_pid = row["worker_pid"]
                cur_status = row["status"]
                if _pid_alive(int(srv_pid)):
                    continue
                if wrk_pid is not None and _pid_alive(int(wrk_pid)):
                    if cur_status != "orphaned_running":
                        self._conn.execute(
                            "UPDATE sessions SET status = 'orphaned_running', last_heartbeat_at = ? WHERE session_id = ?",
                            (now_iso, sid),
                        )
                        changed_ids.append(sid)
                else:
                    self._conn.execute(
                        """
                        UPDATE sessions
                        SET status = 'orphaned',
                            phase = 'finished',
                            finished_at = COALESCE(finished_at, ?),
                            last_heartbeat_at = ?,
                            output_text = COALESCE(output_text, ?),
                            output_preview = COALESCE(output_preview, ?)
                        WHERE session_id = ?
                        """,
                        (now_iso, now_iso, _ORPHAN_MSG, _ORPHAN_MSG, sid),
                    )
                    changed_ids.append(sid)
            if changed_ids:
                self._conn.commit()
                if self._pusher is not None:
                    for sid in changed_ids:
                        updated = self._conn.execute(
                            "SELECT * FROM sessions WHERE session_id = ?",
                            (sid,),
                        ).fetchone()
                        if updated is not None:
                            self._pusher.enqueue_session(
                                self._row_to_push_dict(updated),
                                is_active=updated["status"] in ("running", "orphaned_running"),
                            )

    def _row_to_push_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "host_id": row["host_id"] or self.host_id,
            "wave_id": row["wave_id"],
            "parent_session_id": row["parent_session_id"] if "parent_session_id" in row.keys() else None,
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
            "finished_at": row["finished_at"],
            "last_heartbeat_at": row["last_heartbeat_at"],
            "duration_s": row["duration_s"],
            "exit_code": row["exit_code"],
            "metrics_json": row["metrics_json"],
            "output_text": row["output_text"],
            "output_preview": row["output_preview"],
            "event_bytes": row["event_bytes"],
            "events_truncated": row["events_truncated"],
            "active_slots": row["active_slots"] if "active_slots" in row.keys() else None,
        }

    def _push_session_locked(self, session_id: str) -> None:
        if self._pusher is None:
            return
        row = self._conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return
        self._pusher.enqueue_session(
            self._row_to_push_dict(row),
            is_active=row["status"] in ("running", "orphaned_running"),
        )

    def _append_event_locked(
        self,
        session_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        ts: str | None = None,
    ) -> int | None:
        now_iso = ts or _utc_now_iso()
        payload_str = json.dumps(payload, separators=(",", ":"))
        payload_len = len(payload_str.encode("utf-8"))

        cur_seq = self._event_seq.get(session_id)
        cur_bytes = self._event_bytes.get(session_id)
        is_truncated = session_id in self._event_truncated

        if cur_seq is None or cur_bytes is None:
            row = self._conn.execute(
                "SELECT event_bytes, events_truncated FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            max_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM session_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            cur_seq = int(max_row["max_seq"]) if max_row is not None else 0
            cur_bytes = int(row["event_bytes"] or 0)
            is_truncated = bool(row["events_truncated"])
            self._event_seq[session_id] = cur_seq
            self._event_bytes[session_id] = cur_bytes
            if is_truncated:
                self._event_truncated.add(session_id)

        if event_type in _VERBOSE_EVENT_TYPES:
            if is_truncated:
                self._conn.execute(
                    "UPDATE sessions SET last_heartbeat_at = ? WHERE session_id = ?",
                    (now_iso, session_id),
                )
                self._conn.commit()
                return None
            if cur_bytes + payload_len > self.max_event_bytes:
                trunc_seq = cur_seq + 1
                trunc_payload = {"limit_bytes": self.max_event_bytes}
                trunc_json = json.dumps(trunc_payload, separators=(",", ":"))
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO session_events (session_id, seq, ts, event_type, payload_json)
                    VALUES (?, ?, ?, 'truncated', ?)
                    """,
                    (session_id, trunc_seq, now_iso, trunc_json),
                )
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET events_truncated = 1, last_heartbeat_at = ?
                    WHERE session_id = ?
                    """,
                    (now_iso, session_id),
                )
                self._conn.commit()
                self._event_seq[session_id] = trunc_seq
                self._event_truncated.add(session_id)
                if self._pusher is not None:
                    self._pusher.enqueue_event(
                        {
                            "session_id": session_id,
                            "seq": trunc_seq,
                            "ts": now_iso,
                            "event_type": "truncated",
                            "payload": trunc_payload,
                        }
                    )
                return None

        next_seq = cur_seq + 1
        self._conn.execute(
            """
            INSERT OR IGNORE INTO session_events (session_id, seq, ts, event_type, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, next_seq, now_iso, event_type, payload_str),
        )
        new_bytes = cur_bytes + payload_len
        if event_type == "metrics":
            self._conn.execute(
                """
                UPDATE sessions
                SET last_heartbeat_at = ?, event_bytes = ?, metrics_json = ?
                WHERE session_id = ?
                """,
                (now_iso, new_bytes, payload_str, session_id),
            )
        else:
            self._conn.execute(
                """
                UPDATE sessions
                SET last_heartbeat_at = ?, event_bytes = ?
                WHERE session_id = ?
                """,
                (now_iso, new_bytes, session_id),
            )
        self._conn.commit()

        self._event_seq[session_id] = next_seq
        self._event_bytes[session_id] = new_bytes

        if self._pusher is not None:
            self._pusher.enqueue_event(
                {
                    "session_id": session_id,
                    "seq": next_seq,
                    "ts": now_iso,
                    "event_type": event_type,
                    "payload": payload,
                }
            )
            if event_type == "metrics":
                self._push_session_locked(session_id)
        return next_seq

    def append_event(self, session_id: str, event_type: str, payload: dict[str, Any]) -> int | None:
        with self._lock:
            return self._append_event_locked(session_id, event_type, payload)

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
        wave_id: str | None = None,
        parent_session_id: str | None = None,
        active_slots: int | None = None,
    ) -> tuple[str, LiveSessionHandle]:
        with self._lock:
            self._seq += 1
            seq = self._seq
            nonce = secrets.token_hex(3)
            session_id = (
                f"wave-{self.server_pid}-{nonce}-{seq}:{task_id}"
                if task_id
                else f"run-{self.server_pid}-{nonce}-{seq}"
            )
            started_at = _utc_now_iso()
            resolved_parent = (
                parent_session_id if parent_session_id is not None else parent_session_id_from_env()
            )
            handle = LiveSessionHandle(session_id=session_id, started_mono=time.monotonic())
            self._live[session_id] = handle
            self._event_seq[session_id] = 0
            self._event_bytes[session_id] = 0
            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, server_pid, worker_pid, tool, task_id,
                    role, mode, endpoint, model, backend, effort, cwd,
                    prompt_preview, status, phase, started_at,
                    host_id, wave_id, parent_session_id, last_heartbeat_at,
                    event_bytes, events_truncated, active_slots
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, 0, 0, ?)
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
                    self.host_id,
                    wave_id,
                    resolved_parent,
                    started_at,
                    int(active_slots) if active_slots is not None else None,
                ),
            )
            self._conn.commit()
            self._push_session_locked(session_id)
            self._append_event_locked(session_id, "phase", {"phase": phase}, ts=started_at)
            return session_id, handle

    def update_phase(self, session_id: str, phase: str) -> None:
        with self._lock:
            now_iso = _utc_now_iso()
            self._conn.execute(
                """
                UPDATE sessions
                SET phase = ?, last_heartbeat_at = ?
                WHERE session_id = ? AND phase != 'finished'
                """,
                (phase, now_iso, session_id),
            )
            self._conn.commit()
            self._push_session_locked(session_id)
            self._append_event_locked(session_id, "phase", {"phase": phase}, ts=now_iso)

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
                    "UPDATE sessions SET worker_pid = ?, last_heartbeat_at = ? WHERE session_id = ?",
                    (int(worker_pid), _utc_now_iso(), session_id),
                )
                self._conn.commit()
                self._push_session_locked(session_id)
        if cb_to_invoke is not None:
            try:
                cb_to_invoke()
            except Exception:  # noqa: BLE001
                pass

    def _prune_finished_locked(self) -> None:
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
        self._conn.execute(
            """
            DELETE FROM session_events
            WHERE session_id NOT IN (SELECT session_id FROM sessions)
            """
        )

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
            existing = self._conn.execute(
                "SELECT phase, status FROM sessions WHERE session_id = ?",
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

            was_cancelled = (
                cancelled
                or (handle is not None and handle.cancel_event.is_set())
                or (existing["status"] == "cancelled")
            )

            if was_cancelled:
                status = "cancelled"
            elif ok:
                status = "completed"
            elif exit_code == 124:
                status = "timed_out"
            else:
                status = "failed"

            now_iso = _utc_now_iso()
            metrics_json = json.dumps(metrics) if metrics is not None else None
            output_preview = sanitize_output(output, max_chars=1500)
            self._conn.execute(
                """
                UPDATE sessions
                SET status = ?,
                    phase = 'finished',
                    finished_at = ?,
                    last_heartbeat_at = ?,
                    duration_s = ?,
                    exit_code = ?,
                    metrics_json = COALESCE(?, metrics_json),
                    output_text = ?,
                    output_preview = ?
                WHERE session_id = ?
                """,
                (
                    status,
                    now_iso,
                    now_iso,
                    float(duration_s),
                    int(exit_code),
                    metrics_json,
                    output,
                    output_preview,
                    session_id,
                ),
            )
            self._append_event_locked(
                session_id,
                "phase",
                {"phase": "finished", "status": status, "exit_code": int(exit_code)},
                ts=now_iso,
            )
            self._prune_finished_locked()
            self._conn.commit()
            self._push_session_locked(session_id)
            self._event_seq.pop(session_id, None)
            self._event_bytes.pop(session_id, None)
            self._event_truncated.discard(session_id)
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

        keys = row.keys()
        data: dict[str, Any] = {
            "session_id": row["session_id"],
            "host_id": (row["host_id"] if "host_id" in keys else "") or self.host_id,
            "wave_id": row["wave_id"] if "wave_id" in keys else None,
            "parent_session_id": row["parent_session_id"] if "parent_session_id" in keys else None,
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
            "last_heartbeat_at": row["last_heartbeat_at"] if "last_heartbeat_at" in keys else None,
            "events_truncated": bool(row["events_truncated"]) if "events_truncated" in keys else False,
            "active_slots": row["active_slots"] if "active_slots" in keys else None,
            "metrics": metrics,
        }

        if row["status"] in ("running", "orphaned_running", "stale"):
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

    def list_events(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        cap = max(1, min(int(limit), 2000))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, ts, event_type, payload_json
                FROM session_events
                WHERE session_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (session_id, int(after_seq), cap),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except json.JSONDecodeError:
                    payload = {"raw": row["payload_json"]}
                out.append(
                    {
                        "seq": int(row["seq"]),
                        "ts": row["ts"],
                        "event_type": row["event_type"],
                        "payload": payload,
                    }
                )
            return out

    def list_hosts(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT host_id FROM sessions WHERE host_id != '' ORDER BY host_id ASC"
            ).fetchall()
            hosts = {str(r["host_id"]) for r in rows}
            ep_rows = self._conn.execute("SELECT DISTINCT host_id FROM host_endpoints").fetchall()
            hosts.update(str(r["host_id"]) for r in ep_rows if r["host_id"])
            if not hosts and self.host_id:
                hosts.add(self.host_id)
            return sorted(hosts)

    def list_host_endpoints(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT host_id, endpoint_name, updated_at, payload_json FROM host_endpoints ORDER BY host_id, endpoint_name"
            ).fetchall()
            grouped: dict[str, dict[str, Any]] = {}
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict):
                    payload = {**payload, "updated_at": row["updated_at"]}
                    grouped.setdefault(str(row["host_id"]), {})[str(row["endpoint_name"])] = payload
            return grouped

    def mark_stale_sessions(self, stale_after_seconds: int) -> int:
        threshold = max(10, int(stale_after_seconds))
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=threshold)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE sessions
                SET status = 'stale'
                WHERE status = 'running'
                  AND COALESCE(last_heartbeat_at, started_at) < ?
                """,
                (cutoff,),
            )
            if cur.rowcount:
                self._conn.commit()
            return int(cur.rowcount or 0)

    def upsert_remote_batch(self, payload: dict[str, Any]) -> dict[str, int]:
        host_id = str(payload.get("host_id") or "").strip() or "unknown"
        now_iso = _utc_now_iso()
        raw_sessions = payload.get("sessions") or []
        raw_events = payload.get("events") or []
        raw_heartbeats = payload.get("heartbeats") or []
        raw_endpoints = payload.get("endpoints")

        sessions_count = 0
        events_count = 0
        endpoints_count = 0
        heartbeats_count = 0

        with self._lock:
            if isinstance(raw_sessions, list):
                for item in raw_sessions:
                    if not isinstance(item, dict):
                        continue
                    sid = str(item.get("session_id") or "").strip()
                    if not sid:
                        continue
                    metrics_json = item.get("metrics_json")
                    if metrics_json is None and isinstance(item.get("metrics"), dict):
                        metrics_json = json.dumps(item["metrics"])
                    self._conn.execute(
                        """
                        INSERT INTO sessions (
                            session_id, server_pid, worker_pid, tool, task_id,
                            role, mode, endpoint, model, backend, effort, cwd,
                            prompt_preview, status, phase, started_at, finished_at,
                            duration_s, exit_code, metrics_json, output_text, output_preview,
                            host_id, wave_id, parent_session_id, last_heartbeat_at,
                            event_bytes, events_truncated, active_slots
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id) DO UPDATE SET
                            worker_pid = COALESCE(excluded.worker_pid, sessions.worker_pid),
                            status = excluded.status,
                            phase = excluded.phase,
                            finished_at = COALESCE(excluded.finished_at, sessions.finished_at),
                            duration_s = COALESCE(excluded.duration_s, sessions.duration_s),
                            exit_code = COALESCE(excluded.exit_code, sessions.exit_code),
                            metrics_json = COALESCE(excluded.metrics_json, sessions.metrics_json),
                            output_text = COALESCE(excluded.output_text, sessions.output_text),
                            output_preview = COALESCE(excluded.output_preview, sessions.output_preview),
                            host_id = excluded.host_id,
                            wave_id = COALESCE(excluded.wave_id, sessions.wave_id),
                            parent_session_id = COALESCE(excluded.parent_session_id, sessions.parent_session_id),
                            last_heartbeat_at = COALESCE(excluded.last_heartbeat_at, sessions.last_heartbeat_at),
                            event_bytes = MAX(sessions.event_bytes, excluded.event_bytes),
                            events_truncated = MAX(sessions.events_truncated, excluded.events_truncated),
                            active_slots = COALESCE(excluded.active_slots, sessions.active_slots)
                        """,
                        (
                            sid,
                            int(item.get("server_pid") or 0),
                            int(item["worker_pid"]) if item.get("worker_pid") is not None else None,
                            str(item.get("tool") or "run_worker"),
                            item.get("task_id"),
                            str(item.get("role") or "unknown"),
                            str(item.get("mode") or "edit"),
                            str(item.get("endpoint") or "unknown"),
                            str(item.get("model") or "unknown"),
                            str(item.get("backend") or "opencode"),
                            str(item.get("effort") or "medium"),
                            str(item.get("cwd") or "."),
                            str(item.get("prompt_preview") or ""),
                            str(item.get("status") or "running"),
                            str(item.get("phase") or "running"),
                            str(item.get("started_at") or now_iso),
                            item.get("finished_at"),
                            float(item["duration_s"]) if item.get("duration_s") is not None else None,
                            int(item["exit_code"]) if item.get("exit_code") is not None else None,
                            metrics_json,
                            item.get("output_text"),
                            item.get("output_preview"),
                            str(item.get("host_id") or host_id),
                            item.get("wave_id"),
                            item.get("parent_session_id"),
                            str(item.get("last_heartbeat_at") or now_iso),
                            int(item.get("event_bytes") or 0),
                            1 if item.get("events_truncated") else 0,
                            int(item["active_slots"]) if item.get("active_slots") is not None else None,
                        ),
                    )
                    sessions_count += 1

            if isinstance(raw_events, list):
                for ev in raw_events:
                    if not isinstance(ev, dict):
                        continue
                    sid = str(ev.get("session_id") or "").strip()
                    if not sid or ev.get("seq") is None:
                        continue
                    ev_payload = ev.get("payload")
                    if not isinstance(ev_payload, dict):
                        ev_payload = {"value": ev_payload}
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO session_events (session_id, seq, ts, event_type, payload_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            int(ev["seq"]),
                            str(ev.get("ts") or now_iso),
                            str(ev.get("event_type") or "log"),
                            json.dumps(ev_payload, separators=(",", ":")),
                        ),
                    )
                    events_count += 1

            if isinstance(raw_heartbeats, list):
                for hb_sid in raw_heartbeats:
                    sid = str(hb_sid or "").strip()
                    if not sid:
                        continue
                    cur = self._conn.execute(
                        """
                        UPDATE sessions
                        SET last_heartbeat_at = ?,
                            status = CASE WHEN status = 'stale' THEN 'running' ELSE status END
                        WHERE session_id = ? AND phase != 'finished'
                        """,
                        (now_iso, sid),
                    )
                    heartbeats_count += int(cur.rowcount or 0)

            if isinstance(raw_endpoints, dict):
                for ep_name, ep_payload in raw_endpoints.items():
                    if not isinstance(ep_payload, dict):
                        continue
                    self._conn.execute(
                        """
                        INSERT INTO host_endpoints (host_id, endpoint_name, updated_at, payload_json)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(host_id, endpoint_name) DO UPDATE SET
                            updated_at = excluded.updated_at,
                            payload_json = excluded.payload_json
                        """,
                        (
                            host_id,
                            str(ep_name),
                            now_iso,
                            json.dumps(ep_payload, separators=(",", ":")),
                        ),
                    )
                    endpoints_count += 1

            self._prune_finished_locked()
            self._conn.commit()

        return {
            "sessions": sessions_count,
            "events": events_count,
            "heartbeats": heartbeats_count,
            "endpoints": endpoints_count,
        }

    def report_endpoints(self, endpoints_report: dict[str, Any]) -> None:
        if self._pusher is not None and isinstance(endpoints_report, dict):
            self._pusher.enqueue_endpoints(endpoints_report)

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

    def list_children(self, parent_session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM sessions
                WHERE parent_session_id = ?
                ORDER BY started_at ASC, rowid ASC
                """,
                (parent_session_id,),
            ).fetchall()
            return [self._row_to_dict(r, include_full_output=False) for r in rows]

    def cancel_children(self, parent_session_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE parent_session_id = ?
                  AND status IN ('running', 'orphaned_running')
                ORDER BY started_at ASC, rowid ASC
                """,
                (parent_session_id,),
            ).fetchall()
            child_ids = [str(r["session_id"]) for r in rows if str(r["session_id"]) != parent_session_id]

        cancelled_ids: list[str] = []
        for cid in child_ids:
            ok, _, _ = self.cancel(cid, cascade=True)
            if ok:
                cancelled_ids.append(cid)
        return cancelled_ids

    def cancel(self, session_id: str, *, cascade: bool = True) -> tuple[bool, str, dict[str, Any] | None]:
        cb: Callable[[], None] | None = None
        orphan_pid: int | None = None
        remote_running_pid: int | None = None
        is_remote_running = False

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
                elif row["status"] == "running":
                    is_remote_running = True
                    remote_running_pid = int(row["worker_pid"]) if row["worker_pid"] is not None else None
                    self._conn.execute(
                        "UPDATE sessions SET status = 'cancelled', last_heartbeat_at = ? WHERE session_id = ?",
                        (_utc_now_iso(), session_id),
                    )
                    self._conn.commit()
                    self._push_session_locked(session_id)
                else:
                    if cascade:
                        self.cancel_children(session_id)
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
            if cascade:
                self.cancel_children(session_id)
            row_dict = self.get(session_id, include_full_output=False)
            return True, f"Cancellation requested for active session '{session_id}'.", row_dict

        if is_remote_running:
            if remote_running_pid is not None:
                _terminate_pid(remote_running_pid)
            if cascade:
                self.cancel_children(session_id)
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
            now_iso = _utc_now_iso()
            msg = "Cancelled orphaned worker process."
            self._conn.execute(
                """
                UPDATE sessions
                SET status = 'cancelled',
                    phase = 'finished',
                    finished_at = ?,
                    last_heartbeat_at = ?,
                    duration_s = ?,
                    exit_code = 130,
                    output_text = ?,
                    output_preview = ?
                WHERE session_id = ?
                """,
                (now_iso, now_iso, duration_s, msg, msg, session_id),
            )
            self._append_event_locked(
                session_id,
                "phase",
                {"phase": "finished", "status": "cancelled", "exit_code": 130},
                ts=now_iso,
            )
            self._conn.commit()
            self._push_session_locked(session_id)
            updated = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            row_dict = self._row_to_dict(updated, include_full_output=False) if updated is not None else None
        if cascade:
            self.cancel_children(session_id)
        return True, f"Cancelled orphaned worker process for session '{session_id}'.", row_dict

    def known_session_ids(self, limit: int = 10) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id FROM sessions ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r["session_id"]) for r in rows]

    def snapshot(
        self,
        recent_limit: int = 15,
        *,
        host_id: str | None = None,
        role: str | None = None,
        status: str | None = None,
        backend: str | None = None,
        stale_after_seconds: int | None = None,
    ) -> dict[str, Any]:
        limit = max(1, min(int(recent_limit), 500))
        with self._lock:
            self.reconcile_orphans()
            if stale_after_seconds is not None:
                self.mark_stale_sessions(stale_after_seconds)

            extra_clauses: list[str] = []
            extra_params: list[Any] = []
            if host_id:
                extra_clauses.append("host_id = ?")
                extra_params.append(host_id)
            if role:
                extra_clauses.append("role = ?")
                extra_params.append(role)
            if backend:
                extra_clauses.append("backend = ?")
                extra_params.append(backend)
            if status:
                extra_clauses.append("status = ?")
                extra_params.append(status)

            where_extra = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""

            active_rows = self._conn.execute(
                f"""
                SELECT * FROM sessions
                WHERE status IN ('running', 'orphaned_running', 'stale'){where_extra}
                ORDER BY started_at DESC, rowid DESC
                """,
                tuple(extra_params),
            ).fetchall()
            recent_rows = self._conn.execute(
                f"""
                SELECT * FROM sessions
                WHERE phase = 'finished'{where_extra}
                ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                LIMIT ?
                """,
                tuple([*extra_params, limit]),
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

    def get_role_perf_stats(
        self,
        role_names: list[str] | None = None,
        *,
        contention_by_role: dict[str, float] | None = None,
        limit_per_role: int = 20,
    ) -> dict[str, dict[str, Any]]:
        """Compute rolling 1-slot normalized EWMA duration and tok/s per role from completed runs."""
        alpha = 0.35
        cap = max(1, min(int(limit_per_role), 100))
        c_map = contention_by_role or {}

        with self._lock:
            if role_names is not None:
                wanted = [r for r in role_names if r]
                if not wanted:
                    return {}
                placeholders = ", ".join("?" for _ in wanted)
                rows = self._conn.execute(
                    f"""
                    SELECT role, duration_s, metrics_json, active_slots
                    FROM sessions
                    WHERE status = 'completed'
                      AND duration_s IS NOT NULL
                      AND duration_s > 0.5
                      AND role IN ({placeholders})
                    ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                    """,
                    tuple(wanted),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT role, duration_s, metrics_json, active_slots
                    FROM sessions
                    WHERE status = 'completed'
                      AND duration_s IS NOT NULL
                      AND duration_s > 0.5
                    ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                    """
                ).fetchall()

        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            r_name = str(row["role"])
            bucket = grouped.setdefault(r_name, [])
            if len(bucket) < cap:
                bucket.append(row)

        stats: dict[str, dict[str, Any]] = {}
        if role_names is not None:
            for r_name in role_names:
                if r_name:
                    stats[r_name] = {"samples": 0, "ewma_duration_s": None, "ewma_tok_s": None}

        for r_name, bucket in grouped.items():
            c_factor = max(0.0, float(c_map.get(r_name, 0.45)))
            ewma_dur: float | None = None
            ewma_tok_s: float | None = None
            for row in reversed(bucket):
                dur = float(row["duration_s"])
                slots = max(1, int(row["active_slots"])) if row["active_slots"] is not None else 1
                scale = 1.0 + c_factor * (slots - 1)
                norm_dur = dur / scale
                ewma_dur = norm_dur if ewma_dur is None else (alpha * norm_dur + (1.0 - alpha) * ewma_dur)

                raw_metrics = row["metrics_json"]
                if isinstance(raw_metrics, str) and raw_metrics:
                    try:
                        m = json.loads(raw_metrics)
                    except json.JSONDecodeError:
                        m = None
                    if isinstance(m, dict):
                        out_tok = m.get("output_tokens") if isinstance(m.get("output_tokens"), int) else 0
                        think_tok = m.get("reasoning_tokens") if isinstance(m.get("reasoning_tokens"), int) else 0
                        gen_tok = out_tok + think_tok
                        if gen_tok <= 0 and isinstance(m.get("total_tokens"), int) and m["total_tokens"] > 0:
                            gen_tok = m["total_tokens"]
                        if gen_tok > 0:
                            norm_tok_s = (float(gen_tok) / dur) * scale
                            ewma_tok_s = (
                                norm_tok_s
                                if ewma_tok_s is None
                                else (alpha * norm_tok_s + (1.0 - alpha) * ewma_tok_s)
                            )

            stats[r_name] = {
                "samples": len(bucket),
                "ewma_duration_s": round(ewma_dur, 2) if ewma_dur is not None else None,
                "ewma_tok_s": round(ewma_tok_s, 1) if ewma_tok_s is not None else None,
            }
        return stats
