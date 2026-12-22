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
                    store.append_event(sid, "metrics", {"turns": i + 1, "total_tokens": (i + 1) * 100})
                    store.append_event(sid, "text", {"text": f"{i}-" + ("x" * 700)})
                store.finish(sid, ok=True, exit_code=0, duration_s=1.0, output="done")

                sess = store.get(sid)
                assert sess is not None
                self.assertTrue(sess["events_truncated"])
                self.assertEqual(sess["metrics"]["turns"], 10)
                self.assertEqual(sess["metrics"]["total_tokens"], 1000)
                events = store.list_events(sid)
                ev_types = [e["event_type"] for e in events]
                self.assertNotIn("metrics", ev_types)
                self.assertIn("truncated", ev_types)
                self.assertEqual(ev_types[-1], "phase")
                # Rolling ring-buffer trims oldest chunks while keeping latest live chunks.
                text_vals = [e["payload"]["text"] for e in events if e["event_type"] == "text"]
                self.assertTrue(any(t.startswith("9-") for t in text_vals))
                self.assertFalse(any(t.startswith("0-") for t in text_vals))

                # after_seq=0 returns latest events in ascending seq order.
                tail_events = store.list_events(sid, after_seq=0, limit=3)
                self.assertEqual(len(tail_events), 3)
                self.assertEqual(tail_events, events[-3:])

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
                    elif self.path == "/v1/chat/completions":
                        raw_len = int(self.headers.get("Content-Length") or "0")
                        if raw_len:
                            self.rfile.read(raw_len)
                        time.sleep(0.05)
                        body = {
                            "id": "cmpl-dash",
                            "object": "chat.completion",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 50, "total_tokens": 60},
                        }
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

                def do_POST(self) -> None:  # noqa: N802
                    self.do_GET()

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
                    self.assertIn(b"worker-roles-wrap", body_ui)
                    self.assertIn(b"work-queues-list", body_ui)
                    self.assertIn(b"f-project", body_ui)
                    self.assertIn(b"f-parent", body_ui)
                    self.assertIn(b"benchmark-btn", body_ui)
                    self.assertIn(b"agent-box", body_ui)
                    self.assertIn(b"Agy / Caller Session", body_ui)

                    # Seed completed runs so worker_roles includes EWMA metadata & projected D(k)
                    s_perf, _ = app.store.register(
                        tool="run_worker",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Perf sample",
                        effort="medium",
                        active_slots=1,
                    )
                    app.store.finish(
                        s_perf,
                        ok=True,
                        exit_code=0,
                        duration_s=10.0,
                        output="perf ok",
                        metrics={"output_tokens": 1200, "total_tokens": 1500},
                    )
                    app.store.upsert_wave_queue(
                        "wave-local-1",
                        status="running",
                        payload={
                            "backend": "opencode",
                            "total_slots": 2,
                            "counts": {"total": 3, "in_flight": 1, "ready": 1, "waiting_deps": 1, "completed": 0, "failed": 0, "skipped": 0},
                            "roles": [],
                            "in_flight": [{"id": "t-1", "session_id": "pending", "role": "worker", "endpoint": "gpu", "weight": "normal", "active_slots": 1, "est_dur_s": 10.0, "started_at": "2026-01-01T00:00:00Z", "prompt_preview": "Stream test"}],
                            "ready": [{"id": "t-2", "weight": "light", "depends_on": [], "prompt_preview": "Queued ready"}],
                            "waiting_deps": [{"id": "t-3", "weight": "heavy", "depends_on": ["t-1"], "unmet_deps": ["t-1"], "prompt_preview": "Blocked task"}],
                            "eft_decisions": [{"role": "worker", "candidate_k": 2, "next_task_id": "t-2", "next_task_weight": "light", "ready_count": 1, "admitted": False, "reason": "backed_off_eft", "t_take_s": 14.5, "t_leave_s": 10.0, "faster_roles": ["fast-role"]}],
                        },
                    )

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
                    self.assertIn("worker", ov["roles"])
                    self.assertTrue(len(ov["worker_roles"]) >= 1)
                    w_role = next(r for r in ov["worker_roles"] if r["role"] == "worker")
                    self.assertEqual(w_role["speed_rank"], 1)
                    self.assertEqual(w_role["samples"], 1)
                    self.assertAlmostEqual(w_role["ewma_duration_s"], 10.0, places=1)
                    self.assertAlmostEqual(w_role["ewma_tok_s"], 120.0, places=1)
                    self.assertTrue(len(w_role["projected_slot_durations"]) >= 1)
                    self.assertEqual(len(ov["work_queues"]), 1)
                    self.assertEqual(ov["work_queues"][0]["wave_id"], "wave-local-1")
                    self.assertEqual(ov["work_queues"][0]["eft_decisions"][0]["reason"], "backed_off_eft")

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

                    # Project and parent session scoping
                    proj_alpha = Path(tmp) / "alpha-app"
                    proj_alpha.mkdir()
                    (proj_alpha / ".git").mkdir()
                    proj_beta = Path(tmp) / "beta-api"
                    proj_beta.mkdir()
                    s_a, _ = app.store.register(
                        tool="run_worker",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_alpha,
                        prompt="Alpha task",
                        effort="medium",
                        parent_session_id="conv-alpha-1",
                        phase="running",
                    )
                    app.store.finish(s_a, ok=True, exit_code=0, duration_s=1.0, output="ok")
                    app.store.upsert_wave_queue(
                        "wave-alpha-1",
                        status="finished",
                        project="alpha-app",
                        parent_session_id="conv-alpha-1",
                        payload={"counts": {"total": 1, "completed": 1, "in_flight": 0, "ready": 0, "waiting_deps": 0}},
                    )
                    s_b, _ = app.store.register(
                        tool="run_worker",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_beta,
                        prompt="Beta task",
                        effort="medium",
                        parent_session_id="conv-beta-1",
                        phase="running",
                    )
                    app.store.finish(s_b, ok=True, exit_code=0, duration_s=1.0, output="ok")

                    st_proj, body_proj = _http_call(f"{fix.url}/api/v1/overview?project=alpha-app")
                    self.assertEqual(st_proj, 200)
                    ov_proj = json.loads(body_proj)
                    self.assertIn("alpha-app", ov_proj["projects"])
                    self.assertIn("beta-api", ov_proj["projects"])
                    self.assertTrue(all(s["project"] == "alpha-app" for s in ov_proj["sessions"]["recent"]))
                    self.assertEqual([w["wave_id"] for w in ov_proj["work_queues"]], ["wave-alpha-1"])

                    st_par, body_par = _http_call(f"{fix.url}/api/v1/overview?parent_session_id=conv-alpha-1")
                    self.assertEqual(st_par, 200)
                    ov_par = json.loads(body_par)
                    self.assertEqual([s["session_id"] for s in ov_par["sessions"]["recent"]], [s_a])
                    self.assertEqual([w["wave_id"] for w in ov_par["work_queues"]], ["wave-alpha-1"])

                    # Local benchmark trigger endpoint
                    st_bench, body_bench = _http_call(
                        f"{fix.url}/api/v1/benchmark",
                        method="POST",
                        body={"mode": "api", "wake": False},
                    )
                    self.assertEqual(st_bench, 202)
                    self.assertTrue(json.loads(body_bench)["started"])
                    deadline = time.monotonic() + 5.0
                    bench_done = False
                    while time.monotonic() < deadline:
                        _, ov_b_raw = _http_call(f"{fix.url}/api/v1/overview")
                        ov_b = json.loads(ov_b_raw)
                        if not ov_b["benchmark_running"] and ov_b.get("last_benchmark") is not None:
                            bench_done = True
                            self.assertTrue(ov_b["last_benchmark"]["ok"])
                            w_after = next(r for r in ov_b["worker_roles"] if r["role"] == "worker")
                            self.assertIn("1", w_after["by_slots"])
                            self.assertTrue(w_after["projected_slot_durations"][0]["measured"])
                            self.assertIsNotNone(w_after["projected_slot_durations"][0]["aggregate_tok_s"])
                            break
                        time.sleep(0.05)
                    self.assertTrue(bench_done, "Expected dashboard background benchmark to complete")

                    st_bc_idle, body_bc_idle = _http_call(f"{fix.url}/api/v1/benchmark/cancel", method="POST")
                    self.assertEqual(st_bc_idle, 409)
                    self.assertFalse(json.loads(body_bc_idle)["ok"])

                    # 3-level lineage: agy caller -> 2 orchestrators -> leaf workers & waves
                    orch1_sid, _ = app.store.register(
                        tool="orchestrate",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_alpha,
                        prompt="Orchestrator 1",
                        effort="medium",
                        parent_session_id="agy-conv-42",
                        project="alpha-app",
                        phase="running",
                    )
                    leaf1_sid, _ = app.store.register(
                        tool="run_parallel_workers",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_alpha,
                        prompt="Leaf 1",
                        effort="medium",
                        task_id="t1",
                        wave_id="wave-orch-1",
                        parent_session_id=orch1_sid,
                        project="alpha-app",
                        phase="running",
                    )
                    app.store.upsert_wave_queue(
                        "wave-orch-1",
                        status="running",
                        project="alpha-app",
                        parent_session_id=orch1_sid,
                        payload={"counts": {"total": 1, "completed": 0, "in_flight": 1, "ready": 0, "waiting_deps": 0}},
                    )
                    app.store.finish(leaf1_sid, ok=True, exit_code=0, duration_s=1.0, output="ok")
                    app.store.finish(orch1_sid, ok=True, exit_code=0, duration_s=2.0, output="done 1")

                    orch2_sid, _ = app.store.register(
                        tool="orchestrate",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_alpha,
                        prompt="Orchestrator 2",
                        effort="medium",
                        parent_session_id="agy-conv-42",
                        project="alpha-app",
                        phase="running",
                    )
                    leaf2_sid, _ = app.store.register(
                        tool="run_parallel_workers",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_alpha,
                        prompt="Leaf 2",
                        effort="medium",
                        task_id="t2",
                        wave_id="wave-orch-2",
                        parent_session_id=orch2_sid,
                        project="alpha-app",
                        phase="running",
                    )
                    app.store.upsert_wave_queue(
                        "wave-orch-2",
                        status="running",
                        project="alpha-app",
                        parent_session_id=orch2_sid,
                        payload={"counts": {"total": 1, "completed": 0, "in_flight": 1, "ready": 0, "waiting_deps": 0}},
                    )
                    app.store.finish(leaf2_sid, ok=True, exit_code=0, duration_s=1.0, output="ok")
                    app.store.finish(orch2_sid, ok=True, exit_code=0, duration_s=2.0, output="done 2")

                    unrelated_sid, _ = app.store.register(
                        tool="orchestrate",
                        role=role,
                        endpoint=ep,
                        backend="opencode",
                        cwd=proj_beta,
                        prompt="Unrelated",
                        effort="medium",
                        parent_session_id="agy-conv-99",
                        project="beta-api",
                        phase="running",
                    )
                    app.store.finish(unrelated_sid, ok=True, exit_code=0, duration_s=1.0, output="done 99")

                    # Scoping by agy-conv-42 returns BOTH orchestrators, BOTH leaves, and BOTH waves
                    _, body_root = _http_call(f"{fix.url}/api/v1/overview?parent_session_id=agy-conv-42")
                    ov_root = json.loads(body_root)
                    root_sids = {s["session_id"] for s in ov_root["sessions"]["recent"]}
                    self.assertEqual(root_sids, {orch1_sid, leaf1_sid, orch2_sid, leaf2_sid})
                    self.assertEqual({w["wave_id"] for w in ov_root["work_queues"]}, {"wave-orch-1", "wave-orch-2"})

                    # Scoping by orch1_sid returns ONLY orch1, leaf1, and wave-orch-1
                    _, body_o1 = _http_call(f"{fix.url}/api/v1/overview?parent_session_id={orch1_sid}")
                    ov_o1 = json.loads(body_o1)
                    self.assertEqual({s["session_id"] for s in ov_o1["sessions"]["recent"]}, {orch1_sid, leaf1_sid})
                    self.assertEqual([w["wave_id"] for w in ov_o1["work_queues"]], ["wave-orch-1"])

                    # parent_sessions includes agy-conv-42 (with orchestrator_count=2) and both orchestrators
                    ps_map = {p["id"]: p for p in ov_root["parent_sessions"]}
                    self.assertEqual(ps_map["agy-conv-42"]["tool"], "agy")
                    self.assertEqual(ps_map["agy-conv-42"]["orchestrator_count"], 2)
                    self.assertEqual(ps_map["agy-conv-42"]["child_count"], 2)
                    self.assertEqual(ps_map[orch1_sid]["root_session_id"], "agy-conv-42")
                    self.assertEqual(ps_map[orch2_sid]["root_session_id"], "agy-conv-42")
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

                # Read-only enforcement on cancel, wake, and benchmark
                st_cancel, _ = _http_call(f"{hub.url}/api/v1/sessions/any/cancel", method="POST")
                self.assertEqual(st_cancel, 403)
                st_wake, _ = _http_call(f"{hub.url}/api/v1/endpoints/shared-gpu/wake", method="POST")
                self.assertEqual(st_wake, 403)
                st_hub_bench, _ = _http_call(f"{hub.url}/api/v1/benchmark", method="POST", body={})
                self.assertEqual(st_hub_bench, 403)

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
                    parent_session_id="agy-hub-root",
                    phase="running",
                )
                ws2_store.append_event(sid2, "text", {"text": "TOP SECRET STREAM"})
                ws2_store.upsert_wave_queue(
                    "wave-meta-1",
                    status="running",
                    parent_session_id="agy-hub-root",
                    payload={
                        "backend": "pi",
                        "total_slots": 2,
                        "counts": {"total": 2, "in_flight": 1, "ready": 1, "waiting_deps": 0, "completed": 0, "failed": 0, "skipped": 0},
                        "roles": [{"role": "worker", "endpoint": "local-ep", "model": "coder", "mode": "edit", "max_concurrency": 2, "contention_factor": 0.45}],
                        "in_flight": [{"id": "s1", "session_id": sid2, "role": "worker", "endpoint": "local-ep", "weight": "normal", "active_slots": 1, "est_dur_s": 5.0, "started_at": "2026-01-01T00:00:00Z", "prompt_preview": "TOP SECRET ACTIVE PROMPT"}],
                        "ready": [{"id": "s2", "weight": "light", "depends_on": [], "prompt_preview": "TOP SECRET QUEUED PROMPT"}],
                        "waiting_deps": [],
                        "eft_decisions": [],
                    },
                )
                ws2_store.finish(sid2, ok=True, exit_code=0, duration_s=0.8, output="TOP SECRET OUTPUT")
                ws2_store.close()

                # Verify hub overview merges endpoints & redacts ws2 while keeping ws1 full
                st_ov, body_ov = _http_call(f"{hub.url}/api/v1/overview")
                self.assertEqual(st_ov, 200)
                ov = json.loads(body_ov)
                self.assertEqual(ov["mode"], "hub")
                self.assertFalse(ov["capabilities"]["can_cancel"])
                st_bc_hub, _ = _http_call(f"{hub.url}/api/v1/benchmark/cancel", method="POST")
                self.assertEqual(st_bc_hub, 403)
                self.assertIn("ws-full", ov["hosts"])
                self.assertIn("ws-meta", ov["hosts"])
                self.assertIn("ws-full", ov["endpoints"]["shared-gpu"]["sources"])
                self.assertTrue(ov["endpoints"]["shared-gpu"]["host_reachable"])
                self.assertTrue(any(r["role"] == "worker" and not r["configured"] for r in ov["worker_roles"]))
                hub_wq = next(q for q in ov["work_queues"] if q["wave_id"] == "wave-meta-1")
                self.assertEqual(hub_wq["in_flight"][0]["prompt_preview"], sessions_mod._REDACTED_TEXT)
                self.assertEqual(hub_wq["ready"][0]["prompt_preview"], sessions_mod._REDACTED_TEXT)
                self.assertEqual(hub_wq["root_session_id"], "agy-hub-root")

                _, det1_raw = _http_call(f"{hub.url}/api/v1/sessions/{sid1}")
                det1 = json.loads(det1_raw)
                self.assertEqual(det1["session"]["output_text"], "full final output")
                self.assertTrue(any(e["event_type"] == "text" for e in det1["events"]))

                _, det2_raw = _http_call(f"{hub.url}/api/v1/sessions/{sid2}")
                det2 = json.loads(det2_raw)
                self.assertEqual(det2["session"]["prompt_preview"], sessions_mod._REDACTED_TEXT)
                self.assertEqual(det2["session"]["output_text"], sessions_mod._REDACTED_TEXT)
                self.assertFalse(any(e["event_type"] == "text" for e in det2["events"]))

                # Verify stale detection on hub when a remote session or wave stops heartbeating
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
                        "wave_queues": [
                            {
                                "wave_id": "wave-stale-1",
                                "host_id": "ws-stale",
                                "status": "running",
                                "started_at": "2020-01-01T00:00:00Z",
                                "updated_at": "2020-01-01T00:00:00Z",
                                "payload": {"counts": {"total": 1, "in_flight": 1, "ready": 0, "waiting_deps": 0, "completed": 0, "failed": 0, "skipped": 0}},
                            }
                        ],
                    }
                )
                _, ov_stale_raw = _http_call(f"{hub.url}/api/v1/overview")
                ov_stale = json.loads(ov_stale_raw)
                stale_sess = next(s for s in ov_stale["sessions"]["active"] if s["session_id"] == "stale-run-1")
                self.assertEqual(stale_sess["status"], "stale")
                stale_wq = next(q for q in ov_stale["work_queues"] if q["wave_id"] == "wave-stale-1")
                self.assertEqual(stale_wq["status"], "stale")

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


