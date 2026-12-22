"""Unit tests for local-ai-orchestrator."""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import local_ai_config as cfg_mod  # noqa: E402
import local_ai_mcp as mcp_mod  # noqa: E402
import local_ai_runner as runner_mod  # noqa: E402
import local_ai_sessions as sessions_mod  # noqa: E402
import local_ai_wake as wake_mod  # noqa: E402


class MockServerFixture:
    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> MockServerFixture:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class ConfigAndSchemaTests(unittest.TestCase):
    def test_example_configs_parse_cleanly(self) -> None:
        for name in ("config.single-host.json", "config.dual-host-wol.json"):
            path = REPO_ROOT / "examples" / name
            cfg = cfg_mod.load_config(path)
            self.assertIsNone(cfg.load_error, msg=f"{name} failed: {cfg.load_error}")
            self.assertTrue(cfg.exists)
            self.assertGreaterEqual(len(cfg.endpoints), 1)
            self.assertGreaterEqual(len(cfg.roles), 1)

    def test_dynamic_mcp_tools_reflect_config(self) -> None:
        cfg = cfg_mod.load_config(REPO_ROOT / "examples" / "config.dual-host-wol.json")
        tools = mcp_mod.build_tools_schema(cfg)
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            ["local_ai_status", "run_worker", "run_parallel_workers", "wake_endpoint", "worker_session", "benchmark_roles"],
        )

        run_worker = next(t for t in tools if t["name"] == "run_worker")
        self.assertEqual(
            run_worker["inputSchema"]["properties"]["role"]["enum"],
            ["fast-worker", "parallel-worker", "scout"],
        )
        wake_tool = next(t for t in tools if t["name"] == "wake_endpoint")
        self.assertEqual(
            wake_tool["inputSchema"]["properties"]["endpoint"]["enum"],
            ["gpu-node", "primary"],
        )

    def test_opencode_provider_overlay_pins_small_model(self) -> None:
        cfg = cfg_mod.load_config(REPO_ROOT / "examples" / "config.dual-host-wol.json")
        role, endpoint, err = cfg.get_role("fast-worker")
        self.assertIsNone(err)
        assert role is not None and endpoint is not None
        overlay = runner_mod.build_opencode_provider_overlay(
            role,
            endpoint,
            effort="high",
            provider_timeout_seconds=2400,
        )
        self.assertEqual(overlay["small_model"], "gpu-node/gpu-worker-model")
        self.assertEqual(
            overlay["provider"]["gpu-node"]["options"]["baseURL"],
            "http://192.0.2.50:8080/v1",
        )
        self.assertEqual(overlay["provider"]["gpu-node"]["options"]["timeout"], 2400000)
        self.assertIn("gpu-worker-model", overlay["provider"]["gpu-node"]["models"])
        self.assertEqual(
            overlay["provider"]["gpu-node"]["models"]["gpu-worker-model"]["options"]["reasoningEffort"],
            "high",
        )
        self.assertIn("xhigh", overlay["provider"]["gpu-node"]["models"]["gpu-worker-model"]["variants"])

    def test_configurable_timeouts_and_xhigh_effort(self) -> None:
        raw = {
            "default_timeout_seconds": 1500,
            "max_timeout_seconds": 4200,
            "prewarm_timeout_seconds": 900,
            "provider_timeout_seconds": 4200,
            "endpoints": {"ep": {"url": "http://127.0.0.1:8080", "api": "openai"}},
            "roles": {
                "r1": {
                    "endpoint": "ep",
                    "model": "m1",
                    "default_effort": "xhigh",
                    "timeout_seconds": 2400,
                }
            },
        }
        cfg = cfg_mod.parse_config_dict(raw, Path("/tmp/test-timeouts.json"))
        self.assertEqual(cfg.default_timeout_seconds, 1500)
        self.assertEqual(cfg.max_timeout_seconds, 4200)
        self.assertEqual(cfg.prewarm_timeout_seconds, 900)
        self.assertEqual(cfg.provider_timeout_seconds, 4200)
        self.assertEqual(cfg.roles["r1"].default_effort, "xhigh")
        self.assertEqual(cfg.roles["r1"].timeout_seconds, 2400)

        tools = mcp_mod.build_tools_schema(cfg)
        run_worker = next(t for t in tools if t["name"] == "run_worker")
        t_schema = run_worker["inputSchema"]["properties"]["timeout_seconds"]
        self.assertEqual(t_schema["default"], 1500)
        self.assertEqual(t_schema["maximum"], 4200)
        self.assertIn("xhigh", run_worker["inputSchema"]["properties"]["reasoning_effort"]["enum"])

    def test_jsonl_metrics_parsing_and_formatting(self) -> None:
        oc_jsonl = "\n".join(
            [
                json.dumps({"type": "tool_use", "part": {"tool": "read"}}),
                json.dumps({"type": "text", "part": {"text": "## Findings\n- ok"}}),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "tokens": {
                                "input": 1000,
                                "output": 200,
                                "reasoning": 50,
                                "cache": {"read": 400},
                            }
                        },
                    }
                ),
            ]
        )
        oc_text, oc_metrics = runner_mod._parse_opencode_jsonl(oc_jsonl)
        self.assertEqual(oc_text, "## Findings\n- ok")
        self.assertEqual(oc_metrics["turns"], 1)
        self.assertEqual(oc_metrics["tool_calls"], 1)
        self.assertEqual(oc_metrics["total_tokens"], 1250)
        self.assertEqual(oc_metrics["cached_tokens"], 400)

        summary = mcp_mod.format_metrics_summary(oc_metrics)
        self.assertIn("turns=1", summary)
        self.assertIn("tools=1", summary)
        self.assertIn("tokens=1250", summary)

        pi_jsonl = "\n".join(
            [
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "toolCall", "name": "read"},
                                {"type": "text", "text": "done"},
                            ],
                            "usage": {"inputTokens": 500, "outputTokens": 100, "totalTokens": 600},
                        },
                    }
                )
            ]
        )
        pi_text, pi_metrics = runner_mod._parse_pi_jsonl(pi_jsonl)
        self.assertEqual(pi_text, "done")
        self.assertEqual(pi_metrics["turns"], 1)
        self.assertEqual(pi_metrics["tool_calls"], 1)
        self.assertEqual(pi_metrics["total_tokens"], 600)

        plain_text, plain_metrics = runner_mod._parse_opencode_jsonl("plain text output")
        self.assertEqual(plain_text, "plain text output")
        self.assertIsNone(plain_metrics["turns"])

    def test_scout_and_worker_command_policies(self) -> None:
        self.assertIsNone(runner_mod.validate_scout_command("git status -sb"))
        self.assertIsNone(runner_mod.validate_scout_command("kubectl get pods -A | grep Running"))
        self.assertIsNotNone(runner_mod.validate_scout_command("kubectl delete pod foo"))
        self.assertIsNotNone(runner_mod.validate_scout_command("git status && rm -rf /tmp/x"))
        self.assertIsNotNone(runner_mod.validate_scout_command("echo hi > file.txt"))

        self.assertIsNone(runner_mod.validate_worker_command("go test ./..."))
        self.assertIsNotNone(runner_mod.validate_worker_command("git commit -m test"))
        self.assertIsNotNone(runner_mod.validate_worker_command("sudo reboot"))

    def test_mcp_jsonrpc_initialize_and_tools_list(self) -> None:
        cfg = cfg_mod.load_config(REPO_ROOT / "examples" / "config.single-host.json")
        init_resp = mcp_mod.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            cfg=cfg,
        )
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "local-ai-workers")

        list_resp = mcp_mod.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            cfg=cfg,
        )
        assert list_resp is not None
        tools = list_resp["result"]["tools"]
        self.assertEqual(len(tools), 6)
        tool_names = {t["name"] for t in tools}
        self.assertIn("benchmark_roles", tool_names)
        for tool_name in ("local_ai_status", "run_worker", "run_parallel_workers", "worker_session"):
            tool_def = next(t for t in tools if t["name"] == tool_name)
            self.assertIn("timeout or disconnect", tool_def["description"].lower())

    def test_durable_session_store_attach_cancel_and_orphan_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sessions.db"
            raw = {
                "state_db": str(db_path),
                "endpoints": {"primary": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                "roles": {"worker": {"endpoint": "primary", "model": "demo-model", "mode": "edit"}},
            }
            cfg = cfg_mod.parse_config_dict(raw, Path(tmp) / "config.json")
            role, endpoint, err = cfg.get_role("worker")
            self.assertIsNone(err)
            assert role is not None and endpoint is not None

            store = mcp_mod.get_session_store(cfg)
            try:
                sid, handle = store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=endpoint,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Implement feature X",
                    effort="medium",
                    phase="running",
                )

                # Non-blocking attach (wait_seconds=0) while running returns still_running=True.
                ok_poll, poll_text = mcp_mod.tool_worker_session(
                    cfg, {"action": "attach", "session_id": sid, "wait_seconds": 0}
                )
                self.assertTrue(ok_poll)
                poll_data = json.loads(poll_text)
                self.assertTrue(poll_data["still_running"])
                self.assertEqual(poll_data["status"], "running")

                # List via worker_session and local_ai_status both show the active session.
                ok_list, list_text = mcp_mod.tool_worker_session(cfg, {"action": "list"})
                self.assertTrue(ok_list)
                list_data = json.loads(list_text)
                self.assertEqual(list_data["active_count"], 1)
                self.assertEqual(list_data["active"][0]["session_id"], sid)

                ok_status, status_text = mcp_mod.tool_local_ai_status(cfg, {})
                self.assertTrue(ok_status)
                status_data = json.loads(status_text)
                self.assertEqual(status_data["sessions"]["active_count"], 1)

                # Blocking attach wakes up when a background thread finishes the session and returns full output.
                metrics = {"turns": 3, "tool_calls": 4, "total_tokens": 1200}

                def _finish_soon() -> None:
                    import time

                    time.sleep(0.05)
                    store.finish(
                        sid,
                        ok=True,
                        exit_code=0,
                        duration_s=4.2,
                        output="## Changes\n- full durable output",
                        metrics=metrics,
                    )

                finisher = threading.Thread(target=_finish_soon, daemon=True)
                finisher.start()
                ok_attach, attach_text = mcp_mod.tool_worker_session(
                    cfg, {"action": "attach", "session_id": sid, "wait_seconds": 5}
                )
                finisher.join(timeout=2)
                self.assertTrue(ok_attach)
                self.assertIn(f"session={sid}", attach_text)
                self.assertIn("tokens=1200", attach_text)
                self.assertIn("full durable output", attach_text)
                self.assertFalse(handle.cancel_event.is_set())

                # Cancel invokes registered callback and records cancelled state.
                sid_cancel, cancel_handle = store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=endpoint,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Cancelable task",
                    effort="medium",
                    phase="running",
                )
                cb_called = threading.Event()
                store.attach_process(sid_cancel, None, cb_called.set)
                ok_cancel, cancel_text = mcp_mod.tool_worker_session(
                    cfg, {"action": "cancel", "session_id": sid_cancel}
                )
                self.assertTrue(ok_cancel)
                self.assertTrue(cb_called.is_set())
                self.assertTrue(cancel_handle.cancel_event.is_set())
                self.assertIn("Cancellation requested", json.loads(cancel_text)["message"])
                store.finish(
                    sid_cancel,
                    ok=False,
                    exit_code=130,
                    duration_s=0.1,
                    output="Cancelled by coordinator.",
                    cancelled=True,
                )

                # Simulated MCP restart: dead server_pid row becomes 'orphaned', completed row remains attachable.
                dead_store = sessions_mod.SessionStore(db_path, server_pid=999999)
                dead_sid, _ = dead_store.register(
                    tool="run_worker",
                    role=role,
                    endpoint=endpoint,
                    backend="sdk",
                    cwd=tmp,
                    prompt="Interrupted on server exit",
                    effort="medium",
                    phase="running",
                )
                dead_store.close()

                # Evict cached store to simulate a fresh MCP server process opening the same DB.
                with mcp_mod._STORE_LOCK:
                    old = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
                    if old is not None:
                        old.close()

                restarted_store = mcp_mod.get_session_store(cfg)
                snap_restarted = restarted_store.snapshot()
                self.assertEqual(snap_restarted["active_count"], 0)
                orphan_row = next(r for r in snap_restarted["recent"] if r["session_id"] == dead_sid)
                self.assertEqual(orphan_row["status"], "orphaned")

                ok_reattach, reattach_text = mcp_mod.tool_worker_session(
                    cfg, {"action": "attach", "session_id": sid, "wait_seconds": 0}
                )
                self.assertTrue(ok_reattach)
                self.assertIn("full durable output", reattach_text)
            finally:
                with mcp_mod._STORE_LOCK:
                    cached = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
                    if cached is not None:
                        cached.close()

    def test_version_files_are_synchronized(self) -> None:
        version_txt = (REPO_ROOT / "version.txt").read_text(encoding="utf-8").strip()
        plugin_version = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
        manifest_version = json.loads((REPO_ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))["."]
        flake_text = (REPO_ROOT / "flake.nix").read_text(encoding="utf-8")
        flake_match = re.search(r'baseVersion\s*=\s*"([^"]+)";\s*#\s*x-release-please-version', flake_text)
        self.assertIsNotNone(flake_match, msg="flake.nix is missing x-release-please-version baseVersion")
        assert flake_match is not None

        cfg = cfg_mod.load_config(REPO_ROOT / "examples" / "config.single-host.json")
        init_resp = mcp_mod.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            cfg=cfg,
        )
        assert init_resp is not None
        mcp_version = init_resp["result"]["serverInfo"]["version"]

        self.assertEqual(plugin_version, version_txt)
        self.assertEqual(manifest_version, version_txt)
        self.assertEqual(cfg_mod.__version__, version_txt)
        self.assertEqual(mcp_version, version_txt)
        self.assertEqual(flake_match.group(1), version_txt)


