"""Tests for live event streaming, SessionStore hub push, and local-ai-dashboard."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import local_ai_config as cfg_mod  # noqa: E402
import local_ai_dashboard as dash_mod  # noqa: E402
import local_ai_mcp as mcp_mod  # noqa: E402
import local_ai_runner as runner_mod  # noqa: E402
import local_ai_sessions as sessions_mod  # noqa: E402
import local_ai_worker as worker_mod  # noqa: E402


class _DashboardFixture:
    def __init__(self, app: dash_mod.DashboardApp) -> None:
        self.app = app
        self.server = dash_mod.DashboardServer(("127.0.0.1", 0), app)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)

    def __enter__(self) -> _DashboardFixture:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self.app.close()


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class DashboardConfigAndMigrationTests(unittest.TestCase):
    def test_dashboard_config_parsing_and_token_file_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_token = Path(tmp) / "dash.env"
            env_token.write_text("LOCAL_AI_DASHBOARD_TOKEN=secret-from-envfile\n", encoding="utf-8")
            raw_token = Path(tmp) / "dash.raw"
            raw_token.write_text("raw-secret-token\n", encoding="utf-8")

            raw = {
                "dashboard": {
                    "host_id": "ws-alpha",
                    "push_url": "http://192.0.2.10:8420/",
                    "token_file": str(env_token),
                    "metadata_only": True,
                    "push_interval_ms": 120,
                    "heartbeat_seconds": 10,
                    "max_session_event_bytes": 131072,
                    "max_finished_rows": 250,
                    "listen_host": "127.0.0.1",
                    "listen_port": 9000,
                },
                "endpoints": {"primary": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                "roles": {"worker": {"endpoint": "primary", "model": "demo", "mode": "edit"}},
            }
            cfg = cfg_mod.parse_config_dict(raw, Path(tmp) / "config.json")
            self.assertEqual(cfg.dashboard.host_id, "ws-alpha")
            self.assertEqual(cfg.dashboard.push_url, "http://192.0.2.10:8420")
            self.assertTrue(cfg.dashboard.metadata_only)
            self.assertEqual(cfg.dashboard.push_interval_ms, 120)
            self.assertEqual(cfg.dashboard.heartbeat_seconds, 10)
            self.assertEqual(cfg.dashboard.max_session_event_bytes, 131072)
            self.assertEqual(cfg.dashboard.max_finished_rows, 250)
            self.assertEqual(cfg.dashboard.listen_port, 9000)

            old_env = os.environ.pop("LOCAL_AI_DASHBOARD_TOKEN", None)
            try:
                self.assertEqual(cfg.dashboard.resolved_token(), "secret-from-envfile")
                self.assertEqual(
                    cfg_mod.resolve_dashboard_token(token_env="LOCAL_AI_DASHBOARD_TOKEN", token_file=raw_token),
                    "raw-secret-token",
                )
                os.environ["LOCAL_AI_DASHBOARD_TOKEN"] = "override-from-env"
                self.assertEqual(cfg.dashboard.resolved_token(), "override-from-env")
            finally:
                if old_env is not None:
                    os.environ["LOCAL_AI_DASHBOARD_TOKEN"] = old_env
                else:
                    os.environ.pop("LOCAL_AI_DASHBOARD_TOKEN", None)

    def test_legacy_sqlite_schema_migrates_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE sessions (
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
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, server_pid, worker_pid, tool, task_id,
                    role, mode, endpoint, model, backend, effort, cwd,
                    prompt_preview, status, phase, started_at, finished_at,
                    duration_s, exit_code, output_text, output_preview
                ) VALUES (
                    'legacy-1', 12345, NULL, 'run_worker', NULL,
                    'worker', 'edit', 'primary', 'demo', 'opencode', 'medium', '/tmp',
                    'old prompt', 'completed', 'finished', '2026-01-01T00:00:00Z', '2026-01-01T00:00:05Z',
                    5.0, 0, 'legacy output', 'legacy output'
                );
                """
            )
            conn.commit()
            conn.close()

            store = sessions_mod.SessionStore(db_path, host_id="migrated-host")
            try:
                sess = store.get("legacy-1")
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertEqual(sess["output_text"], "legacy output")
                self.assertEqual(sess["host_id"], "migrated-host")
                self.assertIsNone(sess["wave_id"])
                self.assertEqual(store.list_events("legacy-1"), [])
            finally:
                store.close()


