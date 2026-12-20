"""Tests for out-of-band role benchmarking CLI, MCP tool, contention probing, and EWMA seeding."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import local_ai_benchmark as bench_mod  # noqa: E402
import local_ai_config as cfg_mod  # noqa: E402
import local_ai_mcp as mcp_mod  # noqa: E402
import local_ai_sessions as sessions_mod  # noqa: E402
import local_ai_wave as wave_mod  # noqa: E402


class _MockOpenAIServer:
    def __init__(self, *, fast_delay: float, slow_delay: float) -> None:
        self.fast_delay = fast_delay
        self.slow_delay = slow_delay
        self._lock = threading.Lock()
        self._in_flight: dict[str, int] = {}
        self.seen_models: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.endswith("/v1/models") or self.path.endswith("/models"):
                    body = json.dumps({"data": [{"id": "fast-model"}, {"id": "slow-model"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                raw_len = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(raw_len).decode("utf-8")) if raw_len else {}
                model = str(payload.get("model") or "fast-model")

                with outer._lock:
                    outer.seen_models.append(model)
                    cur = outer._in_flight.get(model, 0) + 1
                    outer._in_flight[model] = cur

                try:
                    if model == "fast-model":
                        time.sleep(outer.fast_delay)
                        comp_tok = 300
                    else:
                        # Simulate contention slowdown when concurrent slots hit slow-model
                        time.sleep(outer.slow_delay * (1.0 + 0.5 * (cur - 1)))
                        comp_tok = 160
                finally:
                    with outer._lock:
                        outer._in_flight[model] = max(0, outer._in_flight.get(model, 1) - 1)

                resp = {
                    "id": "cmpl-bench",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "def parse(): pass"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": comp_tok, "total_tokens": 50 + comp_tok},
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self) -> _MockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


class RoleBenchmarkTests(unittest.TestCase):
    def test_api_benchmark_seeds_ewma_and_measures_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _MockOpenAIServer(fast_delay=0.05, slow_delay=0.14) as srv:
            db_path = Path(tmp) / "bench.db"
            cfg = cfg_mod.parse_config_dict(
                {
                    "state_db": str(db_path),
                    "endpoints": {
                        "ep-fast": {"url": srv.url, "api": "openai", "contention_factor": 0.0},
                        "ep-pool": {"url": srv.url, "api": "openai", "contention_factor": 0.45},
                    },
                    "roles": {
                        "fast-coder": {"endpoint": "ep-fast", "model": "fast-model", "mode": "edit", "max_concurrency": 1},
                        "pool-coder": {"endpoint": "ep-pool", "model": "slow-model", "mode": "edit", "max_concurrency": 3},
                    },
                },
                Path(tmp) / "cfg.json",
            )
            store = sessions_mod.SessionStore(db_path)
            try:
                ok, report = bench_mod.run_role_benchmark(
                    cfg,
                    store,
                    mode="api",
                    samples=1,
                    max_tokens=300,
                    baseline_task_tokens=4000,
                    test_concurrency=True,
                    wake=False,
                    seed_store=True,
                )
                self.assertTrue(ok, msg=report)
                self.assertEqual(report["succeeded"], 2)
                by_role = {r["role"]: r for r in report["results"]}
                self.assertGreater(by_role["fast-coder"]["measured_tok_s"], by_role["pool-coder"]["measured_tok_s"])
                self.assertLess(by_role["fast-coder"]["seeded_duration_s"], by_role["pool-coder"]["seeded_duration_s"])
                self.assertIsNotNone(by_role["pool-coder"]["observed_contention_factor"])
                self.assertGreater(by_role["pool-coder"]["observed_contention_factor"], 0.1)

                perf = store.get_role_perf_stats(
                    ["fast-coder", "pool-coder"],
                    contention_by_role={"fast-coder": 0.0, "pool-coder": 0.45},
                )
                self.assertEqual(perf["fast-coder"]["samples"], 1)
                self.assertEqual(perf["pool-coder"]["samples"], 3)
                self.assertEqual(set(perf["pool-coder"]["by_slots"].keys()), {"1", "2", "3"})
                self.assertEqual([pt["slots"] for pt in by_role["pool-coder"]["slot_curve"]], [1, 2, 3])
                self.assertGreater(
                    by_role["pool-coder"]["slot_curve"][2]["seeded_duration_s"],
                    by_role["pool-coder"]["slot_curve"][0]["seeded_duration_s"],
                )
                self.assertGreater(perf["fast-coder"]["ewma_tok_s"], perf["pool-coder"]["ewma_tok_s"])

                # Estimator picks fast-coder as strictly faster than pool-coder and uses empirical per-k curve
                fast_r, fast_ep, _ = cfg.get_role("fast-coder")
                pool_r, pool_ep, _ = cfg.get_role("pool-coder")
                assert fast_r and fast_ep and pool_r and pool_ep
                est = wave_mod.RoleSpeedEstimator(
                    [
                        {"role": fast_r, "endpoint": fast_ep, "concurrency": 1},
                        {"role": pool_r, "endpoint": pool_ep, "concurrency": 3},
                    ],
                    perf,
                )
                self.assertLess(est.speed_sort_key("fast-coder"), est.speed_sort_key("pool-coder"))
                self.assertAlmostEqual(
                    est.estimate_duration("pool-coder", 2, "normal"),
                    perf["pool-coder"]["by_slots"]["2"]["ewma_duration_s"],
                    places=1,
                )
                self.assertAlmostEqual(
                    est.estimate_duration("pool-coder", 3, "normal"),
                    perf["pool-coder"]["by_slots"]["3"]["ewma_duration_s"],
                    places=1,
                )

                # MCP JSON-RPC tools/call benchmark_roles
                rpc_resp = mcp_mod.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {
                            "name": "benchmark_roles",
                            "arguments": {"roles": ["fast-coder"], "mode": "api", "seed_store": False, "wake": False},
                        },
                    },
                    cfg=cfg,
                )
                assert rpc_resp is not None
                self.assertFalse(rpc_resp["result"]["isError"])
                rpc_payload = json.loads(rpc_resp["result"]["content"][0]["text"])
                self.assertEqual(rpc_payload["total"], 1)
                self.assertFalse(rpc_payload["seeded"])
            finally:
                with mcp_mod._STORE_LOCK:
                    cached = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
                    if cached is not None:
                        cached.close()
                store.close()

    def test_worker_mode_benchmark_and_cli_version(self) -> None:
        script = REPO_ROOT / "bin" / "local-ai-benchmark"
        self.assertTrue(script.is_file())
        proc = subprocess.run(
            ["sh", str(script), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn(cfg_mod.__version__, proc.stdout + proc.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wbench.db"
            cfg = cfg_mod.parse_config_dict(
                {
                    "state_db": str(db_path),
                    "endpoints": {"ep": {"url": "http://127.0.0.1:8080", "api": "openai"}},
                    "roles": {"worker": {"endpoint": "ep", "model": "demo", "mode": "edit"}},
                },
                Path(tmp) / "cfg.json",
            )
            store = sessions_mod.SessionStore(db_path)
            orig_run = bench_mod.run_worker_backend
            seen_dirs: list[Path] = []

            def _fake_worker(**kwargs: object) -> dict[str, object]:
                cwd = kwargs["cwd"]
                assert isinstance(cwd, Path)
                seen_dirs.append(cwd)
                self.assertTrue((cwd / "sample.py").is_file())
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 1.25,
                    "metrics": {"turns": 1, "tool_calls": 1, "output_tokens": 125, "total_tokens": 200},
                    "output": "Summary of add_items",
                }

            bench_mod.run_worker_backend = _fake_worker  # type: ignore[assignment]
            try:
                ok, report = bench_mod.run_role_benchmark(
                    cfg,
                    store,
                    role_names=["worker"],
                    mode="worker",
                    wake=False,
                    seed_store=True,
                )
            finally:
                bench_mod.run_worker_backend = orig_run
                perf = store.get_role_perf_stats(["worker"])
                snap = store.snapshot()
                store.close()

            self.assertTrue(ok, msg=report)
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists())
            self.assertEqual(perf["worker"]["samples"], 1)
            self.assertAlmostEqual(perf["worker"]["ewma_tok_s"], 100.0, places=1)
            self.assertEqual(snap["recent"][0]["tool"], "benchmark_roles")
            self.assertEqual(snap["recent"][0]["project"], "benchmark")


if __name__ == "__main__":
    unittest.main()
