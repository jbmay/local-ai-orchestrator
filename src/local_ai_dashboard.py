#!/usr/bin/env python3
"""Local-first and hub-capable HTTP + SSE monitoring dashboard for local-ai-orchestrator."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.server
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from local_ai_benchmark import run_role_benchmark
from local_ai_config import (
    OrchestratorConfig,
    __version__,
    default_hub_db_path,
    effective_role_concurrency,
    load_config,
    resolve_dashboard_token,
)
from local_ai_dashboard_ui import DASHBOARD_HTML
from local_ai_runner import probe_endpoint
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake
from local_ai_wave import project_role_slot_durations

MAX_INGEST_BYTES = 10 * 1024 * 1024


def _enrich_session_limits(sess: dict[str, Any], cfg: OrchestratorConfig) -> dict[str, Any]:
    """Fill missing max_steps / context_window from local role config for pre-migration rows."""
    role_name = str(sess.get("role") or "")
    role_cfg = cfg.roles.get(role_name) if role_name else None
    if role_cfg is not None:
        if sess.get("max_steps") is None and role_cfg.max_steps is not None:
            sess["max_steps"] = int(role_cfg.max_steps)
        if sess.get("context_window") is None and role_cfg.context_window is not None:
            sess["context_window"] = int(role_cfg.context_window)
    return sess


class DashboardApp:
    """Core state, endpoint probing cache, and SessionStore coordination for the dashboard."""

    def __init__(
        self,
        *,
        mode: str = "local",
        config_path: Path | None = None,
        db_path: Path | None = None,
        max_finished_rows: int | None = None,
        stale_seconds: int = 60,
        ingest_token: str | None = None,
        ui_token: str | None = None,
        allow_unauthenticated_ingest: bool = False,
        probe_ttl_seconds: float = 5.0,
    ) -> None:
        if mode not in ("local", "hub"):
            raise ValueError(f"Invalid dashboard mode {mode!r}; expected 'local' or 'hub'.")
        self.mode = mode
        self.config_path = config_path
        self.stale_seconds = max(10, int(stale_seconds))
        self.ingest_token = ingest_token
        self.ui_token = ui_token
        self.allow_unauthenticated_ingest = bool(allow_unauthenticated_ingest)
        self.probe_ttl_seconds = max(0.5, float(probe_ttl_seconds))

        cfg = load_config(self.config_path)
        if db_path is not None:
            resolved_db = db_path.expanduser()
        elif mode == "hub":
            resolved_db = default_hub_db_path()
        else:
            resolved_db = cfg.state_db

        default_max_rows = 500 if mode == "hub" else cfg.dashboard.max_finished_rows
        self.max_finished_rows = max(10, int(max_finished_rows if max_finished_rows is not None else default_max_rows))

        self.store = SessionStore(
            resolved_db,
            max_finished_rows=self.max_finished_rows,
            host_id=cfg.dashboard.host_id,
            max_event_bytes=cfg.dashboard.max_session_event_bytes,
            dashboard=None,  # Dashboard reads/receives state; it never pushes to itself.
            reconcile_local_pids=(mode == "local"),
        )

        self.notify_cond = threading.Condition()
        self._probe_lock = threading.Lock()
        self._probe_ts = 0.0
        self._probe_cache: dict[str, Any] = {}
        self._benchmark_lock = threading.Lock()
        self._benchmark_running = False
        self._benchmark_cancelling = False
        self._benchmark_cancel_event: threading.Event | None = None
        self._benchmark_progress: dict[str, Any] | None = None
        self._benchmark_thread: threading.Thread | None = None
        self._last_benchmark: dict[str, Any] | None = None

    def close(self) -> None:
        t: threading.Thread | None
        cancel_ev: threading.Event | None
        with self._benchmark_lock:
            t = self._benchmark_thread
            cancel_ev = self._benchmark_cancel_event
        if cancel_ev is not None:
            cancel_ev.set()
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self.store.close()

    def notify(self) -> None:
        with self.notify_cond:
            self.notify_cond.notify_all()

    def invalidate_probe_cache(self) -> None:
        with self._probe_lock:
            self._probe_ts = 0.0

    def probe_endpoints(self, *, force: bool = False) -> tuple[OrchestratorConfig, dict[str, Any]]:
        cfg = load_config(self.config_path)
        if not cfg.exists or cfg.load_error is not None or not cfg.endpoints:
            return cfg, {}

        with self._probe_lock:
            now = time.monotonic()
            if not force and self._probe_cache and (now - self._probe_ts < self.probe_ttl_seconds):
                return cfg, dict(self._probe_cache)

        roles_by_endpoint: dict[str, list[str]] = {}
        for role in cfg.roles.values():
            roles_by_endpoint.setdefault(role.endpoint, []).append(role.model)

        probed = {
            ep_name: probe_endpoint(ep, sorted(set(roles_by_endpoint.get(ep_name, []))))
            for ep_name, ep in cfg.endpoints.items()
        }
        with self._probe_lock:
            self._probe_cache = dict(probed)
            self._probe_ts = time.monotonic()
        return cfg, probed

    def _build_worker_roles(
        self,
        cfg: OrchestratorConfig,
        work_queues: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        observed_meta = self.store.get_observed_role_metadata()
        queue_role_meta: dict[str, dict[str, Any]] = {}
        for wq in reversed(work_queues):
            for r_item in wq.get("roles") or []:
                if isinstance(r_item, dict) and r_item.get("role"):
                    queue_role_meta[str(r_item["role"])] = r_item

        all_known_roles = set(cfg.roles.keys()) | set(observed_meta.keys()) | set(queue_role_meta.keys())
        local_configured_only = self.mode == "local" and cfg.exists and cfg.load_error is None
        role_names = sorted(cfg.roles.keys()) if local_configured_only else sorted(all_known_roles)
        if not role_names:
            return []

        contention_by_role: dict[str, float] = {}
        for r_name in role_names:
            if r_name in cfg.roles:
                r_obj = cfg.roles[r_name]
                ep_obj = cfg.endpoints.get(r_obj.endpoint)
                c_val = float(ep_obj.contention_factor) if ep_obj is not None else 0.45
            elif r_name in queue_role_meta and queue_role_meta[r_name].get("contention_factor") is not None:
                c_val = float(queue_role_meta[r_name]["contention_factor"])
            else:
                c_val = 0.45
            contention_by_role[r_name] = max(0.0, c_val)

        perf_stats = self.store.get_role_perf_stats(role_names, contention_by_role=contention_by_role)

        active_by_endpoint: dict[str, int] = {}
        for r_name in all_known_roles:
            obs = observed_meta.get(r_name) or {}
            if r_name in cfg.roles:
                ep_name = cfg.roles[r_name].endpoint
            else:
                ep_name = str(obs.get("endpoint") or queue_role_meta.get(r_name, {}).get("endpoint") or "unknown")
            active_slots = int(obs.get("active_slots") or 0)
            active_by_endpoint[ep_name] = active_by_endpoint.get(ep_name, 0) + active_slots

        rows: list[dict[str, Any]] = []
        for r_name in role_names:
            configured = r_name in cfg.roles
            obs = observed_meta.get(r_name) or {}
            q_meta = queue_role_meta.get(r_name) or {}
            perf = perf_stats.get(r_name) or {}

            if configured:
                r_obj = cfg.roles[r_name]
                ep_name = r_obj.endpoint
                model = r_obj.model_spec
                mode = r_obj.mode
                default_effort = r_obj.default_effort
                max_conc = effective_role_concurrency(r_obj)
            else:
                ep_name = str(obs.get("endpoint") or q_meta.get("endpoint") or "unknown")
                model = str(obs.get("model") or q_meta.get("model") or "unknown")
                mode = str(obs.get("mode") or q_meta.get("mode") or "edit")
                default_effort = str(obs.get("effort") or "medium")
                max_conc = max(1, int(obs.get("observed_max_slots") or 1), int(q_meta.get("max_concurrency") or 1))

            c_factor = contention_by_role.get(r_name, 0.45)
            samples = int(perf.get("samples") or 0)
            ewma_dur = perf.get("ewma_duration_s")
            ewma_tok_s = perf.get("ewma_tok_s")
            cold_start = not (samples > 0 and ewma_dur is not None)
            rows.append(
                {
                    "role": r_name,
                    "configured": configured,
                    "endpoint": ep_name,
                    "model": model,
                    "mode": mode,
                    "default_effort": default_effort,
                    "max_concurrency": max_conc,
                    "active_slots": int(obs.get("active_slots") or 0),
                    "endpoint_active_slots": active_by_endpoint.get(ep_name, 0),
                    "contention_factor": round(c_factor, 3),
                    "samples": samples,
                    "ewma_duration_s": ewma_dur,
                    "ewma_tok_s": ewma_tok_s,
                    "by_slots": perf.get("by_slots") or {},
                    "cold_start": cold_start,
                    "base_estimate_s": ewma_dur if ewma_dur is not None else 120.0,
                    "projected_slot_durations": project_role_slot_durations(
                        ewma_dur,
                        ewma_tok_s,
                        c_factor,
                        max_conc,
                        by_slots=perf.get("by_slots"),
                    ),
                }
            )

        def _sort_key(item: dict[str, Any]) -> tuple[int, float, float, int, str]:
            if not item["cold_start"]:
                dur = float(item["ewma_duration_s"] or 120.0)
                tok = float(item["ewma_tok_s"] or 0.0)
                return (0, dur, -tok, int(item["max_concurrency"]), str(item["role"]))
            conc = int(item["max_concurrency"])
            return (1, float(conc), 0.0, conc, str(item["role"]))

        rows.sort(key=_sort_key)
        rank = 1
        for item in rows:
            if not item["cold_start"]:
                item["speed_rank"] = rank
                rank += 1
            else:
                item["speed_rank"] = None
        return rows

    def start_benchmark(self, options: dict[str, Any] | None = None) -> tuple[bool, int, dict[str, Any]]:
        if self.mode != "local":
            return False, 403, {"ok": False, "error": "Role benchmarking is disabled in read-only hub mode."}
        opts = options or {}
        raw_ctx = opts.get("context_sizes")
        ctx_sizes: list[int] | None = None
        if isinstance(raw_ctx, list):
            ctx_sizes = []
            for item in raw_ctx:
                if isinstance(item, bool):
                    continue
                try:
                    ctx_sizes.append(int(item))
                except (TypeError, ValueError):
                    continue
        cancel_ev = threading.Event()
        with self._benchmark_lock:
            if self._benchmark_running:
                return False, 409, {"ok": False, "error": "A role benchmark is already running."}
            self._benchmark_running = True
            self._benchmark_cancelling = False
            self._benchmark_cancel_event = cancel_ev
            self._benchmark_progress = {"completed_steps": 0, "total_steps": 0, "points": []}

        cfg = load_config(self.config_path)

        def _on_progress(snap: dict[str, Any]) -> None:
            with self._benchmark_lock:
                self._benchmark_progress = dict(snap)
            self.notify()

        def _worker() -> None:
            try:
                _, report = run_role_benchmark(
                    cfg,
                    self.store,
                    role_names=opts.get("roles") if isinstance(opts.get("roles"), list) else None,
                    mode=str(opts.get("mode") or "api"),
                    samples=int(opts.get("samples", 1)),
                    max_tokens=int(opts.get("max_tokens", 384)),
                    baseline_task_tokens=int(opts.get("baseline_task_tokens", 4000)),
                    test_concurrency=bool(opts.get("test_concurrency", True)),
                    backend=opts.get("backend"),
                    wake=bool(opts.get("wake", True)),
                    seed_store=bool(opts.get("seed_store", True)),
                    timeout_seconds=int(opts.get("timeout_seconds", 180)),
                    cancel_event=cancel_ev,
                    context_sizes=ctx_sizes,
                    cache_bust=bool(opts.get("cache_bust", True)),
                    on_progress=_on_progress,
                )
                with self._benchmark_lock:
                    self._last_benchmark = report
            except Exception as exc:  # noqa: BLE001
                with self._benchmark_lock:
                    self._last_benchmark = {"ok": False, "error": str(exc)}
            finally:
                with self._benchmark_lock:
                    self._benchmark_running = False
                    self._benchmark_cancelling = False
                    self._benchmark_cancel_event = None
                    self._benchmark_progress = None
                self.notify()

        th = threading.Thread(target=_worker, name="local-ai-dashboard-benchmark", daemon=True)
        with self._benchmark_lock:
            self._benchmark_thread = th
        th.start()
        self.notify()
        return True, 202, {"ok": True, "started": True}

    def cancel_benchmark(self) -> tuple[bool, int, dict[str, Any]]:
        if self.mode != "local":
            return False, 403, {"ok": False, "error": "Role benchmarking is disabled in read-only hub mode."}
        with self._benchmark_lock:
            if not self._benchmark_running or self._benchmark_cancel_event is None:
                return False, 409, {"ok": False, "error": "No role benchmark is currently running."}
            self._benchmark_cancelling = True
            cancel_ev = self._benchmark_cancel_event
        cancel_ev.set()
        self.notify()
        return True, 200, {"ok": True, "cancelling": True}

    def build_overview(
        self,
        *,
        force_probe: bool = False,
        host_id: str | None = None,
        project: str | None = None,
        parent_session_id: str | None = None,
        role: str | None = None,
        status: str | None = None,
        backend: str | None = None,
    ) -> dict[str, Any]:
        cfg, probed = self.probe_endpoints(force=force_probe)

        merged_endpoints: dict[str, Any] = {}
        for ep_name, ep_data in probed.items():
            merged_endpoints[ep_name] = {
                **ep_data,
                "name": ep_name,
                "source": self.mode,
                "host_id": cfg.dashboard.host_id if self.mode == "local" else None,
                "sources": [self.mode],
            }

        if self.mode == "hub":
            host_eps = self.store.list_host_endpoints()
            for h_id, ep_map in host_eps.items():
                for ep_name, ep_data in ep_map.items():
                    existing = merged_endpoints.get(ep_name)
                    if existing is not None and (
                        str(existing.get("url") or "").rstrip("/") == str(ep_data.get("url") or "").rstrip("/")
                    ):
                        sources = list(existing.get("sources") or [])
                        if h_id not in sources:
                            sources.append(h_id)
                        existing["sources"] = sources
                        existing.setdefault("host_reports", {})[h_id] = ep_data
                        if not existing.get("reachable") and ep_data.get("reachable"):
                            existing["host_reachable"] = True
                    else:
                        key = f"{h_id}/{ep_name}"
                        merged_endpoints[key] = {
                            **ep_data,
                            "name": ep_name,
                            "host_id": h_id,
                            "source": "host",
                            "sources": [h_id],
                        }

        sessions = self.store.snapshot(
            recent_limit=min(self.max_finished_rows, 200),
            host_id=host_id or None,
            project=project or None,
            parent_session_id=parent_session_id or None,
            role=role or None,
            status=status or None,
            backend=backend or None,
            stale_after_seconds=self.stale_seconds if self.mode == "hub" else None,
        )

        work_queues = self.store.list_wave_queues(
            recent_limit=8,
            host_id=host_id or None,
            project=project or None,
            parent_session_id=parent_session_id or None,
            stale_after_seconds=self.stale_seconds if self.mode == "hub" else None,
        )
        worker_roles = self._build_worker_roles(cfg, work_queues)

        all_roles = set(cfg.roles.keys())
        for item in sessions["active"] + sessions["recent"]:
            _enrich_session_limits(item, cfg)
            if item.get("role"):
                all_roles.add(str(item["role"]))
            item_metrics = item.get("metrics")
            pe_info = item_metrics.get("plan_execute") if isinstance(item_metrics, dict) else None
            if isinstance(pe_info, dict):
                for agent_key in ("planner", "executor"):
                    agent_meta = pe_info.get(agent_key)
                    if isinstance(agent_meta, dict) and agent_meta.get("role"):
                        all_roles.add(str(agent_meta["role"]))

        with self._benchmark_lock:
            benchmark_running = self._benchmark_running
            benchmark_cancelling = self._benchmark_cancelling
            benchmark_progress = dict(self._benchmark_progress) if self._benchmark_progress is not None else None
            last_benchmark = self._last_benchmark

        persisted_benchmarks = (
            self.store.list_role_benchmarks(sorted(cfg.roles.keys()))
            if (self.mode == "local" and cfg.exists and cfg.load_error is None)
            else self.store.list_role_benchmarks()
        )

        return {
            "mode": self.mode,
            "version": __version__,
            "host_id": cfg.dashboard.host_id,
            "capabilities": {
                "can_cancel": self.mode == "local",
                "can_wake": self.mode == "local",
                "can_benchmark": self.mode == "local",
            },
            "endpoints": merged_endpoints,
            "sessions": sessions,
            "hosts": self.store.list_hosts(),
            "projects": self.store.list_projects(),
            "parent_sessions": self.store.list_parent_sessions(),
            "roles": sorted(all_roles),
            "worker_roles": worker_roles,
            "work_queues": work_queues,
            "benchmark_running": benchmark_running,
            "benchmark_cancelling": benchmark_cancelling,
            "benchmark_progress": benchmark_progress,
            "persisted_benchmarks": persisted_benchmarks,
            "last_benchmark": last_benchmark,
        }

    def get_session_payload(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
    ) -> dict[str, Any] | None:
        if self.mode == "hub":
            self.store.mark_stale_sessions(self.stale_seconds)
        sess = self.store.get(session_id, include_full_output=True)
        if sess is None:
            return None
        if sess.get("max_steps") is None or sess.get("context_window") is None:
            _enrich_session_limits(sess, load_config(self.config_path))
        events = self.store.list_events(session_id, after_seq=after_seq, limit=limit)
        return {"session": sess, "events": events}


class DashboardServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: DashboardApp) -> None:
        self.app = app
        self.stop_event = threading.Event()
        super().__init__(server_address, _DashboardHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        self.app.notify()
        super().shutdown()


def _extract_bearer(header_val: str | None) -> str | None:
    if not header_val:
        return None
    parts = header_val.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


class _DashboardHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DashboardServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _check_ui_auth(self, query: dict[str, list[str]]) -> bool:
        expected = self.server.app.ui_token
        if not expected:
            return True
        provided = _extract_bearer(self.headers.get("Authorization"))
        if not provided and "token" in query and query["token"]:
            provided = query["token"][0]
        if provided and hmac.compare_digest(provided, expected):
            return True
        self._send_json(401, {"ok": False, "error": "Unauthorized"})
        return False

    def _check_ingest_auth(self) -> bool:
        app = self.server.app
        if app.mode != "hub":
            self._send_json(403, {"ok": False, "error": "Ingest is only enabled in hub mode."})
            return False
        if not app.ingest_token:
            if app.allow_unauthenticated_ingest:
                return True
            self._send_json(401, {"ok": False, "error": "Ingest token not configured."})
            return False
        provided = _extract_bearer(self.headers.get("Authorization"))
        if provided and hmac.compare_digest(provided, app.ingest_token):
            return True
        self._send_json(401, {"ok": False, "error": "Invalid or missing bearer token."})
        return False

    def _read_json_body(self) -> tuple[bool, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(411, {"ok": False, "error": "Content-Length header is required."})
            return False, None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length header."})
            return False, None
        if length < 0 or length > MAX_INGEST_BYTES:
            self._send_json(413, {"ok": False, "error": f"Payload exceeds {MAX_INGEST_BYTES} bytes."})
            return False, None
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._send_json(400, {"ok": False, "error": f"Invalid JSON body: {exc}"})
            return False, None
        if not isinstance(parsed, dict):
            self._send_json(400, {"ok": False, "error": "JSON body must be an object."})
            return False, None
        return True, parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        app = self.server.app

        if path == "/healthz":
            self._send_json(200, {"status": "ok", "mode": app.mode, "version": __version__})
            return

        if not self._check_ui_auth(query):
            return

        if path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
            return

        if path == "/api/v1/overview":
            force = (query.get("refresh") or [""])[0] in ("1", "true", "yes")
            ov = app.build_overview(
                force_probe=force,
                host_id=(query.get("host_id") or [None])[0],
                project=(query.get("project") or [None])[0],
                parent_session_id=(query.get("parent_session_id") or [None])[0],
                role=(query.get("role") or [None])[0],
                status=(query.get("status") or [None])[0],
                backend=(query.get("backend") or [None])[0],
            )
            self._send_json(200, ov)
            return

        if path.startswith("/api/v1/sessions/"):
            sid = urllib.parse.unquote(path[len("/api/v1/sessions/") :]).strip("/")
            if not sid or "/" in sid:
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            try:
                after_seq = int((query.get("after_seq") or ["0"])[0])
                limit = int((query.get("limit") or ["500"])[0])
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid after_seq or limit"})
                return
            detail = app.get_session_payload(sid, after_seq=after_seq, limit=limit)
            if detail is None:
                self._send_json(404, {"ok": False, "error": f"Unknown session_id '{sid}'."})
                return
            self._send_json(200, detail)
            return

        if path == "/api/v1/events/stream":
            sid_raw = (query.get("session_id") or [""])[0].strip()
            try:
                after_seq = int((query.get("after_seq") or ["0"])[0])
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid after_seq"})
                return
            self._handle_sse(sid_raw or None, after_seq)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        app = self.server.app

        if path == "/api/v1/ingest":
            if not self._check_ingest_auth():
                return
            ok_body, body = self._read_json_body()
            if not ok_body:
                return
            counts = app.store.upsert_remote_batch(body)
            app.notify()
            self._send_json(200, {"ok": True, "ingested": counts})
            return

        if not self._check_ui_auth(query):
            return

        if path == "/api/v1/benchmark":
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len or raw_len == "0":
                opts: dict[str, Any] = {}
            else:
                ok_body, opts = self._read_json_body()
                if not ok_body:
                    return
            _, code, payload = app.start_benchmark(opts)
            self._send_json(code, payload)
            return

        if path == "/api/v1/benchmark/cancel":
            _, code, payload = app.cancel_benchmark()
            self._send_json(code, payload)
            return

        if path.startswith("/api/v1/sessions/") and path.endswith("/cancel"):
            if app.mode != "local":
                self._send_json(403, {"ok": False, "error": "Cancel is disabled in read-only hub mode."})
                return
            sid = urllib.parse.unquote(path[len("/api/v1/sessions/") : -len("/cancel")]).strip("/")
            if not sid:
                self._send_json(404, {"ok": False, "error": "Missing session_id"})
                return
            ok, msg, row = app.store.cancel(sid)
            app.notify()
            self._send_json(200 if row is not None else 404, {"ok": ok, "message": msg, "session": row})
            return

        if path.startswith("/api/v1/endpoints/") and path.endswith("/wake"):
            if app.mode != "local":
                self._send_json(403, {"ok": False, "error": "Wake is disabled in read-only hub mode."})
                return
            ep_name = urllib.parse.unquote(path[len("/api/v1/endpoints/") : -len("/wake")]).strip("/")
            cfg = load_config(app.config_path)
            ep, err = cfg.get_endpoint(ep_name)
            if err or ep is None:
                self._send_json(404, {"ok": False, "message": err or "Unknown endpoint."})
                return
            if ep.wake is None:
                self._send_json(400, {"ok": False, "message": f"Endpoint '{ep_name}' has no wake configuration."})
                return
            ok, msg = ensure_endpoint_awake(ep)
            app.invalidate_probe_cache()
            app.notify()
            self._send_json(200 if ok else 502, {"ok": ok, "message": msg})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def _sse_write(self, chunk: str) -> bool:
        try:
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _handle_sse(self, session_id: str | None, after_seq: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        app = self.server.app
        stop_event = self.server.stop_event
        last_keepalive = time.monotonic()

        if session_id is not None:
            cursor = max(0, int(after_seq))
            last_session_sig = ""
            while not stop_event.is_set():
                if app.mode == "hub":
                    app.store.mark_stale_sessions(app.stale_seconds)
                sess = app.store.get(session_id, include_full_output=True)
                if sess is None:
                    self._sse_write(f"event: error\ndata: {json.dumps({'error': 'Session not found'})}\n\n")
                    return
                if sess.get("max_steps") is None or sess.get("context_window") is None:
                    _enrich_session_limits(sess, load_config(app.config_path))

                sig = json.dumps(
                    {
                        "status": sess.get("status"),
                        "phase": sess.get("phase"),
                        "worker_pid": sess.get("worker_pid"),
                        "metrics": sess.get("metrics"),
                        "duration_s": sess.get("duration_s"),
                        "events_truncated": sess.get("events_truncated"),
                    },
                    sort_keys=True,
                )
                if sig != last_session_sig:
                    if not self._sse_write(f"event: session\ndata: {json.dumps(sess, separators=(',', ':'))}\n\n"):
                        return
                    last_session_sig = sig
                    last_keepalive = time.monotonic()

                events = app.store.list_events(session_id, after_seq=cursor, limit=500)
                if events:
                    payload = json.dumps({"events": events}, separators=(",", ":"))
                    if not self._sse_write(f"event: transcript\ndata: {payload}\n\n"):
                        return
                    cursor = int(events[-1]["seq"])
                    last_keepalive = time.monotonic()

                if sess.get("phase") == "finished" and not app.store.list_events(session_id, after_seq=cursor, limit=1):
                    self._sse_write(
                        f"event: done\ndata: {json.dumps({'status': sess.get('status')})}\n\n"
                    )
                    return

                now_mono = time.monotonic()
                if now_mono - last_keepalive >= 15.0:
                    if not self._sse_write(": keepalive\n\n"):
                        return
                    last_keepalive = now_mono

                if app.mode == "hub":
                    with app.notify_cond:
                        if not stop_event.is_set():
                            app.notify_cond.wait(timeout=0.25)
                else:
                    stop_event.wait(0.25)
            return

        last_digest = ""
        last_push_mono = 0.0
        while not stop_event.is_set():
            now_mono = time.monotonic()
            ov = app.build_overview(force_probe=False)
            # Hash volatile fields excluding elapsed_s drift so idle dashboards don't spam SSE frames.
            digest_payload = {
                "endpoints": ov["endpoints"],
                "active": [
                    {k: v for k, v in s.items() if k != "elapsed_s"}
                    for s in ov["sessions"]["active"]
                ],
                "recent": [s.get("session_id") + ":" + str(s.get("status")) for s in ov["sessions"]["recent"]],
                "hosts": ov["hosts"],
                "projects": ov.get("projects"),
                "parent_sessions": ov.get("parent_sessions"),
                "benchmark_running": ov.get("benchmark_running"),
                "benchmark_cancelling": ov.get("benchmark_cancelling"),
                "benchmark_progress": ov.get("benchmark_progress"),
                "persisted_benchmarks": ov.get("persisted_benchmarks"),
                "last_benchmark": ov.get("last_benchmark"),
                "worker_roles": ov.get("worker_roles"),
                "work_queues": ov.get("work_queues"),
            }
            digest = hashlib.sha256(
                json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

            has_active_queue = any(
                wq.get("status") in ("preflight", "running")
                for wq in (ov.get("work_queues") or [])
            )
            if digest != last_digest or ((ov["sessions"]["active_count"] > 0 or has_active_queue or ov.get("benchmark_running")) and now_mono - last_push_mono >= 5.0):
                if not self._sse_write(f"event: overview\ndata: {json.dumps(ov, separators=(',', ':'))}\n\n"):
                    return
                last_digest = digest
                last_push_mono = now_mono
                last_keepalive = now_mono
            elif now_mono - last_keepalive >= 15.0:
                if not self._sse_write(": keepalive\n\n"):
                    return
                last_keepalive = now_mono

            if app.mode == "hub":
                with app.notify_cond:
                    if not stop_event.is_set():
                        app.notify_cond.wait(timeout=1.0)
            else:
                stop_event.wait(1.0)


def main(argv: list[str] | None = None) -> int:
    env_mode = os.environ.get("LOCAL_AI_DASHBOARD_MODE", "").strip().lower() or "local"
    env_host = os.environ.get("LOCAL_AI_DASHBOARD_HOST", "").strip() or None
    env_port_raw = os.environ.get("LOCAL_AI_DASHBOARD_PORT", "").strip()
    env_port = int(env_port_raw) if env_port_raw else None
    env_stale_raw = os.environ.get("LOCAL_AI_DASHBOARD_STALE_SECONDS", "").strip()
    env_stale = int(env_stale_raw) if env_stale_raw else 60

    parser = argparse.ArgumentParser(
        prog="local-ai-dashboard",
        description="Live local-first and hub-capable monitoring dashboard for local-ai-orchestrator.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--mode", choices=("local", "hub"), default=env_mode, help="Dashboard mode (local or hub).")
    parser.add_argument("--host", default=env_host, help="Bind address (defaults to 127.0.0.1 locally, 0.0.0.0 in hub mode).")
    parser.add_argument("--port", type=int, default=env_port, help="Listen port (default: 8420).")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument("--db", type=Path, default=None, help="Override SQLite DB path.")
    parser.add_argument("--ingest-token-env", default="LOCAL_AI_DASHBOARD_TOKEN", help="Env var holding hub ingest bearer token.")
    parser.add_argument("--ingest-token-file", type=Path, default=None, help="File holding hub ingest bearer token.")
    parser.add_argument("--ui-token-env", default="LOCAL_AI_DASHBOARD_UI_TOKEN", help="Optional env var holding UI bearer token.")
    parser.add_argument("--ui-token-file", type=Path, default=None, help="Optional file holding UI bearer token.")
    parser.add_argument(
        "--allow-unauthenticated-ingest",
        action="store_true",
        help="Allow unauthenticated /api/v1/ingest in hub mode (not recommended outside trusted LANs).",
    )
    parser.add_argument("--max-finished-rows", type=int, default=None, help="Maximum finished sessions retained in SQLite.")
    parser.add_argument("--stale-seconds", type=int, default=env_stale, help="Hub stale heartbeat timeout in seconds (default: 60).")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.host:
        bind_host = args.host
    elif args.mode == "hub":
        bind_host = "0.0.0.0"
    else:
        bind_host = cfg.dashboard.listen_host

    bind_port = args.port if args.port is not None else cfg.dashboard.listen_port

    ingest_token = resolve_dashboard_token(
        token=cfg.dashboard.token if args.mode == "hub" else None,
        token_env=args.ingest_token_env,
        token_file=args.ingest_token_file or cfg.dashboard.token_file,
    )
    ui_token = resolve_dashboard_token(
        token=None,
        token_env=args.ui_token_env,
        token_file=args.ui_token_file,
    )

    if args.mode == "hub" and not ingest_token and not args.allow_unauthenticated_ingest:
        print(
            "Error: hub mode requires an ingest token (set LOCAL_AI_DASHBOARD_TOKEN or --ingest-token-file, "
            "or pass --allow-unauthenticated-ingest explicitly).",
            file=sys.stderr,
        )
        return 2

    app = DashboardApp(
        mode=args.mode,
        config_path=args.config,
        db_path=args.db,
        max_finished_rows=args.max_finished_rows,
        stale_seconds=args.stale_seconds,
        ingest_token=ingest_token,
        ui_token=ui_token,
        allow_unauthenticated_ingest=args.allow_unauthenticated_ingest,
    )
    server = DashboardServer((bind_host, bind_port), app)

    def _request_shutdown(_signum: int, _frame: object) -> None:
        server.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    print(
        f"local-ai-dashboard ({args.mode}) listening on http://{bind_host}:{bind_port} "
        f"(db={app.store.db_path})",
        file=sys.stderr,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