class TelemetryAndInspectorTests(unittest.TestCase):
    def test_classify_tool_outcome_distinguishes_denied_error_and_benign_text(self) -> None:
        self.assertEqual(runner_mod._classify_tool_outcome(False, "denied", ""), (True, True))
        self.assertEqual(
            runner_mod._classify_tool_outcome(False, "completed", "Denied: command not in the read-only scout allowlist."),
            (True, True),
        )
        self.assertEqual(
            runner_mod._classify_tool_outcome(True, "error", "bash: /etc/shadow: Permission denied"),
            (True, True),
        )
        self.assertEqual(
            runner_mod._classify_tool_outcome(False, "completed", "exit_code=1\nrm: cannot remove '/x': EACCES"),
            (True, True),
        )
        self.assertEqual(
            runner_mod._classify_tool_outcome(True, "error", "Error: file not found: missing.py"),
            (True, False),
        )
        # Reading file contents that mention "permission denied" must not false-positive when status is ok.
        self.assertEqual(
            runner_mod._classify_tool_outcome(False, "completed", "File: app.py (showing lines 1-5 of 5)\n1: raise PermissionError('permission denied')"),
            (False, False),
        )

    def test_opencode_and_pi_context_compaction_and_tool_error_metrics(self) -> None:
        # OpenCode: turn 1 (15k ctx, denied tool), turn 2 (22k ctx, normal error tool),
        # turn 3 drops sharply to 6k ctx -> heuristic compaction, turn 4 explicit compaction then 8k ctx.
        oc_lines = [
            json.dumps({
                "type": "tool_use",
                "part": {
                    "tool": "bash",
                    "callID": "c1",
                    "state": {"status": "denied", "input": {"command": "sudo reboot"}, "error": "Denied: permission denied"},
                },
            }),
            json.dumps({
                "type": "step_finish",
                "part": {"tokens": {"input": 5000, "output": 1000, "cache": {"read": 9000}, "total": 15000}},
            }),
            json.dumps({
                "type": "tool_use",
                "part": {
                    "tool": "read",
                    "callID": "c2",
                    "state": {"status": "error", "input": {"filePath": "nope.py"}, "error": "Error: file not found"},
                },
            }),
            json.dumps({
                "type": "step_finish",
                "part": {"tokens": {"input": 6000, "output": 1000, "cache": {"read": 15000}, "total": 22000}},
            }),
            json.dumps({
                "type": "step_finish",
                "part": {"tokens": {"input": 2000, "output": 500, "cache": {"read": 3500}, "total": 6000}},
            }),
            json.dumps({"type": "session.compacted", "reason": "auto"}),
            json.dumps({
                "type": "step_finish",
                "part": {"tokens": {"input": 3000, "output": 500, "cache": {"read": 1000}, "total": 4500}},
            }),
        ]
        oc_events: list[tuple[str, dict[str, object]]] = []
        oc_obs = runner_mod._OpencodeStreamObserver(lambda et, pl: oc_events.append((et, pl)))
        for line in oc_lines:
            oc_obs(line)

        _, parsed_oc_metrics = runner_mod._parse_opencode_jsonl("\n".join(oc_lines))
        live_oc_metrics = oc_events[-1][1]
        for m in (live_oc_metrics, parsed_oc_metrics):
            self.assertEqual(m["turns"], 4)
            self.assertEqual(m["tool_calls"], 2)
            self.assertEqual(m["tool_errors"], 2)
            self.assertEqual(m["tool_denied"], 1)
            self.assertEqual(m["context_tokens"], 4500)
            self.assertEqual(m["peak_context_tokens"], 22000)
            # 1 heuristic drop (22k -> 6k) + 1 explicit compaction (should not double-count 6k -> 4.5k).
            self.assertEqual(m["compactions"], 2)
            self.assertEqual(m["total_tokens"], 47500)

        comp_events = [pl for et, pl in oc_events if et == "compaction"]
        self.assertEqual(len(comp_events), 2)
        self.assertEqual(comp_events[0]["reason"], "context_drop")
        self.assertEqual(comp_events[0]["before_tokens"], 22000)
        self.assertEqual(comp_events[0]["after_tokens"], 6000)
        self.assertEqual(comp_events[1]["reason"], "auto")
        self.assertEqual(comp_events[1]["before_tokens"], 6000)

        tool_res_events = [pl for et, pl in oc_events if et == "tool_result"]
        self.assertEqual(len(tool_res_events), 2)
        self.assertTrue(tool_res_events[0]["is_denied"])
        self.assertTrue(tool_res_events[0]["is_error"])
        self.assertFalse(tool_res_events[1]["is_denied"])
        self.assertTrue(tool_res_events[1]["is_error"])

        # Pi: verify explicit auto_compaction_end + OpenAI-style inclusive cached input does not double-count context.
        pi_lines = [
            json.dumps({"type": "tool_execution_start", "toolCallId": "p1", "toolName": "bash", "args": {"command": "cat /root/x"}}),
            json.dumps({"type": "tool_execution_end", "toolCallId": "p1", "toolName": "bash", "result": "exit_code=1\nPermission denied", "isError": True}),
            json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "name": "bash"}],
                    "usage": {"inputTokens": 12000, "cachedTokens": 8000, "outputTokens": 1000, "totalTokens": 13000},
                },
            }),
            json.dumps({"type": "auto_compaction_end", "reason": "threshold", "tokensBefore": 13000, "tokensAfter": 4200, "aborted": False}),
            json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {"inputTokens": 4500, "cachedTokens": 2000, "outputTokens": 500, "totalTokens": 5000},
                },
            }),
        ]
        pi_events: list[tuple[str, dict[str, object]]] = []
        pi_obs = runner_mod._PiStreamObserver(lambda et, pl: pi_events.append((et, pl)))
        for line in pi_lines:
            pi_obs(line)
        _, parsed_pi_metrics = runner_mod._parse_pi_jsonl("\n".join(pi_lines))
        live_pi_metrics = pi_events[-1][1]
        for m in (live_pi_metrics, parsed_pi_metrics):
            self.assertEqual(m["turns"], 2)
            self.assertEqual(m["tool_errors"], 1)
            self.assertEqual(m["tool_denied"], 1)
            self.assertEqual(m["context_tokens"], 5000)
            self.assertEqual(m["peak_context_tokens"], 13000)
            self.assertEqual(m["compactions"], 1)

    def test_session_limits_persistence_migration_compaction_sync_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(legacy_db))
            conn.execute(
                """
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY, server_pid INTEGER NOT NULL, worker_pid INTEGER,
                    tool TEXT NOT NULL, task_id TEXT, role TEXT NOT NULL, mode TEXT NOT NULL,
                    endpoint TEXT NOT NULL, model TEXT NOT NULL, backend TEXT NOT NULL,
                    effort TEXT NOT NULL, cwd TEXT NOT NULL, prompt_preview TEXT NOT NULL,
                    status TEXT NOT NULL, phase TEXT NOT NULL, started_at TEXT NOT NULL,
                    finished_at TEXT, duration_s REAL, exit_code INTEGER, metrics_json TEXT,
                    output_text TEXT, output_preview TEXT
                );
                """
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, server_pid, worker_pid, tool, task_id, role, mode, endpoint,
                    model, backend, effort, cwd, prompt_preview, status, phase, started_at
                ) VALUES ('old-1', 123, NULL, 'run_worker', NULL, 'worker', 'edit', 'ep',
                          'demo', 'opencode', 'medium', ?, 'Legacy row', 'completed', 'finished', '2026-01-01T00:00:00Z')
                """,
                (tmp,),
            )
            conn.commit()
            conn.close()

            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "state_db": str(legacy_db),
                        "endpoints": {"ep": {"url": "http://127.0.0.1:19999", "api": "openai"}},
                        "roles": {
                            "worker": {
                                "endpoint": "ep",
                                "model": "demo",
                                "mode": "edit",
                                "max_steps": 33,
                                "context_window": 131072,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg = cfg_mod.load_config(cfg_path)
            role, ep, _ = cfg.get_role("worker")
            assert role is not None and ep is not None

            app = dash_mod.DashboardApp(mode="local", config_path=cfg_path, db_path=legacy_db, probe_ttl_seconds=60.0)
            try:
                sid, _ = app.store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Fresh row",
                    effort="medium",
                )
                stored = app.store.get(sid)
                self.assertIsNotNone(stored)
                assert stored is not None
                self.assertEqual(stored["max_steps"], 33)
                self.assertEqual(stored["context_window"], 131072)

                # Verify compaction events survive metadata_only pusher sanitization.
                pusher = sessions_mod._HubPusher(
                    cfg_mod.DashboardConfig(metadata_only=True, push_url="http://127.0.0.1:1"),
                    "host-a",
                )
                try:
                    pusher.enqueue_event(
                        {"session_id": sid, "seq": 1, "ts": "2026-01-01T00:00:01Z", "event_type": "text", "payload": {"text": "secret"}}
                    )
                    pusher.enqueue_event(
                        {"session_id": sid, "seq": 2, "ts": "2026-01-01T00:00:02Z", "event_type": "compaction", "payload": {"reason": "auto", "before_tokens": 20000, "after_tokens": 5000}}
                    )
                    self.assertEqual([e["event_type"] for e in pusher._events], ["compaction"])
                finally:
                    pusher.stop(timeout=0.5)

                # Verify hub upsert preserves max_steps & context_window.
                hub_db = Path(tmp) / "hub.db"
                hub_store = sessions_mod.SessionStore(hub_db, reconcile_local_pids=False)
                try:
                    push_row = dict(stored)
                    push_row["session_id"] = "remote-synced-1"
                    hub_store.upsert_remote_batch({"host_id": "remote-a", "sessions": [push_row]})
                    synced = hub_store.get("remote-synced-1")
                    self.assertIsNotNone(synced)
                    assert synced is not None
                    self.assertEqual(synced["max_steps"], 33)
                    self.assertEqual(synced["context_window"], 131072)
                finally:
                    hub_store.close()

                with _DashboardFixture(app) as fx:
                    # Legacy row gets config-enriched limits on overview & session detail endpoints.
                    ov = json.loads(urllib.request.urlopen(f"{fx.url}/api/v1/overview", timeout=5).read().decode("utf-8"))
                    legacy_row = next(s for s in ov["sessions"]["recent"] if s["session_id"] == "old-1")
                    self.assertEqual(legacy_row["max_steps"], 33)
                    self.assertEqual(legacy_row["context_window"], 131072)

                    detail = json.loads(urllib.request.urlopen(f"{fx.url}/api/v1/sessions/old-1", timeout=5).read().decode("utf-8"))
                    self.assertEqual(detail["session"]["max_steps"], 33)
                    self.assertEqual(detail["session"]["context_window"], 131072)

                    html = urllib.request.urlopen(f"{fx.url}/", timeout=5).read().decode("utf-8")
                    for needle in (
                        "tool-call",
                        "tool-result",
                        "is-denied",
                        "is-error",
                        "ev-compaction",
                        "summarizeToolInput",
                        "formatContextSummary",
                        "groupActiveWorkQueues",
                        "queue-batch-group",
                        "queue-batch-head",
                        "queue-inflight-count",
                        "data-qgroup",
                        "No active work queued.",
                        ".transcript > *",
                        "flex: 0 0 auto;",
                        "isPlanExecuteSession",
                        "renderPlanExecuteAgentCard",
                        "pe-agents-strip",
                        "pe-insp-grid",
                        "ev-handoff",
                        "formatTokRate",
                        "renderSpeedSummary",
                        "speed-chip",
                    ):
                        self.assertIn(needle, html)
                    self.assertNotIn("expandedFinishedQueues", html)

                    # Verify plan-execute session surfaces executor role in overview['roles'].
                    pe_metrics = {
                        "turns": 4,
                        "total_tokens": 500,
                        "plan_execute": {
                            "active_phase": "execute",
                            "handoffs": 1,
                            "max_handoffs": 16,
                            "planner": {"role": "worker", "endpoint": "ep", "model": "demo", "passes": 1, "metrics": {"turns": 2, "total_tokens": 200}},
                            "executor": {"role": "remote-exec-only", "endpoint": "gpu", "model": "qwen", "passes": 1, "metrics": {"turns": 2, "total_tokens": 300}},
                        },
                    }
                    app.store.upsert_remote_batch(
                        {
                            "host_id": "remote-pe",
                            "sessions": [
                                {
                                    "session_id": "pe-role-test-1",
                                    "tool": "orchestrate",
                                    "role": "worker",
                                    "mode": "plan-execute",
                                    "endpoint": "ep",
                                    "model": "demo",
                                    "backend": "opencode",
                                    "effort": "medium",
                                    "cwd": tmp,
                                    "prompt_preview": "Plan execute check",
                                    "status": "completed",
                                    "phase": "finished",
                                    "started_at": "2026-12-20T00:00:00Z",
                                    "metrics": pe_metrics,
                                }
                            ],
                        }
                    )
                    ov_pe = json.loads(urllib.request.urlopen(f"{fx.url}/api/v1/overview", timeout=5).read().decode("utf-8"))
                    self.assertIn("remote-exec-only", ov_pe["roles"])
            finally:
                app.close()

    def test_opencode_db_speed_query_and_pi_live_speed_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            oc_db = tmp_path / "opencode.db"
            conn = sqlite3.connect(str(oc_db))
            conn.execute(
                "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT)"
            )
            msgs = [
                # Prior agent message before min_created_ms (must be excluded when filtered)
                (
                    "m0",
                    "ses_s1",
                    1,
                    1000,
                    json.dumps(
                        {
                            "agent": "plan",
                            "finish": "stop",
                            "time": {"created": 1000, "firstToken": 2000, "streamed": 3000, "completed": 3100},
                            "tokens": {"input": 5000, "output": 100, "reasoning": 0, "cache": {"read": 0}},
                        }
                    ),
                ),
                # Build turn 1: prefill=1000 tok / 0.5s, decode=200+50=250 tok / 1.0s (completed=9000 due to 7s tool call excluded!)
                (
                    "m1",
                    "ses_s1",
                    2,
                    5000,
                    json.dumps(
                        {
                            "agent": "build",
                            "finish": "tool-calls",
                            "time": {"created": 5000, "firstToken": 5500, "streamed": 6500, "completed": 13500},
                            "tokens": {"input": 1000, "output": 200, "reasoning": 50, "cache": {"read": 2000}},
                        }
                    ),
                ),
                # Build turn 2: prefill=500 tok / 0.5s, decode=150 tok / 1.0s
                (
                    "m2",
                    "ses_s1",
                    3,
                    14000,
                    json.dumps(
                        {
                            "agent": "build",
                            "finish": "stop",
                            "time": {"created": 14000, "firstToken": 14500, "streamed": 15500, "completed": 15505},
                            "tokens": {"input": 500, "output": 150, "reasoning": 0, "cache": {"read": 3250}},
                        }
                    ),
                ),
            ]
            for mid, sid, seq, tc, raw_d in msgs:
                conn.execute(
                    "INSERT INTO session_message VALUES (?, ?, 'assistant', ?, ?, ?, ?)",
                    (mid, sid, seq, tc, tc, raw_d),
                )
            conn.commit()
            conn.close()

            orig_env = os.environ.get("LOCAL_AI_OPENCODE_DB")
            os.environ["LOCAL_AI_OPENCODE_DB"] = str(oc_db)
            try:
                spd = runner_mod._query_opencode_db_speed_metrics("ses_s1", min_created_ms=4000, agent_filter="build")
            finally:
                if orig_env is None:
                    os.environ.pop("LOCAL_AI_OPENCODE_DB", None)
                else:
                    os.environ["LOCAL_AI_OPENCODE_DB"] = orig_env

            self.assertIsNotNone(spd)
            assert spd is not None
            # Build aggregate: prefill 1500 / 1.0s = 1500.0; decode 400 / 2.0s = 200.0 (excludes 7s tool wait!)
            self.assertEqual(spd["prefill_tokens"], 1500)
            self.assertEqual(spd["prefill_s"], 1.0)
            self.assertEqual(spd["prefill_tok_s"], 1500.0)
            self.assertEqual(spd["decode_tokens"], 400)
            self.assertEqual(spd["decode_s"], 2.0)
            self.assertEqual(spd["decode_tok_s"], 200.0)

            # Pi live stream observer + _run_managed_subprocess preserves live prefill/decode rates.
            pi_script = tmp_path / "fake_pi_speed.py"
            pi_script.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "print(json.dumps({'type': 'message_start', 'message': {'role': 'assistant'}}), flush=True)",
                        "time.sleep(0.06)",
                        "print(json.dumps({'type': 'message_update', 'assistantMessageEvent': {'type': 'text_delta', 'delta': 'hello '}}), flush=True)",
                        "time.sleep(0.06)",
                        "print(json.dumps({'type': 'message_update', 'assistantMessageEvent': {'type': 'text_delta', 'delta': 'world'}}), flush=True)",
                        "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'hello world'}], 'usage': {'input': 60, 'output': 12, 'totalTokens': 72}}}), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            res_pi = runner_mod._run_managed_subprocess(
                runner_name="pi",
                cmd=[sys.executable, str(pi_script)],
                cwd=tmp_path,
                env=runner_mod._clean_subprocess_env(),
                timeout_seconds=10,
                max_output_chars=4000,
                parser=runner_mod._parse_pi_jsonl,
                role_name="pi-worker",
                line_observer_factory=lambda on_step: runner_mod._PiStreamObserver(None, on_step_progress=on_step),
            )
            self.assertTrue(res_pi["ok"])
            self.assertGreater(float(res_pi["metrics"]["prefill_tok_s"] or 0), 0.0)
            self.assertGreater(float(res_pi["metrics"]["decode_tok_s"] or 0), 0.0)
            self.assertEqual(res_pi["metrics"]["prefill_tokens"], 60)
            self.assertEqual(res_pi["metrics"]["decode_tokens"], 12)

    def test_dashboard_benchmark_cancel_endpoints_and_ui(self) -> None:
        from local_ai_dashboard_ui import DASHBOARD_HTML

        for needle in (
            "benchmark-cancel-btn",
            "cancelBenchmark",
            "/api/v1/benchmark/cancel",
            "bench cancelled",
        ):
            self.assertIn(needle, DASHBOARD_HTML)

        stop_ep = threading.Event()

        class SlowMockEndpoint(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                body = json.dumps({"data": [{"id": "slow-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                raw_len = int(self.headers.get("Content-Length") or "0")
                if raw_len:
                    self.rfile.read(raw_len)
                stop_ep.wait(4.0)
                if stop_ep.is_set():
                    return
                body = json.dumps(
                    {
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                    }
                ).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        ep_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowMockEndpoint)
        ep_port = ep_srv.server_address[1]
        ep_thread = threading.Thread(target=ep_srv.serve_forever, daemon=True)
        ep_thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bench-dash-cancel.db"
                cfg_path = Path(tmp) / "cfg.json"
                cfg_path.write_text(
                    json.dumps(
                        {
                            "state_db": str(db_path),
                            "dashboard": {"host_id": "local-ws"},
                            "endpoints": {"ep": {"url": f"http://127.0.0.1:{ep_port}", "api": "openai"}},
                            "roles": {"worker": {"endpoint": "ep", "model": "slow-model", "mode": "edit"}},
                        }
                    ),
                    encoding="utf-8",
                )
                app = dash_mod.DashboardApp(mode="local", config_path=cfg_path, db_path=db_path)
                with _DashboardFixture(app) as fx:
                    st_start, _ = _http_call(
                        f"{fx.url}/api/v1/benchmark",
                        method="POST",
                        body={"mode": "api", "wake": False},
                    )
                    self.assertEqual(st_start, 202)

                    saw_running = False
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl:
                        _, ov_raw = _http_call(f"{fx.url}/api/v1/overview")
                        if json.loads(ov_raw).get("benchmark_running"):
                            saw_running = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(saw_running)

                    st_can, body_can = _http_call(f"{fx.url}/api/v1/benchmark/cancel", method="POST")
                    self.assertEqual(st_can, 200)
                    self.assertTrue(json.loads(body_can)["cancelling"])

                    cancelled_done = False
                    dl2 = time.monotonic() + 2.0
                    while time.monotonic() < dl2:
                        _, ov_raw = _http_call(f"{fx.url}/api/v1/overview")
                        ov = json.loads(ov_raw)
                        if not ov["benchmark_running"] and ov.get("last_benchmark") is not None:
                            self.assertFalse(ov["benchmark_cancelling"])
                            self.assertTrue(ov["last_benchmark"]["cancelled"])
                            self.assertFalse(ov["last_benchmark"]["ok"])
                            cancelled_done = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(cancelled_done, "Expected dashboard benchmark to stop promptly on cancel")
        finally:
            stop_ep.set()
            ep_srv.shutdown()
            ep_srv.server_close()
            ep_thread.join(timeout=5)

    def test_inspector_scroll_containment_ui(self) -> None:
        from local_ai_dashboard_ui import DASHBOARD_HTML

        for needle in (
            "height: calc(100vh - 86px);",
            "overscroll-behavior: contain;",
            "max-height: 34vh;",
            "min-height: 0;",
            "const prevScrollTop = container.scrollTop;",
            "container.scrollTop = prevScrollTop;",
            'el("inspector").addEventListener("wheel"',
            "{ passive: false }",
            "e.preventDefault();",
            "normalizeWheelDelta",
            "canScrollInDirection",
        ):
            self.assertIn(needle, DASHBOARD_HTML)

    def test_dashboard_context_benchmark_options_and_matrix_ui(self) -> None:
        from local_ai_dashboard_ui import DASHBOARD_HTML

        for needle in (
            "bench-config-panel",
            "bench-results-wrap",
            "bench-run-btn",
            "benchmark-progress-label",
            "renderBenchmarkMatrix",
            "context_sizes",
            "bench-preset-btn",
            "persisted_benchmarks",
            "benchmark-results-btn",
            "bench-results-modal",
            "openBenchmarkResultsModal",
            "closeBenchmarkResultsModal",
            "bench-res-role",
        ):
            self.assertIn(needle, DASHBOARD_HTML)

        class ContextMockEndpoint(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                body = json.dumps({"data": [{"id": "ctx-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                raw_len = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(raw_len).decode("utf-8")) if raw_len else {}
                msgs = req.get("messages") or []
                ptok = max(40, len(str(msgs[-1].get("content") or "")) // 4) if msgs else 40
                body = json.dumps(
                    {
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "def f(): pass"}}],
                        "usage": {"prompt_tokens": ptok, "completion_tokens": 60, "total_tokens": ptok + 60},
                        "timings": {
                            "prompt_n": ptok,
                            "prompt_ms": 100.0,
                            "prompt_per_second": float(ptok) / 0.1,
                            "predicted_n": 60,
                            "predicted_ms": 300.0,
                            "predicted_per_second": 200.0,
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ep_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ContextMockEndpoint)
        ep_port = ep_srv.server_address[1]
        ep_thread = threading.Thread(target=ep_srv.serve_forever, daemon=True)
        ep_thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "ctx-dash.db"
                cfg_path = Path(tmp) / "cfg.json"
                cfg_path.write_text(
                    json.dumps(
                        {
                            "state_db": str(db_path),
                            "dashboard": {"host_id": "local-ws"},
                            "endpoints": {"ep": {"url": f"http://127.0.0.1:{ep_port}", "api": "openai"}},
                            "roles": {"worker": {"endpoint": "ep", "model": "ctx-model", "mode": "edit"}},
                        }
                    ),
                    encoding="utf-8",
                )
                app = dash_mod.DashboardApp(mode="local", config_path=cfg_path, db_path=db_path)
                with _DashboardFixture(app) as fx:
                    st_start, _ = _http_call(
                        f"{fx.url}/api/v1/benchmark",
                        method="POST",
                        body={
                            "mode": "api",
                            "context_sizes": [0, 1024],
                            "cache_bust": True,
                            "wake": False,
                        },
                    )
                    self.assertEqual(st_start, 202)
                    done = False
                    dl = time.monotonic() + 5.0
                    while time.monotonic() < dl:
                        _, ov_raw = _http_call(f"{fx.url}/api/v1/overview")
                        ov = json.loads(ov_raw)
                        if not ov["benchmark_running"] and ov.get("last_benchmark") is not None:
                            lb = ov["last_benchmark"]
                            self.assertTrue(lb["ok"])
                            self.assertEqual(lb["context_sizes"], [0, 1024])
                            curve = lb["results"][0]["context_curve"]
                            self.assertEqual([pt["target_context_tokens"] for pt in curve], [0, 1024])
                            self.assertAlmostEqual(curve[1]["per_slot_tok_s"], 200.0, places=1)
                            self.assertGreater(curve[1]["prefill_tok_s"], 0)
                            persisted = ov.get("persisted_benchmarks") or []
                            self.assertEqual([pt["target_context_tokens"] for pt in persisted], [0, 1024])
                            done = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(done)
        finally:
            ep_srv.shutdown()
            ep_srv.server_close()
            ep_thread.join(timeout=5)

    def test_local_dashboard_hides_removed_roles_but_restores_saved_data_when_readded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hide-removed.db"
            cfg_path = Path(tmp) / "cfg.json"
            full_roles = {
                "keep-role": {"endpoint": "ep", "model": "keep-model", "mode": "edit"},
                "temp-role": {"endpoint": "ep", "model": "temp-model", "mode": "edit"},
            }
            cfg_path.write_text(
                json.dumps(
                    {
                        "state_db": str(db_path),
                        "endpoints": {"ep": {"url": "http://127.0.0.1:19999", "api": "openai"}},
                        "roles": full_roles,
                    }
                ),
                encoding="utf-8",
            )
            app = dash_mod.DashboardApp(mode="local", config_path=cfg_path, db_path=db_path, probe_ttl_seconds=60.0)
            try:
                cfg_initial = cfg_mod.load_config(cfg_path)
                for r_name in ("keep-role", "temp-role"):
                    r_obj, ep_obj, _ = cfg_initial.get_role(r_name)
                    assert r_obj is not None and ep_obj is not None
                    sid, _ = app.store.register(
                        tool="run_worker",
                        role=r_obj,
                        endpoint=ep_obj,
                        backend="opencode",
                        cwd=tmp,
                        prompt=f"Task for {r_name}",
                        effort="medium",
                    )
                    app.store.finish(
                        sid,
                        ok=True,
                        exit_code=0,
                        duration_s=15.0,
                        output="ok",
                        metrics={"output_tokens": 1500, "total_tokens": 2000},
                    )
                    app.store.record_role_benchmark(
                        role=r_name,
                        endpoint=ep_obj.name,
                        model=r_obj.model,
                        active_slots=1,
                        context_tokens=0,
                        prompt_tokens=64,
                        duration_s=18.0,
                        decode_tok_s=120.0,
                    )

                ov1 = app.build_overview(force_probe=True)
                self.assertEqual([r["role"] for r in ov1["worker_roles"]], ["keep-role", "temp-role"])
                self.assertEqual({b["role"] for b in ov1["persisted_benchmarks"]}, {"keep-role", "temp-role"})

                # Remove temp-role from config.json
                cfg_path.write_text(
                    json.dumps(
                        {
                            "state_db": str(db_path),
                            "endpoints": {"ep": {"url": "http://127.0.0.1:19999", "api": "openai"}},
                            "roles": {"keep-role": full_roles["keep-role"]},
                        }
                    ),
                    encoding="utf-8",
                )
                ov2 = app.build_overview(force_probe=True)
                self.assertEqual([r["role"] for r in ov2["worker_roles"]], ["keep-role"])
                self.assertEqual({b["role"] for b in ov2["persisted_benchmarks"]}, {"keep-role"})

                # Re-add temp-role to config.json and verify historical stats & baselines come back
                cfg_path.write_text(
                    json.dumps(
                        {
                            "state_db": str(db_path),
                            "endpoints": {"ep": {"url": "http://127.0.0.1:19999", "api": "openai"}},
                            "roles": full_roles,
                        }
                    ),
                    encoding="utf-8",
                )
                ov3 = app.build_overview(force_probe=True)
                self.assertEqual({r["role"] for r in ov3["worker_roles"]}, {"keep-role", "temp-role"})
                temp_entry = next(r for r in ov3["worker_roles"] if r["role"] == "temp-role")
                self.assertFalse(temp_entry["cold_start"])
                self.assertGreater(temp_entry["samples"], 0)
                self.assertEqual({b["role"] for b in ov3["persisted_benchmarks"]}, {"keep-role", "temp-role"})
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
