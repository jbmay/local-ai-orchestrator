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
        self._stop_event = threading.Event()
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
                        outer._stop_event.wait(outer.fast_delay)
                        comp_tok = 300
                    else:
                        # Simulate contention slowdown when concurrent slots hit slow-model
                        outer._stop_event.wait(outer.slow_delay * (1.0 + 0.5 * (cur - 1)))
                        comp_tok = 160
                finally:
                    with outer._lock:
                        outer._in_flight[model] = max(0, outer._in_flight.get(model, 1) - 1)

                if outer._stop_event.is_set():
                    return
                resp = {
                    "id": "cmpl-bench",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "def parse(): pass"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": comp_tok, "total_tokens": 50 + comp_tok},
                }
                encoded = json.dumps(resp).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self) -> _MockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop_event.set()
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

    def test_api_benchmark_cancellation_aborts_inflight_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _MockOpenAIServer(fast_delay=4.0, slow_delay=4.0) as srv:
            db_path = Path(tmp) / "bench-cancel.db"
            cfg = cfg_mod.parse_config_dict(
                {
                    "state_db": str(db_path),
                    "endpoints": {"ep-fast": {"url": srv.url, "api": "openai"}},
                    "roles": {"fast-coder": {"endpoint": "ep-fast", "model": "fast-model", "mode": "edit"}},
                },
                Path(tmp) / "cfg.json",
            )
            store = sessions_mod.SessionStore(db_path)
            cancel_ev = threading.Event()
            holder: dict[str, object] = {}

            def _run() -> None:
                holder["out"] = bench_mod.run_role_benchmark(
                    cfg,
                    store,
                    role_names=["fast-coder"],
                    mode="api",
                    samples=1,
                    wake=False,
                    seed_store=True,
                    cancel_event=cancel_ev,
                )

            th = threading.Thread(target=_run, daemon=True)
            t0 = time.monotonic()
            th.start()
            try:
                time.sleep(0.15)
                cancel_ev.set()
                th.join(timeout=2.0)
                elapsed = time.monotonic() - t0
                self.assertFalse(th.is_alive(), "Expected in-flight benchmark HTTP probe to abort promptly")
                self.assertLess(elapsed, 2.0)
                ok, report = holder["out"]  # type: ignore[misc]
                self.assertFalse(ok)
                self.assertTrue(report["cancelled"])
                self.assertEqual(report["succeeded"], 0)
                self.assertTrue(report["results"][0]["cancelled"])
                self.assertEqual(store.snapshot()["recent"], [])
                self.assertIn("cancelled:", bench_mod.format_benchmark_summary(report))
                self.assertIn("CANCELLED", bench_mod.format_benchmark_summary(report))
            finally:
                store.close()

    def test_streaming_context_sweep_prefill_decode_and_window_skip(self) -> None:
        prompts_seen: list[str] = []
        prompts_lock = threading.Lock()

        class SseHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                body = json.dumps({"data": [{"id": "sse-model"}, {"id": "timings-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                raw_len = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(raw_len).decode("utf-8")) if raw_len else {}
                model = str(payload.get("model") or "sse-model")
                msgs = payload.get("messages") or []
                prompt_text = str(msgs[-1].get("content") or "") if msgs else ""
                with prompts_lock:
                    prompts_seen.append(prompt_text)

                approx_prompt_tok = max(32, len(prompt_text) // 4)
                chunks = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "def "}}]},
                    {"choices": [{"index": 0, "delta": {"content": "semver(): "}}]},
                    {
                        "choices": [{"index": 0, "delta": {"content": "return True"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": approx_prompt_tok, "completion_tokens": 90, "total_tokens": approx_prompt_tok + 90},
                    },
                ]
                if model == "timings-model":
                    chunks[-1]["timings"] = {
                        "prompt_n": approx_prompt_tok,
                        "prompt_ms": 200.0,
                        "prompt_per_second": float(approx_prompt_tok) / 0.2,
                        "predicted_n": 90,
                        "predicted_ms": 450.0,
                        "predicted_per_second": 200.0,
                    }

                sse_parts = [("data: " + json.dumps(c) + "\n\n").encode("utf-8") for c in chunks]
                sse_parts.append(b"data: [DONE]\n\n")
                total_len = sum(len(p) for p in sse_parts)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(total_len))
                self.end_headers()
                time.sleep(0.05)  # simulated prefill / TTFT
                self.wfile.write(sse_parts[0])
                self.wfile.flush()
                time.sleep(0.05)  # simulated decode duration
                for part in sse_parts[1:]:
                    self.wfile.write(part)
                    self.wfile.flush()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SseHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "ctx-bench.db"
                cfg = cfg_mod.parse_config_dict(
                    {
                        "state_db": str(db_path),
                        "endpoints": {
                            "ep-sse": {"url": f"http://127.0.0.1:{port}", "api": "openai"},
                            "ep-tim": {"url": f"http://127.0.0.1:{port}", "api": "openai"},
                        },
                        "roles": {
                            "sse-role": {
                                "endpoint": "ep-sse",
                                "model": "sse-model",
                                "mode": "edit",
                                "max_concurrency": 2,
                                "context_window": 16384,
                            },
                            "timings-role": {
                                "endpoint": "ep-tim",
                                "model": "timings-model",
                                "mode": "edit",
                                "max_concurrency": 1,
                                "context_window": 65536,
                            },
                        },
                    },
                    Path(tmp) / "cfg.json",
                )
                store = sessions_mod.SessionStore(db_path)
                progress_snaps: list[dict[str, object]] = []
                try:
                    ok, report = bench_mod.run_role_benchmark(
                        cfg,
                        store,
                        mode="api",
                        samples=1,
                        max_tokens=128,
                        test_concurrency=True,
                        wake=False,
                        seed_store=True,
                        context_sizes=[0, 2048, 16384, 65536],
                        cache_bust=True,
                        on_progress=progress_snaps.append,
                    )
                    self.assertTrue(ok, msg=report)
                    self.assertEqual(report["context_sizes"], [0, 2048, 16384, 65536])
                    self.assertTrue(len(progress_snaps) >= 2)
                    by_role = {r["role"]: r for r in report["results"]}

                    # sse-role has context_window=16384 -> 0, 2048, and 16384 (clamped) run (k=1, k=2); 65536 skipped
                    sse_res = by_role["sse-role"]
                    self.assertTrue(sse_res["ok"])
                    self.assertIsNotNone(sse_res["measured_prefill_tok_s"])
                    self.assertGreater(sse_res["measured_prefill_tok_s"], 0)
                    self.assertIsNotNone(sse_res["measured_ttft_s"])
                    self.assertGreater(sse_res["measured_ttft_s"], 0.02)
                    sse_curve = sse_res["context_curve"]
                    self.assertEqual(len(sse_curve), 7)  # 0(k1,k2), 2048(k1,k2), 16384(k1,k2), 65536(skipped)
                    boundary_pt = next(
                        pt for pt in sse_curve if pt["target_context_tokens"] == 16384 and pt["slots"] == 1
                    )
                    self.assertFalse(boundary_pt["skipped"])
                    self.assertTrue(boundary_pt["ok"])
                    self.assertLess(boundary_pt["prompt_tokens"], 16384 - 128)
                    self.assertTrue(sse_curve[-1]["skipped"])
                    self.assertEqual(sse_curve[-1]["target_context_tokens"], 65536)

                    # timings-role uses llama.cpp timings values
                    tim_res = by_role["timings-role"]
                    self.assertAlmostEqual(tim_res["measured_tok_s"], 200.0, places=1)
                    self.assertGreater(tim_res["measured_prefill_tok_s"], 0)

                    # Verify cache busting produced distinct prompts and 2k prompt was substantial
                    self.assertEqual(len(prompts_seen), len(set(prompts_seen)))
                    self.assertTrue(any(len(p) > 6000 for p in prompts_seen))

                    # Verify seeded SQLite session metrics record prefill & decode rates
                    recent = store.snapshot()["recent"]
                    self.assertTrue(any((s.get("metrics") or {}).get("benchmark_context_tokens") == 2048 for s in recent))
                    row_2k = next(s for s in recent if (s.get("metrics") or {}).get("benchmark_context_tokens") == 2048)
                    self.assertGreater((row_2k["metrics"] or {}).get("prefill_tok_s", 0), 0)
                    self.assertGreater((row_2k["metrics"] or {}).get("decode_tok_s", 0), 0)

                    # Verify summary formatting displays context matrix
                    summary = bench_mod.format_benchmark_summary(report)
                    self.assertIn("matrix=[", summary)
                    self.assertIn("skipped", summary)

                    # Verify MCP tool handles context_sizes cleanly
                    rpc = mcp_mod.handle_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 101,
                            "method": "tools/call",
                            "params": {
                                "name": "benchmark_roles",
                                "arguments": {
                                    "roles": ["timings-role"],
                                    "context_sizes": [0, 1024],
                                    "cache_bust": True,
                                    "seed_store": False,
                                    "wake": False,
                                },
                            },
                        },
                        cfg=cfg,
                    )
                    assert rpc is not None
                    self.assertFalse(rpc["result"]["isError"])
                    rpc_body = json.loads(rpc["result"]["content"][0]["text"])
                    self.assertEqual(rpc_body["context_sizes"], [0, 1024])
                finally:
                    with mcp_mod._STORE_LOCK:
                        cached = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
                        if cached is not None:
                            cached.close()
                    store.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)

    def test_role_perf_baselines_survive_session_pruning_and_preserve_real_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _MockOpenAIServer(fast_delay=0.02, slow_delay=0.02) as srv:
            db_path = Path(tmp) / "prune-survive.db"
            cfg = cfg_mod.parse_config_dict(
                {
                    "state_db": str(db_path),
                    "endpoints": {"ep": {"url": srv.url, "api": "openai"}},
                    "roles": {
                        "role-a": {"endpoint": "ep", "model": "fast-model", "mode": "edit", "max_concurrency": 1},
                        "role-b": {"endpoint": "ep", "model": "fast-model", "mode": "edit", "max_concurrency": 1},
                        "role-c": {"endpoint": "ep", "model": "slow-model", "mode": "edit", "max_concurrency": 1},
                        "role-d": {"endpoint": "ep", "model": "slow-model", "mode": "edit", "max_concurrency": 1},
                    },
                },
                Path(tmp) / "cfg.json",
            )
            store = sessions_mod.SessionStore(db_path, max_finished_rows=10)
            try:
                role_a, ep, _ = cfg.get_role("role-a")
                assert role_a is not None and ep is not None
                real_ids: list[str] = []
                for idx in range(5):
                    sid, _ = store.register(
                        tool="run_worker",
                        role=role_a,
                        endpoint=ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt=f"Real coding task {idx}",
                        effort="medium",
                    )
                    store.finish(
                        sid,
                        ok=True,
                        exit_code=0,
                        duration_s=12.0,
                        output=f"Done {idx}",
                        metrics={"output_tokens": 1200, "total_tokens": 1600},
                    )
                    real_ids.append(sid)

                # 4 roles x 3 context sizes = 12 benchmark rows (> max_finished_rows=10).
                ok, report = bench_mod.run_role_benchmark(
                    cfg,
                    store,
                    mode="api",
                    samples=1,
                    context_sizes=[0, 512, 1024],
                    test_concurrency=False,
                    wake=False,
                    seed_store=True,
                )
                self.assertTrue(ok, msg=report)

                # Real sessions must NOT be evicted by benchmark spam, while benchmark cards cap at 10.
                recent = store.snapshot(recent_limit=50)["recent"]
                recent_ids = {s["session_id"] for s in recent}
                bench_cards = [s for s in recent if s["tool"] == "benchmark_roles"]
                self.assertLessEqual(len(bench_cards), 10)
                for rid in real_ids:
                    self.assertIn(rid, recent_ids)

                # All 4 roles must retain non-cold-start EFT stats & all 12 durable baselines.
                stats = store.get_role_perf_stats(["role-a", "role-b", "role-c", "role-d"])
                for rname in ("role-a", "role-b", "role-c", "role-d"):
                    self.assertGreater(stats[rname]["samples"], 0, msg=f"{rname} reverted to cold-start")
                    self.assertIsNotNone(stats[rname]["ewma_duration_s"])
                    self.assertIsNotNone(stats[rname]["ewma_tok_s"])
                    self.assertIn("1", stats[rname]["by_slots"])

                # 3 context baselines + 5 real sessions for role-a must NOT double-count benchmark cards.
                self.assertEqual(stats["role-a"]["samples"], 3 + 5)
                self.assertEqual(stats["role-b"]["samples"], 3)
                self.assertEqual(len(store.list_role_benchmarks()), 12)
            finally:
                store.close()

    def test_large_context_normalization_labels_and_suffix_parsing(self) -> None:
        self.assertEqual(
            bench_mod._normalize_context_sizes([256000, 512000, 900000, 1048576]),
            [256000, 512000, 900000, 1048576],
        )
        self.assertEqual(bench_mod._format_ctx_label(0), "short")
        self.assertEqual(bench_mod._format_ctx_label(256000), "256k")
        self.assertEqual(bench_mod._format_ctx_label(262144), "256k")
        self.assertEqual(bench_mod._format_ctx_label(512000), "512k")
        self.assertEqual(bench_mod._format_ctx_label(524288), "512k")
        self.assertEqual(bench_mod._format_ctx_label(900000), "900k")
        self.assertEqual(bench_mod._format_ctx_label(1048576), "1M")
        self.assertEqual(bench_mod._parse_context_token_str("512k"), 524288)
        self.assertEqual(bench_mod._parse_context_token_str("1m"), 1048576)
        self.assertEqual(bench_mod._parse_context_token_str("900000"), 900000)


if __name__ == "__main__":
    unittest.main()
