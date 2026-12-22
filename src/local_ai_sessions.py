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
    derive_project_name,
    http_request_json,
    parent_session_id_from_env,
    root_session_id_from_env,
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
        self._wave_queues: dict[str, dict[str, Any]] = {}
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

    def _sanitize_wave_queue(self, row: dict[str, Any]) -> dict[str, Any]:
        copied: dict[str, Any] = json.loads(json.dumps(row))
        copied["host_id"] = copied.get("host_id") or self.host_id
        if self.metadata_only:
            payload = copied.get("payload")
            if isinstance(payload, dict):
                for bucket in ("in_flight", "ready", "waiting_deps"):
                    items = payload.get(bucket)
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and "prompt_preview" in item:
                                item["prompt_preview"] = _REDACTED_TEXT
        return copied

    def enqueue_wave_queue(self, row: dict[str, Any]) -> None:
        wid = str(row.get("wave_id") or "")
        if not wid:
            return
        sanitized = self._sanitize_wave_queue(row)
        with self._cond:
            if self._stop:
                return
            self._ensure_started()
            self._wave_queues[wid] = sanitized
            self._idle = False
            self._cond.notify_all()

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
        return bool(self._sessions or self._wave_queues or self._events or self._endpoints is not None)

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
            wave_queues = list(self._wave_queues.values())
            self._wave_queues.clear()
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
        if wave_queues:
            payload["wave_queues"] = wave_queues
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
        max_event_bytes: int = 8_388_608,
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
                project TEXT NOT NULL DEFAULT '',
                wave_id TEXT,
                parent_session_id TEXT,
                root_session_id TEXT,
                last_heartbeat_at TEXT,
                event_bytes INTEGER NOT NULL DEFAULT 0,
                events_truncated INTEGER NOT NULL DEFAULT 0,
                active_slots INTEGER,
                max_steps INTEGER,
                context_window INTEGER
            );
            """
        )

        existing_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        migrations = (
            ("host_id", "TEXT NOT NULL DEFAULT ''"),
            ("project", "TEXT NOT NULL DEFAULT ''"),
            ("wave_id", "TEXT"),
            ("parent_session_id", "TEXT"),
            ("root_session_id", "TEXT"),
            ("last_heartbeat_at", "TEXT"),
            ("event_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("events_truncated", "INTEGER NOT NULL DEFAULT 0"),
            ("active_slots", "INTEGER"),
            ("max_steps", "INTEGER"),
            ("context_window", "INTEGER"),
        )
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def};")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_root ON sessions(root_session_id);"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);"
        )

        # Backfill legacy session rows missing a derived project name.
        missing_proj = self._conn.execute(
            "SELECT session_id, cwd FROM sessions WHERE project = '' OR project IS NULL"
        ).fetchall()
        for r in missing_proj:
            self._conn.execute(
                "UPDATE sessions SET project = ? WHERE session_id = ?",
                (derive_project_name(r["cwd"]), r["session_id"]),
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
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS wave_queues (
                wave_id TEXT PRIMARY KEY,
                host_id TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT '',
                parent_session_id TEXT,
                root_session_id TEXT,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                payload_json TEXT NOT NULL
            );
            """
        )
        wq_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(wave_queues)").fetchall()
        }
        for col_name, col_def in (
            ("project", "TEXT NOT NULL DEFAULT ''"),
            ("parent_session_id", "TEXT"),
            ("root_session_id", "TEXT"),
        ):
            if col_name not in wq_cols:
                self._conn.execute(f"ALTER TABLE wave_queues ADD COLUMN {col_name} {col_def};")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wave_queues_status_updated ON wave_queues(status, updated_at);"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wave_queues_project ON wave_queues(project);"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wave_queues_root ON wave_queues(root_session_id);"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS role_perf_baselines (
                role TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                model TEXT NOT NULL,
                active_slots INTEGER NOT NULL,
                context_tokens INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                duration_s REAL NOT NULL,
                decode_tok_s REAL NOT NULL,
                aggregate_tok_s REAL NOT NULL,
                prefill_tok_s REAL,
                ttft_s REAL,
                raw_duration_s REAL,
                raw_output_tokens INTEGER,
                baseline_task_tokens INTEGER NOT NULL DEFAULT 4000,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY (role, active_slots, context_tokens)
            );
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_role_perf_baselines_role ON role_perf_baselines(role, active_slots, context_tokens);"
        )

        # Backfill root_session_id for legacy sessions/wave_queues that only stored parent_session_id.
        missing_roots = self._conn.execute(
            """
            SELECT session_id, parent_session_id FROM sessions
            WHERE parent_session_id IS NOT NULL AND parent_session_id != ''
              AND (root_session_id IS NULL OR root_session_id = '')
            """
        ).fetchall()
        for r in missing_roots:
            resolved_root = self._resolve_root_session_id_locked(r["parent_session_id"], None)
            if resolved_root:
                self._conn.execute(
                    "UPDATE sessions SET root_session_id = ? WHERE session_id = ?",
                    (resolved_root, r["session_id"]),
                )
        missing_wq_roots = self._conn.execute(
            """
            SELECT wave_id, parent_session_id FROM wave_queues
            WHERE parent_session_id IS NOT NULL AND parent_session_id != ''
              AND (root_session_id IS NULL OR root_session_id = '')
            """
        ).fetchall()
        for r in missing_wq_roots:
            resolved_root = self._resolve_root_session_id_locked(r["parent_session_id"], None)
            if resolved_root:
                self._conn.execute(
                    "UPDATE wave_queues SET root_session_id = ? WHERE wave_id = ?",
                    (resolved_root, r["wave_id"]),
                )

        # Backfill durable benchmark baselines from any existing benchmark_roles rows in sessions.
        legacy_bench_rows = self._conn.execute(
            """
            SELECT role, endpoint, model, active_slots, duration_s, metrics_json, started_at, finished_at
            FROM sessions
            WHERE tool = 'benchmark_roles'
              AND status = 'completed'
              AND duration_s IS NOT NULL
              AND duration_s > 0.5
            ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
            """
        ).fetchall()
        for r in legacy_bench_rows:
            raw_m = r["metrics_json"]
            if not isinstance(raw_m, str) or not raw_m:
                continue
            try:
                m = json.loads(raw_m)
            except json.JSONDecodeError:
                continue
            if not isinstance(m, dict):
                continue
            dur_val = float(r["duration_s"])
            slots_raw = r["active_slots"] if r["active_slots"] is not None else m.get("benchmark_slots")
            slots_k = max(1, int(slots_raw or 1))
            ctx_tok = max(0, int(m.get("benchmark_context_tokens") or 0))
            prompt_tok = max(0, int(m.get("input_tokens") or m.get("prefill_tokens") or 0))
            dec_val = m.get("decode_tok_s") or m.get("benchmark_tok_s")
            if not isinstance(dec_val, (int, float)) or float(dec_val) <= 0:
                out_t = m.get("output_tokens") if isinstance(m.get("output_tokens"), int) else 0
                think_t = m.get("reasoning_tokens") if isinstance(m.get("reasoning_tokens"), int) else 0
                gen_t = out_t + think_t
                if gen_t <= 0 and isinstance(m.get("total_tokens"), int):
                    gen_t = int(m["total_tokens"])
                dec_val = float(gen_t) / dur_val if gen_t > 0 else 0.0
            dec_tok_s = float(dec_val or 0.0)
            if dec_tok_s <= 0:
                continue
            agg_raw = m.get("benchmark_aggregate_tok_s")
            agg_tok_s = float(agg_raw) if isinstance(agg_raw, (int, float)) and float(agg_raw) > 0 else round(dec_tok_s * slots_k, 1)
            pref_raw = m.get("prefill_tok_s")
            pref_tok_s = float(pref_raw) if isinstance(pref_raw, (int, float)) and float(pref_raw) > 0 else None
            ttft_raw = m.get("benchmark_ttft_s")
            ttft_val = float(ttft_raw) if isinstance(ttft_raw, (int, float)) and float(ttft_raw) >= 0 else None
            raw_dur_raw = m.get("benchmark_raw_duration_s")
            raw_dur = float(raw_dur_raw) if isinstance(raw_dur_raw, (int, float)) else None
            raw_out_raw = m.get("benchmark_raw_output_tokens")
            raw_out = int(raw_out_raw) if isinstance(raw_out_raw, int) else None
            base_tok = int(m.get("output_tokens") or 4000)
            rec_at = str(r["finished_at"] or r["started_at"] or _utc_now_iso())
            self._conn.execute(
                """
                INSERT OR IGNORE INTO role_perf_baselines (
                    role, endpoint, model, active_slots, context_tokens, prompt_tokens,
                    duration_s, decode_tok_s, aggregate_tok_s, prefill_tok_s, ttft_s,
                    raw_duration_s, raw_output_tokens, baseline_task_tokens, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(r["role"]),
                    str(r["endpoint"] or "unknown"),
                    str(r["model"] or "unknown"),
                    slots_k,
                    ctx_tok,
                    prompt_tok,
                    dur_val,
                    round(dec_tok_s, 1),
                    round(agg_tok_s, 1),
                    round(pref_tok_s, 1) if pref_tok_s is not None else None,
                    round(ttft_val, 3) if ttft_val is not None else None,
                    round(raw_dur, 3) if raw_dur is not None else None,
                    raw_out,
                    base_tok,
                    rec_at,
                ),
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

    def _resolve_root_session_id_locked(
        self,
        parent_id: str | None,
        explicit_root: str | None,
    ) -> str | None:
        if isinstance(explicit_root, str) and explicit_root.strip():
            return explicit_root.strip()
        if isinstance(parent_id, str) and parent_id.strip():
            pid = parent_id.strip()
            p_row = self._conn.execute(
                "SELECT parent_session_id, root_session_id FROM sessions WHERE session_id = ?",
                (pid,),
            ).fetchone()
            if p_row is not None:
                r_val = str(p_row["root_session_id"] or "").strip()
                if r_val:
                    return r_val
                p_val = str(p_row["parent_session_id"] or "").strip()
                if p_val:
                    return p_val
            return pid
        return root_session_id_from_env()

    def _row_to_push_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        proj = row["project"] if "project" in keys and row["project"] else derive_project_name(row["cwd"])
        return {
            "session_id": row["session_id"],
            "host_id": row["host_id"] or self.host_id,
            "project": proj,
            "wave_id": row["wave_id"],
            "parent_session_id": row["parent_session_id"] if "parent_session_id" in keys else None,
            "root_session_id": row["root_session_id"] if "root_session_id" in keys else None,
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
            "active_slots": row["active_slots"] if "active_slots" in keys else None,
            "max_steps": row["max_steps"] if "max_steps" in keys else None,
            "context_window": row["context_window"] if "context_window" in keys else None,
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

        if event_type == "metrics":
            cur = self._conn.execute(
                """
                UPDATE sessions
                SET last_heartbeat_at = ?, metrics_json = ?
                WHERE session_id = ?
                """,
                (now_iso, payload_str, session_id),
            )
            if cur.rowcount == 0:
                return None
            self._conn.commit()
            self._push_session_locked(session_id)
            return None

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
            if payload_len > self.max_event_bytes:
                slim = dict(payload)
                keep_budget = max(256, self.max_event_bytes // 2)
                for key in ("text", "output", "input"):
                    if isinstance(slim.get(key), str) and len(slim[key]) > keep_budget:
                        slim[key] = slim[key][:keep_budget] + f"\n...[truncated {len(slim[key]) - keep_budget} chars]"
                payload = slim
                payload_str = json.dumps(payload, separators=(",", ":"))
                payload_len = len(payload_str.encode("utf-8"))
                if payload_len > self.max_event_bytes:
                    payload = {"truncated": True, "original_event": event_type}
                    payload_str = json.dumps(payload, separators=(",", ":"))
                    payload_len = len(payload_str.encode("utf-8"))

            if cur_bytes + payload_len > self.max_event_bytes:
                target_bytes = max(0, int(self.max_event_bytes * 0.85) - payload_len)
                trimmed_any = False
                while cur_bytes > target_bytes:
                    victims = self._conn.execute(
                        """
                        SELECT id, length(CAST(payload_json AS BLOB)) AS blen
                        FROM session_events
                        WHERE session_id = ?
                          AND event_type IN ('text', 'thinking', 'tool_call', 'tool_result', 'stderr', 'metrics')
                        ORDER BY seq ASC
                        LIMIT 500
                        """,
                        (session_id,),
                    ).fetchall()
                    if not victims:
                        break
                    del_ids: list[int] = []
                    for v in victims:
                        del_ids.append(int(v["id"]))
                        cur_bytes = max(0, cur_bytes - int(v["blen"] or 0))
                        trimmed_any = True
                        if cur_bytes <= target_bytes:
                            break
                    placeholders = ", ".join("?" for _ in del_ids)
                    self._conn.execute(
                        f"DELETE FROM session_events WHERE id IN ({placeholders})",
                        tuple(del_ids),
                    )
                if not is_truncated:
                    cur_seq += 1
                    trunc_payload = {"limit_bytes": self.max_event_bytes, "mode": "rolling"}
                    trunc_json = json.dumps(trunc_payload, separators=(",", ":"))
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO session_events (session_id, seq, ts, event_type, payload_json)
                        VALUES (?, ?, ?, 'truncated', ?)
                        """,
                        (session_id, cur_seq, now_iso, trunc_json),
                    )
                    self._conn.execute(
                        "UPDATE sessions SET events_truncated = 1 WHERE session_id = ?",
                        (session_id,),
                    )
                    is_truncated = True
                    self._event_seq[session_id] = cur_seq
                    self._event_truncated.add(session_id)
                    if self._pusher is not None:
                        self._pusher.enqueue_event(
                            {
                                "session_id": session_id,
                                "seq": cur_seq,
                                "ts": now_iso,
                                "event_type": "truncated",
                                "payload": trunc_payload,
                            }
                        )
                if trimmed_any:
                    cur_bytes = max(0, cur_bytes)

        next_seq = cur_seq + 1
        self._conn.execute(
            """
            INSERT OR IGNORE INTO session_events (session_id, seq, ts, event_type, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, next_seq, now_iso, event_type, payload_str),
        )
        new_bytes = cur_bytes + payload_len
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
        root_session_id: str | None = None,
        project: str | None = None,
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
            resolved_root = self._resolve_root_session_id_locked(resolved_parent, root_session_id)
            resolved_project = derive_project_name(cwd, explicit_project=project)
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
                    host_id, project, wave_id, parent_session_id, root_session_id, last_heartbeat_at,
                    event_bytes, events_truncated, active_slots, max_steps, context_window
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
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
                    resolved_project,
                    wave_id,
                    resolved_parent,
                    resolved_root,
                    started_at,
                    int(active_slots) if active_slots is not None else None,
                    int(role.max_steps) if role.max_steps is not None else None,
                    int(role.context_window) if role.context_window is not None else None,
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
              AND tool != 'benchmark_roles'
              AND session_id NOT IN (
                SELECT session_id FROM sessions
                WHERE phase = 'finished' AND tool != 'benchmark_roles'
                ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                LIMIT ?
              )
            """,
            (self.max_finished_rows,),
        )
        bench_cap = min(self.max_finished_rows, 30)
        self._conn.execute(
            """
            DELETE FROM sessions
            WHERE phase = 'finished'
              AND tool = 'benchmark_roles'
              AND session_id NOT IN (
                SELECT session_id FROM sessions
                WHERE phase = 'finished' AND tool = 'benchmark_roles'
                ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                LIMIT ?
              )
            """,
            (bench_cap,),
        )
        self._conn.execute(
            """
            DELETE FROM session_events
            WHERE session_id NOT IN (SELECT session_id FROM sessions)
            """
        )

    def record_role_benchmark(
        self,
        *,
        role: str,
        endpoint: str,
        model: str,
        active_slots: int,
        context_tokens: int,
        prompt_tokens: int,
        duration_s: float,
        decode_tok_s: float,
        aggregate_tok_s: float | None = None,
        prefill_tok_s: float | None = None,
        ttft_s: float | None = None,
        raw_duration_s: float | None = None,
        raw_output_tokens: int | None = None,
        baseline_task_tokens: int = 4000,
    ) -> None:
        slots_k = max(1, int(active_slots))
        ctx_tok = max(0, int(context_tokens))
        agg_val = float(aggregate_tok_s) if aggregate_tok_s is not None else float(decode_tok_s) * slots_k
        rec_at = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO role_perf_baselines (
                    role, endpoint, model, active_slots, context_tokens, prompt_tokens,
                    duration_s, decode_tok_s, aggregate_tok_s, prefill_tok_s, ttft_s,
                    raw_duration_s, raw_output_tokens, baseline_task_tokens, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(role, active_slots, context_tokens) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    model = excluded.model,
                    prompt_tokens = excluded.prompt_tokens,
                    duration_s = excluded.duration_s,
                    decode_tok_s = excluded.decode_tok_s,
                    aggregate_tok_s = excluded.aggregate_tok_s,
                    prefill_tok_s = excluded.prefill_tok_s,
                    ttft_s = excluded.ttft_s,
                    raw_duration_s = excluded.raw_duration_s,
                    raw_output_tokens = excluded.raw_output_tokens,
                    baseline_task_tokens = excluded.baseline_task_tokens,
                    recorded_at = excluded.recorded_at
                """,
                (
                    str(role),
                    str(endpoint),
                    str(model),
                    slots_k,
                    ctx_tok,
                    max(0, int(prompt_tokens)),
                    float(duration_s),
                    round(float(decode_tok_s), 1),
                    round(agg_val, 1),
                    round(float(prefill_tok_s), 1) if prefill_tok_s is not None else None,
                    round(float(ttft_s), 3) if ttft_s is not None else None,
                    round(float(raw_duration_s), 3) if raw_duration_s is not None else None,
                    int(raw_output_tokens) if raw_output_tokens is not None else None,
                    max(1, int(baseline_task_tokens)),
                    rec_at,
                ),
            )
            self._conn.commit()

    def list_role_benchmarks(self, role_names: list[str] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if role_names is not None:
                wanted = [r for r in role_names if r]
                if not wanted:
                    return []
                placeholders = ", ".join("?" for _ in wanted)
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM role_perf_baselines
                    WHERE role IN ({placeholders})
                    ORDER BY role ASC, context_tokens ASC, active_slots ASC
                    """,
                    tuple(wanted),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM role_perf_baselines
                    ORDER BY role ASC, context_tokens ASC, active_slots ASC
                    """
                ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "role": str(r["role"]),
                    "endpoint": str(r["endpoint"]),
                    "model": str(r["model"]),
                    "slots": int(r["active_slots"]),
                    "target_context_tokens": int(r["context_tokens"]),
                    "prompt_tokens": int(r["prompt_tokens"] or 0),
                    "seeded_duration_s": round(float(r["duration_s"]), 2),
                    "per_slot_tok_s": round(float(r["decode_tok_s"]), 1),
                    "aggregate_tok_s": round(float(r["aggregate_tok_s"]), 1),
                    "prefill_tok_s": round(float(r["prefill_tok_s"]), 1) if r["prefill_tok_s"] is not None else None,
                    "ttft_s": round(float(r["ttft_s"]), 3) if r["ttft_s"] is not None else None,
                    "raw_duration_s": round(float(r["raw_duration_s"]), 3) if r["raw_duration_s"] is not None else None,
                    "raw_output_tokens": int(r["raw_output_tokens"]) if r["raw_output_tokens"] is not None else None,
                    "baseline_task_tokens": int(r["baseline_task_tokens"] or 4000),
                    "recorded_at": str(r["recorded_at"]),
                    "ok": True,
                    "skipped": False,
                }
            )
        return out

    def update_active_slots(self, session_id: str, active_slots: int) -> None:
        slots = max(1, int(active_slots))
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions
                SET active_slots = CASE
                    WHEN active_slots IS NULL OR active_slots < ? THEN ?
                    ELSE active_slots
                END
                WHERE session_id = ?
                """,
                (slots, slots, session_id),
            )
            self._conn.commit()
            self._push_session_locked(session_id)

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
        active_slots: int | None = None,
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
                    output_preview = ?,
                    active_slots = COALESCE(?, active_slots)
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
                    max(1, int(active_slots)) if active_slots is not None else None,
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
            "project": (row["project"] if "project" in keys and row["project"] else derive_project_name(row["cwd"])),
            "wave_id": row["wave_id"] if "wave_id" in keys else None,
            "parent_session_id": row["parent_session_id"] if "parent_session_id" in keys else None,
            "root_session_id": row["root_session_id"] if "root_session_id" in keys else None,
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
            "max_steps": row["max_steps"] if "max_steps" in keys else None,
            "context_window": row["context_window"] if "context_window" in keys else None,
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
        cap = max(1, min(int(limit), 5000))
        after = int(after_seq)
        with self._lock:
            if after == 0:
                rows = self._conn.execute(
                    """
                    SELECT seq, ts, event_type, payload_json FROM (
                        SELECT seq, ts, event_type, payload_json
                        FROM session_events
                        WHERE session_id = ?
                        ORDER BY seq DESC
                        LIMIT ?
                    )
                    ORDER BY seq ASC
                    """,
                    (session_id, cap),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT seq, ts, event_type, payload_json
                    FROM session_events
                    WHERE session_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (session_id, after, cap),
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
            wq_rows = self._conn.execute("SELECT DISTINCT host_id FROM wave_queues WHERE host_id != ''").fetchall()
            hosts.update(str(r["host_id"]) for r in wq_rows if r["host_id"])
            if not hosts and self.host_id:
                hosts.add(self.host_id)
            return sorted(hosts)

    def _prune_wave_queues_locked(self, max_finished: int = 20) -> None:
        keep = max(1, int(max_finished))
        self._conn.execute(
            """
            DELETE FROM wave_queues
            WHERE status = 'finished'
              AND wave_id NOT IN (
                  SELECT wave_id
                  FROM wave_queues
                  WHERE status = 'finished'
                  ORDER BY COALESCE(finished_at, updated_at, started_at) DESC, rowid DESC
                  LIMIT ?
              )
            """,
            (keep,),
        )

    def list_projects(self) -> list[str]:
        with self._lock:
            s_rows = self._conn.execute(
                "SELECT DISTINCT project FROM sessions WHERE project != ''"
            ).fetchall()
            w_rows = self._conn.execute(
                "SELECT DISTINCT project FROM wave_queues WHERE project != ''"
            ).fetchall()
            projects = {str(r["project"]) for r in [*s_rows, *w_rows] if r["project"]}
            return sorted(projects)

    def list_parent_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT session_id, tool, project, parent_session_id, root_session_id, status, prompt_preview,
                       started_at, COALESCE(finished_at, last_heartbeat_at, started_at) AS activity
                FROM sessions
                WHERE tool = 'orchestrate'
                   OR (parent_session_id IS NOT NULL AND parent_session_id != '')
                   OR (root_session_id IS NOT NULL AND root_session_id != '')
                ORDER BY started_at DESC, rowid DESC
                """
            ).fetchall()
            wq_rows = self._conn.execute(
                """
                SELECT wave_id, project, parent_session_id, root_session_id, status, updated_at, started_at
                FROM wave_queues
                WHERE (parent_session_id IS NOT NULL AND parent_session_id != '')
                   OR (root_session_id IS NOT NULL AND root_session_id != '')
                ORDER BY started_at DESC, rowid DESC
                """
            ).fetchall()

        parents: dict[str, dict[str, Any]] = {}
        orch_ids = {str(r["session_id"]) for r in rows if str(r["tool"] or "") == "orchestrate"}

        def _ensure_parent(pid: str, proj: str, tool_hint: str, activity: str) -> dict[str, Any]:
            entry = parents.get(pid)
            if entry is None:
                short_id = f"{pid[:12]}..." if len(pid) > 16 else pid
                entry = {
                    "id": pid,
                    "label": short_id,
                    "project": proj,
                    "tool": tool_hint,
                    "parent_session_id": None,
                    "root_session_id": None,
                    "orchestrator_count": 0,
                    "child_count": 0,
                    "active_count": 0,
                    "last_activity": activity,
                }
                parents[pid] = entry
            else:
                if not entry["project"] and proj:
                    entry["project"] = proj
                if activity and activity > entry["last_activity"]:
                    entry["last_activity"] = activity
            return entry

        for row in rows:
            sid = str(row["session_id"])
            tool = str(row["tool"] or "")
            proj = str(row["project"] or "")
            status = str(row["status"] or "")
            is_active = status in ("running", "orphaned_running", "stale")
            act = str(row["activity"] or row["started_at"] or "")
            p_id = str(row["parent_session_id"] or "").strip() or None
            r_id = str(row["root_session_id"] or "").strip() or p_id
            if tool == "orchestrate":
                entry = _ensure_parent(sid, proj, "orchestrate", act)
                preview = " ".join(str(row["prompt_preview"] or "").split())[:42]
                entry["label"] = f"{preview} ({sid})" if preview else sid
                entry["tool"] = "orchestrate"
                entry["parent_session_id"] = p_id
                entry["root_session_id"] = r_id
                if is_active:
                    entry["active_count"] += 1
                if r_id and r_id not in orch_ids:
                    root_entry = _ensure_parent(r_id, proj, "agy", act)
                    root_entry["orchestrator_count"] += 1
                    if is_active:
                        root_entry["active_count"] += 1

        for row in rows:
            tool = str(row["tool"] or "")
            if tool == "orchestrate":
                continue
            p_id = str(row["parent_session_id"] or "").strip()
            r_id = str(row["root_session_id"] or "").strip() or p_id
            proj = str(row["project"] or "")
            status = str(row["status"] or "")
            is_active = status in ("running", "orphaned_running", "stale")
            act = str(row["activity"] or row["started_at"] or "")
            if p_id:
                p_entry = _ensure_parent(p_id, proj, "agy", act)
                p_entry["child_count"] += 1
                if is_active:
                    p_entry["active_count"] += 1
            if r_id and r_id != p_id and r_id not in orch_ids:
                r_entry = _ensure_parent(r_id, proj, "agy", act)
                r_entry["child_count"] += 1
                if is_active:
                    r_entry["active_count"] += 1

        for wq in wq_rows:
            proj = str(wq["project"] or "")
            act = str(wq["updated_at"] or wq["started_at"] or "")
            for wid_ref in (str(wq["parent_session_id"] or "").strip(), str(wq["root_session_id"] or "").strip()):
                if wid_ref:
                    _ensure_parent(wid_ref, proj, "agy", act)

        return sorted(parents.values(), key=lambda x: (str(x["last_activity"]), str(x["id"])), reverse=True)

    def upsert_wave_queue(
        self,
        wave_id: str,
        *,
        status: str,
        payload: dict[str, Any],
        started_at: str | None = None,
        finished_at: str | None = None,
        project: str | None = None,
        parent_session_id: str | None = None,
        root_session_id: str | None = None,
    ) -> None:
        wid = str(wave_id or "").strip()
        if not wid:
            return
        now_iso = _utc_now_iso()
        s_at = started_at or now_iso
        payload_copy = json.loads(json.dumps(payload)) if isinstance(payload, dict) else {}
        resolved_project = str(project if project is not None else (payload_copy.get("project") or "")).strip()
        resolved_parent = (
            parent_session_id
            if parent_session_id is not None
            else (payload_copy.get("parent_session_id") or parent_session_id_from_env())
        )
        raw_root = root_session_id if root_session_id is not None else payload_copy.get("root_session_id")
        with self._lock:
            resolved_root = self._resolve_root_session_id_locked(resolved_parent, raw_root)
            self._conn.execute(
                """
                INSERT INTO wave_queues (
                    wave_id, host_id, project, parent_session_id, root_session_id,
                    status, started_at, updated_at, finished_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(wave_id) DO UPDATE SET
                    host_id = excluded.host_id,
                    project = CASE WHEN excluded.project != '' THEN excluded.project ELSE wave_queues.project END,
                    parent_session_id = COALESCE(excluded.parent_session_id, wave_queues.parent_session_id),
                    root_session_id = COALESCE(excluded.root_session_id, wave_queues.root_session_id),
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    finished_at = COALESCE(excluded.finished_at, wave_queues.finished_at),
                    payload_json = excluded.payload_json
                """,
                (
                    wid,
                    self.host_id,
                    resolved_project,
                    resolved_parent,
                    resolved_root,
                    str(status),
                    s_at,
                    now_iso,
                    finished_at,
                    json.dumps(payload_copy, separators=(",", ":")),
                ),
            )
            self._prune_wave_queues_locked()
            self._conn.commit()
            if self._pusher is not None:
                row = self._conn.execute("SELECT * FROM wave_queues WHERE wave_id = ?", (wid,)).fetchone()
                if row is not None:
                    self._pusher.enqueue_wave_queue(
                        {
                            "wave_id": row["wave_id"],
                            "host_id": row["host_id"],
                            "project": row["project"],
                            "parent_session_id": row["parent_session_id"],
                            "root_session_id": row["root_session_id"],
                            "status": row["status"],
                            "started_at": row["started_at"],
                            "updated_at": row["updated_at"],
                            "finished_at": row["finished_at"],
                            "payload": payload_copy,
                        }
                    )

    def _mark_stale_wave_queues_locked(self, stale_after_seconds: int) -> int:
        threshold = max(10, int(stale_after_seconds))
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=threshold)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self._conn.execute(
            """
            UPDATE wave_queues
            SET status = 'stale'
            WHERE status IN ('preflight', 'running')
              AND COALESCE(updated_at, started_at) < ?
            """,
            (cutoff,),
        )
        if cur.rowcount:
            self._conn.commit()
        return int(cur.rowcount or 0)

    def mark_stale_wave_queues(self, stale_after_seconds: int) -> int:
        with self._lock:
            return self._mark_stale_wave_queues_locked(stale_after_seconds)

    def _wave_queue_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            parsed = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        keys = row.keys()
        proj = (row["project"] if "project" in keys else "") or parsed.get("project") or ""
        parent_id = (
            row["parent_session_id"] if "parent_session_id" in keys and row["parent_session_id"] else parsed.get("parent_session_id")
        )
        root_id = (
            row["root_session_id"] if "root_session_id" in keys and row["root_session_id"] else parsed.get("root_session_id")
        )
        return {
            **parsed,
            "wave_id": row["wave_id"],
            "host_id": row["host_id"] or self.host_id,
            "project": proj,
            "parent_session_id": parent_id,
            "root_session_id": root_id,
            "status": row["status"],
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }

    def list_wave_queues(
        self,
        *,
        recent_limit: int = 8,
        host_id: str | None = None,
        project: str | None = None,
        parent_session_id: str | None = None,
        stale_after_seconds: int | None = None,
    ) -> list[dict[str, Any]]:
        cap = max(1, min(int(recent_limit), 50))
        with self._lock:
            if stale_after_seconds is not None:
                self._mark_stale_wave_queues_locked(stale_after_seconds)

            extra_clauses: list[str] = []
            extra_params: list[Any] = []
            if host_id:
                extra_clauses.append("host_id = ?")
                extra_params.append(host_id)
            if project:
                extra_clauses.append("project = ?")
                extra_params.append(project)
            if parent_session_id:
                extra_clauses.append("(parent_session_id = ? OR root_session_id = ?)")
                extra_params.extend([parent_session_id, parent_session_id])

            where_extra = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""

            active_rows = self._conn.execute(
                f"""
                SELECT * FROM wave_queues
                WHERE status != 'finished'{where_extra}
                ORDER BY started_at DESC, rowid DESC
                """,
                tuple(extra_params),
            ).fetchall()
            recent_rows = self._conn.execute(
                f"""
                SELECT * FROM wave_queues
                WHERE status = 'finished'{where_extra}
                ORDER BY COALESCE(finished_at, updated_at, started_at) DESC, rowid DESC
                LIMIT ?
                """,
                (*extra_params, cap),
            ).fetchall()
            return [self._wave_queue_row_to_dict(r) for r in [*active_rows, *recent_rows]]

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
        raw_wave_queues = payload.get("wave_queues") or []
        raw_events = payload.get("events") or []
        raw_heartbeats = payload.get("heartbeats") or []
        raw_endpoints = payload.get("endpoints")

        sessions_count = 0
        wave_queues_count = 0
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
                            host_id, project, wave_id, parent_session_id, root_session_id, last_heartbeat_at,
                            event_bytes, events_truncated, active_slots, max_steps, context_window
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            project = CASE WHEN excluded.project != '' THEN excluded.project ELSE sessions.project END,
                            wave_id = COALESCE(excluded.wave_id, sessions.wave_id),
                            parent_session_id = COALESCE(excluded.parent_session_id, sessions.parent_session_id),
                            root_session_id = COALESCE(excluded.root_session_id, sessions.root_session_id),
                            last_heartbeat_at = COALESCE(excluded.last_heartbeat_at, sessions.last_heartbeat_at),
                            event_bytes = MAX(sessions.event_bytes, excluded.event_bytes),
                            events_truncated = MAX(sessions.events_truncated, excluded.events_truncated),
                            active_slots = COALESCE(excluded.active_slots, sessions.active_slots),
                            max_steps = COALESCE(excluded.max_steps, sessions.max_steps),
                            context_window = COALESCE(excluded.context_window, sessions.context_window)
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
                            str(item.get("project") or "").strip() or derive_project_name(item.get("cwd")),
                            item.get("wave_id"),
                            item.get("parent_session_id"),
                            self._resolve_root_session_id_locked(item.get("parent_session_id"), item.get("root_session_id")),
                            str(item.get("last_heartbeat_at") or now_iso),
                            int(item.get("event_bytes") or 0),
                            1 if item.get("events_truncated") else 0,
                            int(item["active_slots"]) if item.get("active_slots") is not None else None,
                            int(item["max_steps"]) if item.get("max_steps") is not None else None,
                            int(item["context_window"]) if item.get("context_window") is not None else None,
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

            if isinstance(raw_wave_queues, list):
                for wq in raw_wave_queues:
                    if not isinstance(wq, dict):
                        continue
                    wid = str(wq.get("wave_id") or "").strip()
                    if not wid:
                        continue
                    wq_payload = wq.get("payload")
                    if isinstance(wq_payload, dict):
                        wq_payload_json = json.dumps(wq_payload, separators=(",", ":"))
                    elif isinstance(wq.get("payload_json"), str):
                        wq_payload_json = str(wq["payload_json"])
                    else:
                        wq_payload = {}
                        wq_payload_json = "{}"
                    wq_proj = str(
                        wq.get("project")
                        or (wq_payload.get("project") if isinstance(wq_payload, dict) else "")
                        or ""
                    ).strip()
                    wq_parent = wq.get("parent_session_id") or (
                        wq_payload.get("parent_session_id") if isinstance(wq_payload, dict) else None
                    )
                    wq_root = self._resolve_root_session_id_locked(
                        wq_parent,
                        wq.get("root_session_id") or (wq_payload.get("root_session_id") if isinstance(wq_payload, dict) else None),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO wave_queues (
                            wave_id, host_id, project, parent_session_id, root_session_id,
                            status, started_at, updated_at, finished_at, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(wave_id) DO UPDATE SET
                            host_id = excluded.host_id,
                            project = CASE WHEN excluded.project != '' THEN excluded.project ELSE wave_queues.project END,
                            parent_session_id = COALESCE(excluded.parent_session_id, wave_queues.parent_session_id),
                            root_session_id = COALESCE(excluded.root_session_id, wave_queues.root_session_id),
                            status = excluded.status,
                            updated_at = excluded.updated_at,
                            finished_at = COALESCE(excluded.finished_at, wave_queues.finished_at),
                            payload_json = excluded.payload_json
                        """,
                        (
                            wid,
                            str(wq.get("host_id") or host_id),
                            wq_proj,
                            wq_parent,
                            wq_root,
                            str(wq.get("status") or "running"),
                            str(wq.get("started_at") or now_iso),
                            str(wq.get("updated_at") or now_iso),
                            wq.get("finished_at"),
                            wq_payload_json,
                        ),
                    )
                    wave_queues_count += 1
                self._prune_wave_queues_locked()

            self._prune_finished_locked()
            self._conn.commit()

        return {
            "sessions": sessions_count,
            "wave_queues": wave_queues_count,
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
        project: str | None = None,
        parent_session_id: str | None = None,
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
            if project:
                extra_clauses.append("project = ?")
                extra_params.append(project)
            if parent_session_id:
                extra_clauses.append("(parent_session_id = ? OR session_id = ? OR root_session_id = ?)")
                extra_params.extend([parent_session_id, parent_session_id, parent_session_id])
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
        """Compute direct per-slot-count EWMA duration/tok_s and 1-slot summary per role."""
        alpha = 0.35
        cap = max(1, min(int(limit_per_role), 100))
        c_map = contention_by_role or {}

        with self._lock:
            if role_names is not None:
                wanted = [r for r in role_names if r]
                if not wanted:
                    return {}
                placeholders = ", ".join("?" for _ in wanted)
                baseline_rows = self._conn.execute(
                    f"""
                    SELECT role, active_slots, context_tokens, duration_s, decode_tok_s, recorded_at
                    FROM role_perf_baselines
                    WHERE duration_s > 0.5
                      AND role IN ({placeholders})
                    ORDER BY context_tokens ASC, active_slots ASC
                    """,
                    tuple(wanted),
                ).fetchall()
                rows = self._conn.execute(
                    f"""
                    SELECT role, tool, duration_s, metrics_json, active_slots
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
                baseline_rows = self._conn.execute(
                    """
                    SELECT role, active_slots, context_tokens, duration_s, decode_tok_s, recorded_at
                    FROM role_perf_baselines
                    WHERE duration_s > 0.5
                    ORDER BY context_tokens ASC, active_slots ASC
                    """
                ).fetchall()
                rows = self._conn.execute(
                    """
                    SELECT role, tool, duration_s, metrics_json, active_slots
                    FROM sessions
                    WHERE status = 'completed'
                      AND duration_s IS NOT NULL
                      AND duration_s > 0.5
                    ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC
                    """
                ).fetchall()

        baseline_by_slot: dict[str, dict[int, list[sqlite3.Row]]] = {}
        baseline_all: dict[str, list[sqlite3.Row]] = {}
        for brow in baseline_rows:
            r_name = str(brow["role"])
            slots_k = max(1, int(brow["active_slots"]))
            baseline_by_slot.setdefault(r_name, {}).setdefault(slots_k, []).append(brow)
            baseline_all.setdefault(r_name, []).append(brow)

        grouped_by_slot: dict[str, dict[int, list[sqlite3.Row]]] = {}
        grouped_all: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            r_name = str(row["role"])
            slots_k = max(1, int(row["active_slots"])) if row["active_slots"] is not None else 1
            slot_bucket = grouped_by_slot.setdefault(r_name, {}).setdefault(slots_k, [])
            if len(slot_bucket) < cap:
                slot_bucket.append(row)
            all_bucket = grouped_all.setdefault(r_name, [])
            if len(all_bucket) < max(cap, 60):
                all_bucket.append(row)

        def _extract_gen_tok(raw_metrics: Any) -> int:
            if not isinstance(raw_metrics, str) or not raw_metrics:
                return 0
            try:
                m = json.loads(raw_metrics)
            except json.JSONDecodeError:
                return 0
            if not isinstance(m, dict):
                return 0
            out_tok = m.get("output_tokens") if isinstance(m.get("output_tokens"), int) else 0
            think_tok = m.get("reasoning_tokens") if isinstance(m.get("reasoning_tokens"), int) else 0
            gen_tok = out_tok + think_tok
            if gen_tok <= 0 and isinstance(m.get("total_tokens"), int) and m["total_tokens"] > 0:
                gen_tok = m["total_tokens"]
            return max(0, int(gen_tok))

        stats: dict[str, dict[str, Any]] = {}
        if role_names is not None:
            for r_name in role_names:
                if r_name:
                    stats[r_name] = {
                        "samples": 0,
                        "ewma_duration_s": None,
                        "ewma_tok_s": None,
                        "by_slots": {},
                    }

        for r_name in sorted(set(baseline_by_slot.keys()) | set(grouped_by_slot.keys())):
            b_slot_map = baseline_by_slot.get(r_name) or {}
            s_slot_map = grouped_by_slot.get(r_name) or {}
            c_factor = max(0.0, float(c_map.get(r_name, 0.45)))
            by_slots_out: dict[str, dict[str, Any]] = {}
            total_samples = 0

            for k in sorted(set(b_slot_map.keys()) | set(s_slot_map.keys())):
                b_rows = b_slot_map.get(k) or []
                s_rows = s_slot_map.get(k) or []
                k_dur: float | None = None
                k_tok: float | None = None
                if b_rows:
                    k_dur = sum(float(br["duration_s"]) for br in b_rows) / len(b_rows)
                    dec_rates = [float(br["decode_tok_s"]) for br in b_rows if float(br["decode_tok_s"] or 0) > 0]
                    if dec_rates:
                        k_tok = sum(dec_rates) / len(dec_rates)
                    real_rows = [sr for sr in s_rows if sr["tool"] != "benchmark_roles"]
                    for row in reversed(real_rows):
                        dur = float(row["duration_s"])
                        k_dur = dur if k_dur is None else (alpha * dur + (1.0 - alpha) * k_dur)
                        gen_tok = _extract_gen_tok(row["metrics_json"])
                        if gen_tok > 0:
                            tok_rate = float(gen_tok) / dur
                            k_tok = tok_rate if k_tok is None else (alpha * tok_rate + (1.0 - alpha) * k_tok)
                    bucket_samples = len(b_rows) + len(real_rows)
                else:
                    for row in reversed(s_rows):
                        dur = float(row["duration_s"])
                        k_dur = dur if k_dur is None else (alpha * dur + (1.0 - alpha) * k_dur)
                        gen_tok = _extract_gen_tok(row["metrics_json"])
                        if gen_tok > 0:
                            tok_rate = float(gen_tok) / dur
                            k_tok = tok_rate if k_tok is None else (alpha * tok_rate + (1.0 - alpha) * k_tok)
                    bucket_samples = len(s_rows)

                total_samples += bucket_samples
                by_slots_out[str(k)] = {
                    "samples": bucket_samples,
                    "ewma_duration_s": round(k_dur, 2) if k_dur is not None else None,
                    "ewma_tok_s": round(k_tok, 1) if k_tok is not None else None,
                }

            # Top-level 1-slot summary prefers direct k=1 observations; falls back to
            # contention_factor normalization only when k=1 has never been observed directly.
            if "1" in by_slots_out and by_slots_out["1"]["ewma_duration_s"] is not None:
                top_dur = by_slots_out["1"]["ewma_duration_s"]
                top_tok = by_slots_out["1"]["ewma_tok_s"]
            else:
                norm_dur_ewma: float | None = None
                norm_tok_ewma: float | None = None
                b_all = baseline_all.get(r_name) or []
                if b_all:
                    norm_durs = [
                        float(br["duration_s"]) / (1.0 + c_factor * (max(1, int(br["active_slots"])) - 1))
                        for br in b_all
                    ]
                    norm_toks = [
                        float(br["decode_tok_s"]) * (1.0 + c_factor * (max(1, int(br["active_slots"])) - 1))
                        for br in b_all
                        if float(br["decode_tok_s"] or 0) > 0
                    ]
                    norm_dur_ewma = sum(norm_durs) / len(norm_durs)
                    if norm_toks:
                        norm_tok_ewma = sum(norm_toks) / len(norm_toks)
                    tail_sessions = [sr for sr in grouped_all.get(r_name, []) if sr["tool"] != "benchmark_roles"]
                else:
                    tail_sessions = grouped_all.get(r_name, [])
                for row in reversed(tail_sessions):
                    dur = float(row["duration_s"])
                    slots = max(1, int(row["active_slots"])) if row["active_slots"] is not None else 1
                    scale = 1.0 + c_factor * (slots - 1)
                    norm_dur = dur / scale
                    norm_dur_ewma = norm_dur if norm_dur_ewma is None else (alpha * norm_dur + (1.0 - alpha) * norm_dur_ewma)
                    gen_tok = _extract_gen_tok(row["metrics_json"])
                    if gen_tok > 0:
                        norm_tok_s = (float(gen_tok) / dur) * scale
                        norm_tok_ewma = (
                            norm_tok_s
                            if norm_tok_ewma is None
                            else (alpha * norm_tok_s + (1.0 - alpha) * norm_tok_ewma)
                        )
                top_dur = round(norm_dur_ewma, 2) if norm_dur_ewma is not None else None
                top_tok = round(norm_tok_ewma, 1) if norm_tok_ewma is not None else None

            stats[r_name] = {
                "samples": total_samples,
                "ewma_duration_s": top_dur,
                "ewma_tok_s": top_tok,
                "by_slots": by_slots_out,
            }
        return stats

    def get_observed_role_metadata(self) -> dict[str, dict[str, Any]]:
        """Return latest observed role metadata and active slot counts from SQLite sessions."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, endpoint, model, mode, backend, effort, status, active_slots, started_at
                FROM sessions
                WHERE role IS NOT NULL AND role != ''
                ORDER BY started_at DESC, rowid DESC
                """
            ).fetchall()

        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            r_name = str(row["role"])
            info = out.get(r_name)
            if info is None:
                info = {
                    "role": r_name,
                    "endpoint": str(row["endpoint"] or "unknown"),
                    "model": str(row["model"] or "unknown"),
                    "mode": str(row["mode"] or "edit"),
                    "backend": str(row["backend"] or "opencode"),
                    "effort": str(row["effort"] or "medium"),
                    "active_slots": 0,
                    "observed_max_slots": 1,
                }
                out[r_name] = info
            if row["status"] in ("running", "orphaned_running"):
                info["active_slots"] += 1
            if row["active_slots"] is not None:
                info["observed_max_slots"] = max(int(info["observed_max_slots"]), int(row["active_slots"]))
        return out