class StreamingAndRetentionTests(unittest.TestCase):
    def test_incremental_opencode_and_pi_stream_observers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Verify real-time incremental emission via _run_managed_subprocess
            script = Path(tmp) / "fake_opencode.py"
            script.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "print(json.dumps({'type': 'reasoning', 'part': {'text': 'thinking step'}}), flush=True)",
                        "time.sleep(0.05)",
                        "print(json.dumps({'type': 'tool_use', 'part': {'tool': 'read_file', 'callID': 'c1', 'state': {'status': 'completed', 'input': {'path': 'a.py'}, 'output': 'ok'}}}), flush=True)",
                        "print(json.dumps({'type': 'text', 'part': {'text': 'hello world'}}), flush=True)",
                        "print(json.dumps({'type': 'step_finish', 'part': {'tokens': {'input': 10, 'output': 5, 'total': 15}}}), flush=True)",
                        "print('minor stderr warning', file=sys.stderr, flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            seen: list[tuple[str, dict[str, object]]] = []
            observer = runner_mod._OpencodeStreamObserver(lambda et, pl: seen.append((et, pl)))
            res = runner_mod._run_managed_subprocess(
                runner_name="opencode",
                cmd=[sys.executable, str(script)],
                cwd=Path(tmp),
                env=runner_mod._clean_subprocess_env(),
                timeout_seconds=15,
                max_output_chars=8000,
                parser=runner_mod._parse_opencode_jsonl,
                role_name="worker",
                on_event=lambda et, pl: seen.append((et, pl)),
                line_observer=observer,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["output"], "hello world")
            self.assertEqual(res["metrics"]["total_tokens"], 15)
            types = [et for et, _ in seen]
            self.assertIn("thinking", types)
            self.assertIn("tool_call", types)
            self.assertIn("tool_result", types)
            self.assertIn("text", types)
            self.assertIn("metrics", types)
            self.assertIn("stderr", types)

            # Verify Pi stream observer handles deltas, tools, and metrics
            pi_events: list[tuple[str, dict[str, object]]] = []
            pi_obs = runner_mod._PiStreamObserver(lambda et, pl: pi_events.append((et, pl)))
            for line in (
                json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": "hmm"}}),
                json.dumps({"type": "tool_execution_start", "toolCallId": "t1", "toolName": "read", "args": {"path": "x"}}),
                json.dumps({"type": "tool_execution_end", "toolCallId": "t1", "toolName": "read", "result": "done", "isError": False}),
                json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "answer"}}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall"}, {"type": "text", "text": "answer"}],
                            "usage": {"input": 20, "output": 10, "totalTokens": 30},
                        },
                    }
                ),
            ):
                pi_obs(line)
            pi_types = [et for et, _ in pi_events]
            self.assertEqual(pi_types, ["thinking", "tool_call", "tool_result", "text", "metrics"])
            metrics_ev = pi_events[-1][1]
            self.assertEqual(metrics_ev["total_tokens"], 30)
            self.assertEqual(metrics_ev["tool_calls"], 1)

    def test_event_byte_cap_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cap.db"
            raw = {
                "endpoints": {"p": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                "roles": {"w": {"endpoint": "p", "model": "m", "mode": "edit"}},
            }
            cfg = cfg_mod.parse_config_dict(raw, Path(tmp) / "config.json")
            role, ep, _ = cfg.get_role("w")
            assert role is not None and ep is not None

            store = sessions_mod.SessionStore(db_path, max_finished_rows=10, max_event_bytes=4096)
            try:
                sid, _ = store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Big stream",
                    effort="medium",
                    phase="running",
                )
                for i in range(10):
                    store.append_event(sid, "text", {"text": f"{i}-" + ("x" * 700)})
                store.finish(sid, ok=True, exit_code=0, duration_s=1.0, output="done")

                sess = store.get(sid)
                assert sess is not None
                self.assertTrue(sess["events_truncated"])
                events = store.list_events(sid)
                ev_types = [e["event_type"] for e in events]
                self.assertIn("truncated", ev_types)
                self.assertEqual(ev_types[-1], "phase")

                # Add 12 more finished sessions so the first one is evicted and its events are pruned.
                for idx in range(12):
                    other_sid, _ = store.register(
                        tool="run_worker",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt=f"Task {idx}",
                        effort="medium",
                        phase="running",
                    )
                    store.append_event(other_sid, "text", {"text": "ok"})
                    store.finish(other_sid, ok=True, exit_code=0, duration_s=0.1, output="ok")

                self.assertIsNone(store.get(sid))
                self.assertEqual(store.list_events(sid), [])
            finally:
                store.close()

    def test_cross_process_live_session_not_orphaned_and_cancel_terminates_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "crossproc.db"
            raw = {
                "endpoints": {"p": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                "roles": {"w": {"endpoint": "p", "model": "m", "mode": "edit"}},
            }
            cfg = cfg_mod.parse_config_dict(raw, Path(tmp) / "config.json")
            role, ep, _ = cfg.get_role("w")
            assert role is not None and ep is not None

            owner_store = sessions_mod.SessionStore(db_path, server_pid=os.getpid())
            dashboard_store = sessions_mod.SessionStore(db_path, server_pid=os.getpid() + 50000)
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                sid, _ = owner_store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Long running worker",
                    effort="medium",
                    phase="running",
                )
                owner_store.attach_process(sid, proc.pid, proc.terminate)

                # Dashboard opening the DB from a different server_pid must still see status='running'.
                snap = dashboard_store.snapshot()
                self.assertEqual(snap["active_count"], 1)
                self.assertEqual(snap["active"][0]["session_id"], sid)
                self.assertEqual(snap["active"][0]["status"], "running")

                # Dashboard cancel terminates the worker process group and preserves status='cancelled' on finish.
                ok_cancel, msg, _ = dashboard_store.cancel(sid)
                self.assertTrue(ok_cancel, msg=msg)
                rc = proc.wait(timeout=5)
                self.assertNotEqual(rc, 0)

                owner_store.finish(sid, ok=False, exit_code=rc, duration_s=0.2, output="terminated")
                final_row = owner_store.get(sid)
                assert final_row is not None
                self.assertEqual(final_row["status"], "cancelled")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                dashboard_store.close()
                owner_store.close()


