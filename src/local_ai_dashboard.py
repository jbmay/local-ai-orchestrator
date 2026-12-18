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

from local_ai_config import (
    OrchestratorConfig,
    __version__,
    default_hub_db_path,
    load_config,
    resolve_dashboard_token,
)
from local_ai_dashboard_ui import DASHBOARD_HTML
from local_ai_runner import probe_endpoint
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake

MAX_INGEST_BYTES = 10 * 1024 * 1024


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

    def close(self) -> None:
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

    def build_overview(
        self,
        *,
        force_probe: bool = False,
        host_id: str | None = None,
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
            role=role or None,
            status=status or None,
            backend=backend or None,
            stale_after_seconds=self.stale_seconds if self.mode == "hub" else None,
        )

        all_roles = set(cfg.roles.keys())
        for item in sessions["active"] + sessions["recent"]:
            if item.get("role"):
                all_roles.add(str(item["role"]))

        return {
            "mode": self.mode,
            "version": __version__,
            "host_id": cfg.dashboard.host_id,
            "capabilities": {
                "can_cancel": self.mode == "local",
                "can_wake": self.mode == "local",
            },
            "endpoints": merged_endpoints,
            "sessions": sessions,
            "hosts": self.store.list_hosts(),
            "roles": sorted(all_roles),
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
            }
            digest = hashlib.sha256(
                json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

            if digest != last_digest or (ov["sessions"]["active_count"] > 0 and now_mono - last_push_mono >= 5.0):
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
