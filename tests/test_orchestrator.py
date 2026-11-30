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
        self.assertEqual(names, ["local_ai_status", "run_worker", "run_parallel_workers", "wake_endpoint"])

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
        overlay = runner_mod.build_opencode_provider_overlay(role, endpoint)
        self.assertEqual(overlay["small_model"], "gpu-node/gpu-worker-model")
        self.assertEqual(
            overlay["provider"]["gpu-node"]["options"]["baseURL"],
            "http://192.0.2.50:8080/v1",
        )
        self.assertIn("gpu-worker-model", overlay["provider"]["gpu-node"]["models"])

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
        self.assertEqual(len(list_resp["result"]["tools"]), 4)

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
        forbidden = ("192.168.1.43", "strix-halo", "windows-4090", "chrundle", "corsair-workstation")
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for token in forbidden:
                self.assertNotIn(token, text, msg=f"Found personal token {token!r} in {path}")


if __name__ == "__main__":
    unittest.main()