class LocalAndHubDashboardTests(unittest.TestCase):
    def test_local_dashboard_endpoints_sse_cancel_and_wake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wake_marker = Path(tmp) / "woken.txt"
            state = {"awake": False}

            class MockEndpoint(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_GET(self) -> None:  # noqa: N802
                    if not wake_marker.is_file():
                        self.send_response(503)
                        self.end_headers()
                        return
                    if self.path == "/v1/models":
                        body = {"data": [{"id": "demo-model", "status": {"value": "loaded"}}]}
                    elif self.path == "/running":
                        body = {"running": [{"model": "demo-model", "state": "ready"}]}
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    raw_b = json.dumps(body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_b)))
                    self.end_headers()
                    self.wfile.write(raw_b)

            ep_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockEndpoint)
            ep_port = ep_srv.server_address[1]
            ep_thread = threading.Thread(target=ep_srv.serve_forever, daemon=True)
            ep_thread.start()
            try:
                db_path = Path(tmp) / "local.db"
                cfg_path = Path(tmp) / "config.json"
                wake_script = Path(tmp) / "wake.py"
                wake_script.write_text(
                    f"from pathlib import Path\nPath({str(wake_marker)!r}).write_text('awake', encoding='utf-8')\n",
                    encoding="utf-8",
                )
                cfg_data = {
                    "state_db": str(db_path),
                    "dashboard": {"host_id": "local-ws"},
                    "endpoints": {
                        "gpu": {
                            "url": f"http://127.0.0.1:{ep_port}",
                            "api": "llama-swap",
                            "mutually_exclusive_models": True,
                            "wake": {
                                "type": "command",
                                "command": [sys.executable, str(wake_script)],
                                "timeout_seconds": 10,
                                "poll_interval_seconds": 1,
                            },
                        }
                    },
                    "roles": {"worker": {"endpoint": "gpu", "model": "demo-model", "mode": "edit"}},
                }
                cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
                cfg = cfg_mod.load_config(cfg_path)
                role, ep, _ = cfg.get_role("worker")
                assert role is not None and ep is not None

                app = dash_mod.DashboardApp(mode="local", config_path=cfg_path, db_path=db_path)
                with _DashboardFixture(app) as fix:
                    # /healthz & /
                    st_h, body_h = _http_call(f"{fix.url}/healthz")
                    self.assertEqual(st_h, 200)
                    self.assertEqual(json.loads(body_h)["mode"], "local")

                    st_ui, body_ui = _http_call(f"{fix.url}/")
                    self.assertEqual(st_ui, 200)
                    self.assertIn(b"Local AI Orchestrator", body_ui)

                    # Register a wave + live session and verify /api/v1/overview and SSE stream
                    sid, handle = app.store.register(
                        tool="run_parallel_workers",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Stream test",
                        effort="medium",
                        task_id="t-1",
                        phase="running",
                        wave_id="wave-local-1",
                    )
                    app.store.append_event(sid, "text", {"text": "chunk-1"})

                    st_ov, body_ov = _http_call(f"{fix.url}/api/v1/overview")
                    self.assertEqual(st_ov, 200)
                    ov = json.loads(body_ov)
                    self.assertTrue(ov["capabilities"]["can_cancel"])
                    self.assertTrue(ov["capabilities"]["can_wake"])
                    self.assertEqual(ov["sessions"]["active_count"], 1)
                    self.assertEqual(ov["sessions"]["active"][0]["wave_id"], "wave-local-1")

                    # Read SSE stream until done after finishing session in background
                    def _complete() -> None:
                        time.sleep(0.15)
                        app.store.append_event(sid, "text", {"text": "chunk-2"})
                        app.store.finish(sid, ok=True, exit_code=0, duration_s=0.5, output="chunk-1chunk-2")

                    fin_thread = threading.Thread(target=_complete, daemon=True)
                    fin_thread.start()
                    sse_req = urllib.request.Request(f"{fix.url}/api/v1/events/stream?session_id={sid}&after_seq=0")
                    with urllib.request.urlopen(sse_req, timeout=5.0) as resp:
                        sse_bytes = resp.read().decode("utf-8")
                    fin_thread.join(timeout=2)
                    self.assertIn("event: session", sse_bytes)
                    self.assertIn("event: transcript", sse_bytes)
                    self.assertIn("chunk-2", sse_bytes)
                    self.assertIn("event: done", sse_bytes)

                    # Local cancel endpoint
                    sid2, handle2 = app.store.register(
                        tool="run_worker",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Cancel me",
                        effort="medium",
                        phase="running",
                    )
                    cancelled_flag = threading.Event()
                    app.store.attach_process(sid2, None, cancelled_flag.set)
                    st_can, body_can = _http_call(f"{fix.url}/api/v1/sessions/{sid2}/cancel", method="POST")
                    self.assertEqual(st_can, 200)
                    self.assertTrue(json.loads(body_can)["ok"])
                    self.assertTrue(cancelled_flag.is_set())
                    self.assertTrue(handle2.cancel_event.is_set())
                    app.store.finish(sid2, ok=False, exit_code=130, duration_s=0.1, output="cancelled", cancelled=True)

                    # Local wake endpoint
                    st_wake, body_wake = _http_call(f"{fix.url}/api/v1/endpoints/gpu/wake", method="POST")
                    self.assertEqual(st_wake, 200)
                    self.assertTrue(json.loads(body_wake)["ok"])
                    self.assertTrue(wake_marker.is_file())
            finally:
                ep_srv.shutdown()
                ep_srv.server_close()
                ep_thread.join(timeout=5)

    def test_hub_mode_push_auth_readonly_metadata_only_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_db = Path(tmp) / "hub.db"
            hub_cfg_path = Path(tmp) / "hub-config.json"
            hub_cfg_path.write_text(
                json.dumps(
                    {
                        "endpoints": {"shared-gpu": {"url": "http://127.0.0.1:9", "api": "llama-swap"}},
                        "roles": {"scout": {"endpoint": "shared-gpu", "model": "qwen", "mode": "read-only"}},
                    }
                ),
                encoding="utf-8",
            )
            hub_app = dash_mod.DashboardApp(
                mode="hub",
                config_path=hub_cfg_path,
                db_path=hub_db,
                ingest_token="hub-secret-123",
                stale_seconds=15,
            )
            with _DashboardFixture(hub_app) as hub:
                # Unauthorized ingest fails with 401
                st_noauth, _ = _http_call(f"{hub.url}/api/v1/ingest", method="POST", body={"host_id": "x"})
                self.assertEqual(st_noauth, 401)
                st_badauth, _ = _http_call(
                    f"{hub.url}/api/v1/ingest",
                    method="POST",
                    headers={"Authorization": "Bearer wrong"},
                    body={"host_id": "x"},
                )
                self.assertEqual(st_badauth, 401)

                # Read-only enforcement on cancel and wake
                st_cancel, _ = _http_call(f"{hub.url}/api/v1/sessions/any/cancel", method="POST")
                self.assertEqual(st_cancel, 403)
                st_wake, _ = _http_call(f"{hub.url}/api/v1/endpoints/shared-gpu/wake", method="POST")
                self.assertEqual(st_wake, 403)

                # Workstation 1 pushes full transcript + endpoints
                ws1_db = Path(tmp) / "ws1.db"
                ws1_cfg = cfg_mod.parse_config_dict(
                    {
                        "state_db": str(ws1_db),
                        "dashboard": {
                            "host_id": "ws-full",
                            "push_url": hub.url,
                            "token": "hub-secret-123",
                            "push_interval_ms": 50,
                        },
                        "endpoints": {"shared-gpu": {"url": "http://127.0.0.1:9", "api": "llama-swap"}},
                        "roles": {"scout": {"endpoint": "shared-gpu", "model": "qwen", "mode": "read-only"}},
                    },
                    Path(tmp) / "ws1.json",
                )
                role1, ep1, _ = ws1_cfg.get_role("scout")
                assert role1 is not None and ep1 is not None

                ws1_store = sessions_mod.SessionStore(
                    ws1_db,
                    host_id="ws-full",
                    dashboard=ws1_cfg.dashboard,
                )
                sid1, _ = ws1_store.register(
                    tool="run_worker",
                    role=role1,
                    endpoint=ep1,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Sensitive full prompt",
                    effort="low",
                    phase="running",
                )
                ws1_store.append_event(sid1, "text", {"text": "full stream content"})
                ws1_store.report_endpoints(
                    {
                        "shared-gpu": {
                            "url": "http://127.0.0.1:9",
                            "api": "llama-swap",
                            "reachable": True,
                            "running": [{"model": "qwen", "state": "ready"}],
                        }
                    }
                )
                ws1_store.finish(sid1, ok=True, exit_code=0, duration_s=1.2, output="full final output")
                ws1_store.close()

                # Workstation 2 pushes with metadata_only=True
                ws2_db = Path(tmp) / "ws2.db"
                ws2_cfg = cfg_mod.parse_config_dict(
                    {
                        "state_db": str(ws2_db),
                        "dashboard": {
                            "host_id": "ws-meta",
                            "push_url": hub.url,
                            "token": "hub-secret-123",
                            "metadata_only": True,
                            "push_interval_ms": 50,
                        },
                        "endpoints": {"local-ep": {"url": "http://127.0.0.1:11434", "api": "openai"}},
                        "roles": {"worker": {"endpoint": "local-ep", "model": "coder", "mode": "edit"}},
                    },
                    Path(tmp) / "ws2.json",
                )
                role2, ep2, _ = ws2_cfg.get_role("worker")
                assert role2 is not None and ep2 is not None

                ws2_store = sessions_mod.SessionStore(
                    ws2_db,
                    host_id="ws-meta",
                    dashboard=ws2_cfg.dashboard,
                )
                sid2, _ = ws2_store.register(
                    tool="cli",
                    role=role2,
                    endpoint=ep2,
                    backend="pi",
                    cwd=tmp,
                    prompt="TOP SECRET PROMPT",
                    effort="medium",
                    phase="running",
                )
                ws2_store.append_event(sid2, "text", {"text": "TOP SECRET STREAM"})
                ws2_store.finish(sid2, ok=True, exit_code=0, duration_s=0.8, output="TOP SECRET OUTPUT")
                ws2_store.close()

                # Verify hub overview merges endpoints & redacts ws2 while keeping ws1 full
                st_ov, body_ov = _http_call(f"{hub.url}/api/v1/overview")
                self.assertEqual(st_ov, 200)
                ov = json.loads(body_ov)
                self.assertEqual(ov["mode"], "hub")
                self.assertFalse(ov["capabilities"]["can_cancel"])
                self.assertIn("ws-full", ov["hosts"])
                self.assertIn("ws-meta", ov["hosts"])
                self.assertIn("ws-full", ov["endpoints"]["shared-gpu"]["sources"])
                self.assertTrue(ov["endpoints"]["shared-gpu"]["host_reachable"])

                _, det1_raw = _http_call(f"{hub.url}/api/v1/sessions/{sid1}")
                det1 = json.loads(det1_raw)
                self.assertEqual(det1["session"]["output_text"], "full final output")
                self.assertTrue(any(e["event_type"] == "text" for e in det1["events"]))

                _, det2_raw = _http_call(f"{hub.url}/api/v1/sessions/{sid2}")
                det2 = json.loads(det2_raw)
                self.assertEqual(det2["session"]["prompt_preview"], sessions_mod._REDACTED_TEXT)
                self.assertEqual(det2["session"]["output_text"], sessions_mod._REDACTED_TEXT)
                self.assertFalse(any(e["event_type"] == "text" for e in det2["events"]))

                # Verify stale detection on hub when a remote session stops heartbeating
                hub_app.store.upsert_remote_batch(
                    {
                        "host_id": "ws-stale",
                        "sessions": [
                            {
                                "session_id": "stale-run-1",
                                "host_id": "ws-stale",
                                "role": "scout",
                                "mode": "read-only",
                                "endpoint": "shared-gpu",
                                "model": "qwen",
                                "backend": "opencode",
                                "effort": "low",
                                "cwd": "/tmp",
                                "prompt_preview": "hanging",
                                "status": "running",
                                "phase": "running",
                                "started_at": "2020-01-01T00:00:00Z",
                                "last_heartbeat_at": "2020-01-01T00:00:00Z",
                            }
                        ],
                    }
                )
                _, ov_stale_raw = _http_call(f"{hub.url}/api/v1/overview")
                ov_stale = json.loads(ov_stale_raw)
                stale_sess = next(s for s in ov_stale["sessions"]["active"] if s["session_id"] == "stale-run-1")
                self.assertEqual(stale_sess["status"], "stale")

    def test_hub_push_fails_open_when_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "failopen.db"
            cfg = cfg_mod.parse_config_dict(
                {
                    "state_db": str(db_path),
                    "dashboard": {
                        "host_id": "offline-ws",
                        "push_url": "http://127.0.0.1:1",
                        "push_interval_ms": 50,
                    },
                    "endpoints": {"ep": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                    "roles": {"w": {"endpoint": "ep", "model": "m", "mode": "edit"}},
                },
                Path(tmp) / "cfg.json",
            )
            role, ep, _ = cfg.get_role("w")
            assert role is not None and ep is not None
            store = sessions_mod.SessionStore(db_path, host_id="offline-ws", dashboard=cfg.dashboard)
            sid, _ = store.register(
                tool="cli",
                role=role,
                endpoint=ep,
                backend="opencode",
                cwd=tmp,
                prompt="Should not fail",
                effort="low",
                phase="running",
            )
            store.finish(sid, ok=True, exit_code=0, duration_s=0.1, output="ok locally")
            store.close()

            verify_store = sessions_mod.SessionStore(db_path)
            try:
                row = verify_store.get(sid)
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row["status"], "completed")
            finally:
                verify_store.close()