class HttpPrewarmAndWakeTests(unittest.TestCase):
    def test_llama_swap_prewarm_and_status(self) -> None:
        state = {"loaded": False, "health_hits": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/models":
                    body = {"data": [{"id": "demo-model", "status": {"value": "loaded" if state["loaded"] else "unloaded"}}]}
                elif self.path == "/running":
                    running = [{"model": "demo-model", "state": "ready"}] if state["loaded"] else []
                    body = {"running": running}
                elif self.path == "/upstream/demo-model/health":
                    state["health_hits"] += 1
                    state["loaded"] = True
                    body = {"status": "ok"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        with MockServerFixture(Handler) as srv:
            raw = {
                "endpoints": {
                    "primary": {"url": srv.url, "api": "llama-swap", "mutually_exclusive_models": True},
                    "plain": {"url": srv.url, "api": "openai"},
                },
                "roles": {
                    "worker": {"endpoint": "primary", "model": "demo-model", "mode": "edit"},
                    "plain-worker": {"endpoint": "plain", "model": "demo-model", "mode": "edit"},
                },
            }
            cfg = cfg_mod.parse_config_dict(raw, Path("/tmp/test-config.json"))
            _, primary_ep, _ = cfg.get_role("worker")
            _, plain_ep, _ = cfg.get_role("plain-worker")
            assert primary_ep is not None and plain_ep is not None

            ok, status = runner_mod.prewarm_model(primary_ep, "demo-model", 30)
            self.assertTrue(ok)
            self.assertEqual(status, "ready")
            self.assertEqual(state["health_hits"], 1)

            # Second prewarm should hit /running fast-path without hitting /health again.
            ok2, status2 = runner_mod.prewarm_model(primary_ep, "demo-model", 30)
            self.assertTrue(ok2)
            self.assertEqual(status2, "ready")
            self.assertEqual(state["health_hits"], 1)

            # Plain OpenAI endpoint skips pre-warm cleanly.
            ok_plain, status_plain = runner_mod.prewarm_model(plain_ep, "demo-model", 30)
            self.assertTrue(ok_plain)
            self.assertEqual(status_plain, "skipped")

            report = runner_mod.build_status_report(cfg)
            self.assertTrue(report["endpoints"]["primary"]["reachable"])
            self.assertEqual(report["endpoints"]["primary"]["running"][0]["model"], "demo-model")
            self.assertTrue(report["endpoints"]["plain"]["reachable"])

    def test_init_upsnap_env_permissions_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "upsnap.env"
            ok1, msg1 = wake_mod.init_upsnap_env(target)
            self.assertTrue(ok1)
            self.assertIn("Created", msg1)
            mode = stat.S_IMODE(target.stat().st_mode)
            self.assertEqual(mode, 0o600)

            target.write_text("UPSNAP_URL=http://keep-me\n", encoding="utf-8")
            ok2, msg2 = wake_mod.init_upsnap_env(target)
            self.assertTrue(ok2)
            self.assertIn("already exists", msg2)
            self.assertIn("keep-me", target.read_text(encoding="utf-8"))


class PortabilityTests(unittest.TestCase):
    def test_agy_delegate_assets_and_cli_help(self) -> None:
        self.assertTrue((REPO_ROOT / "skills" / "agy-delegate" / "SKILL.md").is_file())
        self.assertTrue((REPO_ROOT / "prompts" / "agy.md").is_file())
        script = REPO_ROOT / "bin" / "agy-delegate"
        self.assertTrue(script.is_file())
        if shutil.which("bash"):
            proc = subprocess.run(
                ["bash", str(script), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("agy-delegate", proc.stderr)

    def test_no_personal_hardware_hardcoded_in_repo(self) -> None:
        forbidden_patterns = (
            ("private RFC1918 IPv4", re.compile(r"\b(?:192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b")),
            ("Tailscale CGNAT IPv4", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b")),
            ("Tailscale domain", re.compile(r"\.ts\.net\b", re.IGNORECASE)),
            ("personal home path", re.compile(r"(?:/home/|/Users/)[a-zA-Z0-9._-]+/")),
            ("personal workspace marker", re.compile(r"\b(?:nixos-flake|github-personal)\b", re.IGNORECASE)),
        )
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for label, pattern in forbidden_patterns:
                match = pattern.search(text)
                self.assertIsNone(match, msg=f"Found {label} ({match.group(0) if match else ''}) in {path}")


if __name__ == "__main__":
    unittest.main()