class CliAndWrapperTests(unittest.TestCase):
    def test_cli_worker_records_session_in_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "state_db": str(db_path),
                        "endpoints": {"ep": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                        "roles": {"worker": {"endpoint": "ep", "model": "demo", "mode": "edit"}},
                    }
                ),
                encoding="utf-8",
            )
            orig_run = worker_mod.run_worker_backend

            def _fake_run(**kwargs: object) -> dict[str, object]:
                on_event = kwargs.get("on_event")
                if callable(on_event):
                    on_event("text", {"text": "cli streamed output"})
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.25,
                    "metrics": {"turns": 1, "tool_calls": 0, "total_tokens": 42},
                    "output": "cli streamed output",
                }

            worker_mod.run_worker_backend = _fake_run  # type: ignore[assignment]
            try:
                rc = worker_mod.main(
                    ["--config", str(cfg_path), "--dir", tmp, "--no-wake", "worker", "Hello CLI"]
                )
            finally:
                worker_mod.run_worker_backend = orig_run
            self.assertEqual(rc, 0)

            store = sessions_mod.SessionStore(db_path)
            try:
                snap = store.snapshot()
                self.assertEqual(len(snap["recent"]), 1)
                row = snap["recent"][0]
                self.assertEqual(row["tool"], "cli")
                self.assertEqual(row["status"], "completed")
                self.assertEqual(row["metrics"]["total_tokens"], 42)
                events = store.list_events(row["session_id"])
                self.assertTrue(any(e["event_type"] == "text" for e in events))
            finally:
                store.close()

    def test_dashboard_cli_version_flag(self) -> None:
        script = REPO_ROOT / "bin" / "local-ai-dashboard"
        self.assertTrue(script.is_file())
        proc = subprocess.run(
            ["sh", str(script), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn(cfg_mod.__version__, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
