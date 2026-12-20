"""Tests for heterogeneous multi-role work-stealing waves, EFT admission gate, and intra-wave DAGs."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import local_ai_config as cfg_mod  # noqa: E402
import local_ai_mcp as mcp_mod  # noqa: E402
import local_ai_sessions as sessions_mod  # noqa: E402
import local_ai_wave as wave_mod  # noqa: E402


def _make_pool_cfg(db_path: Path) -> cfg_mod.OrchestratorConfig:
    raw = {
        "state_db": str(db_path),
        "default_backend": "opencode",
        "endpoints": {
            "fast-gpu": {
                "url": "http://127.0.0.1:8080",
                "api": "openai",
                "mutually_exclusive_models": True,
                "contention_factor": 0.0,
            },
            "multi-slot-host": {
                "url": "http://192.0.2.50:8080",
                "api": "openai",
                "mutually_exclusive_models": True,
                "contention_factor": 0.45,
            },
        },
        "roles": {
            "fast-coder": {
                "endpoint": "fast-gpu",
                "model": "coder-fast",
                "mode": "edit",
                "max_concurrency": 1,
            },
            "fast-alt": {
                "endpoint": "fast-gpu",
                "model": "coder-heavy",
                "mode": "edit",
                "max_concurrency": 1,
            },
            "pool-coder": {
                "endpoint": "multi-slot-host",
                "model": "coder-pool",
                "mode": "edit",
                "max_concurrency": 4,
            },
            "pool-coder-2": {
                "endpoint": "multi-slot-host",
                "model": "coder-pool",
                "mode": "edit",
                "max_concurrency": 2,
            },
            "pool-scout": {
                "endpoint": "multi-slot-host",
                "model": "coder-pool",
                "mode": "read-only",
                "max_concurrency": 2,
            },
        },
    }
    return cfg_mod.parse_config_dict(raw, db_path.parent / "config.json")


class PoolValidationAndTelemetryTests(unittest.TestCase):
    def test_pool_anti_thrash_and_mode_consistency_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "val.db"
            cfg = _make_pool_cfg(db_path)
            store = sessions_mod.SessionStore(db_path)
            try:
                # Different models on same mutually_exclusive_models=true endpoint rejected
                ok1, msg1 = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_names=["fast-coder", "fast-alt"],
                    tasks=[{"prompt": "hi"}],
                    wake=False,
                )
                self.assertFalse(ok1)
                self.assertIn("Anti-thrashing", msg1)

                # Mixing read-only and edit modes rejected
                ok2, msg2 = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_names=["fast-coder", "pool-scout"],
                    tasks=[{"prompt": "hi"}],
                    wake=False,
                )
                self.assertFalse(ok2)
                self.assertIn("Cannot mix role modes", msg2)
            finally:
                store.close()

    def test_ewma_role_perf_stats_and_active_slots_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "perf.db"
            # Seed a pre-active_slots DB to verify migration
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
            conn.commit()
            conn.close()

            cfg = _make_pool_cfg(db_path)
            fast_role, fast_ep, _ = cfg.get_role("fast-coder")
            pool_role, pool_ep, _ = cfg.get_role("pool-coder")
            assert fast_role and fast_ep and pool_role and pool_ep

            store = sessions_mod.SessionStore(db_path)
            try:
                # 1-slot fast runs: 10s with 1800 out tokens -> 180 tok/s
                for i in range(3):
                    sid, _ = store.register(
                        tool="run_parallel_workers",
                        role=fast_role,
                        endpoint=fast_ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt=f"fast-{i}",
                        effort="medium",
                        active_slots=1,
                    )
                    store.finish(
                        sid,
                        ok=True,
                        exit_code=0,
                        duration_s=10.0,
                        output="ok",
                        metrics={"output_tokens": 1800, "total_tokens": 2000},
                    )

                # 3-slot pool runs with contention=0.45 (scale = 1 + 0.45*2 = 1.9):
                # 38.0s -> 1-slot normalized 20.0s; 1900 out tokens -> 50 tok/s * 1.9 = 95.0 tok/s 1-slot eq.
                for i in range(2):
                    sid, _ = store.register(
                        tool="run_parallel_workers",
                        role=pool_role,
                        endpoint=pool_ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt=f"pool-{i}",
                        effort="medium",
                        active_slots=3,
                    )
                    store.finish(
                        sid,
                        ok=True,
                        exit_code=0,
                        duration_s=38.0,
                        output="ok",
                        metrics={"output_tokens": 1900, "total_tokens": 2500},
                    )

                stats = store.get_role_perf_stats(
                    ["fast-coder", "pool-coder", "pool-scout"],
                    contention_by_role={"fast-coder": 0.0, "pool-coder": 0.45, "pool-scout": 0.45},
                )
                self.assertEqual(stats["fast-coder"]["samples"], 3)
                self.assertAlmostEqual(stats["fast-coder"]["ewma_duration_s"], 10.0, places=1)
                self.assertAlmostEqual(stats["fast-coder"]["ewma_tok_s"], 180.0, places=1)

                self.assertEqual(stats["pool-coder"]["samples"], 2)
                self.assertAlmostEqual(stats["pool-coder"]["ewma_duration_s"], 20.0, places=1)
                self.assertAlmostEqual(stats["pool-coder"]["ewma_tok_s"], 95.0, places=1)

                self.assertEqual(stats["pool-scout"]["samples"], 0)
                self.assertIsNone(stats["pool-scout"]["ewma_duration_s"])

                # local_ai_status includes observed_perf
                ok_st, st_text = mcp_mod.tool_local_ai_status(cfg, {})
                self.assertTrue(ok_st)
                st_data = json.loads(st_text)
                self.assertEqual(st_data["roles"]["fast-coder"]["observed_perf"]["samples"], 3)
                self.assertAlmostEqual(st_data["roles"]["fast-coder"]["observed_perf"]["ewma_tok_s"], 180.0, places=1)
            finally:
                with mcp_mod._STORE_LOCK:
                    mcp_mod._STORES.pop(db_path.resolve(), None)
                    mcp_mod._STORES.pop(db_path, None)
                store.close()


class EftAdmissionAndWorkStealingTests(unittest.TestCase):
    def test_eft_admission_gate_reserves_tail_for_fast_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_pool_cfg(Path(tmp) / "eft.db")
            fast_r, fast_ep, _ = cfg.get_role("fast-coder")
            pool_r, pool_ep, _ = cfg.get_role("pool-coder")
            assert fast_r and fast_ep and pool_r and pool_ep

            role_entries_list = [
                {"role": fast_r, "endpoint": fast_ep, "concurrency": 1},
                {"role": pool_r, "endpoint": pool_ep, "concurrency": 4},
            ]
            role_entries = {e["role"].name: e for e in role_entries_list}
            estimator = wave_mod.RoleSpeedEstimator(
                role_entries_list,
                {
                    "fast-coder": {"samples": 5, "ewma_duration_s": 150.0, "ewma_tok_s": 188.0},
                    "pool-coder": {"samples": 5, "ewma_duration_s": 270.0, "ewma_tok_s": 90.0},
                },
            )
            now = 1000.0
            ready = [{"id": f"t{i}", "weight": "normal"} for i in range(1, 6)]
            active_by_role = {"fast-coder": 0, "pool-coder": 0}
            active_by_ep = {"fast-gpu": 0, "multi-slot-host": 0}
            running: list[dict[str, object]] = []

            # Deadlock guard: even slow slot admits if nothing is running
            self.assertTrue(
                wave_mod.should_admit_slot(
                    "pool-coder",
                    candidate_k=1,
                    next_task=ready[0],
                    ready_tasks=ready,
                    role_entries=role_entries,
                    active_by_role=active_by_role,
                    active_by_endpoint=active_by_ep,
                    running_tasks=running,
                    estimator=estimator,
                    now_mono=now,
                    any_running=False,
                )
            )

            # Fast slot takes Task 1 -> 4 ready tasks left
            self.assertTrue(
                wave_mod.should_admit_slot(
                    "fast-coder",
                    candidate_k=1,
                    next_task=ready[0],
                    ready_tasks=ready,
                    role_entries=role_entries,
                    active_by_role=active_by_role,
                    active_by_endpoint=active_by_ep,
                    running_tasks=running,
                    estimator=estimator,
                    now_mono=now,
                    any_running=False,
                )
            )
            ready.pop(0)
            active_by_role["fast-coder"] = 1
            active_by_ep["fast-gpu"] = 1
            running.append({"role_name": "fast-coder", "started_mono": now, "est_dur": 150.0})

            # Slow slot 1 (270s < 150 + 4*150 = 750s) -> admitted (3 ready left)
            self.assertTrue(
                wave_mod.should_admit_slot(
                    "pool-coder",
                    candidate_k=1,
                    next_task=ready[0],
                    ready_tasks=ready,
                    role_entries=role_entries,
                    active_by_role=active_by_role,
                    active_by_endpoint=active_by_ep,
                    running_tasks=running,
                    estimator=estimator,
                    now_mono=now,
                    any_running=True,
                )
            )
            ready.pop(0)
            active_by_role["pool-coder"] = 1
            active_by_ep["multi-slot-host"] = 1

            # Slow slot 2 (391.5s < 150 + 3*150 = 600s) -> admitted (2 ready left)
            self.assertTrue(
                wave_mod.should_admit_slot(
                    "pool-coder",
                    candidate_k=2,
                    next_task=ready[0],
                    ready_tasks=ready,
                    role_entries=role_entries,
                    active_by_role=active_by_role,
                    active_by_endpoint=active_by_ep,
                    running_tasks=running,
                    estimator=estimator,
                    now_mono=now,
                    any_running=True,
                )
            )
            ready.pop(0)
            active_by_role["pool-coder"] = 2
            active_by_ep["multi-slot-host"] = 2

            # Slow slot 3 (513.0s > 150 + 2*150 = 450s) -> backs off, reserving 2 tail tasks for fast-coder!
            adm3, dec3 = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=3,
                next_task=ready[0],
                ready_tasks=ready,
                role_entries=role_entries,
                active_by_role=active_by_role,
                active_by_endpoint=active_by_ep,
                running_tasks=running,
                estimator=estimator,
                now_mono=now,
                any_running=True,
            )
            self.assertFalse(adm3)
            self.assertEqual(dec3["reason"], "backed_off_eft")
            self.assertAlmostEqual(float(dec3["t_take_s"]), 513.0, places=1)
            self.assertAlmostEqual(float(dec3["t_leave_s"]), 450.0, places=1)
            self.assertEqual(dec3["faster_roles"], ["fast-coder"])
            self.assertFalse(
                wave_mod.should_admit_slot(
                    "pool-coder",
                    candidate_k=3,
                    next_task=ready[0],
                    ready_tasks=ready,
                    role_entries=role_entries,
                    active_by_role=active_by_role,
                    active_by_endpoint=active_by_ep,
                    running_tasks=running,
                    estimator=estimator,
                    now_mono=now,
                    any_running=True,
                )
            )

            # Cold-start estimator allows both endpoints immediately so both gather samples
            cold_est = wave_mod.RoleSpeedEstimator(role_entries_list, {})
            adm_cold, dec_cold = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=1,
                next_task=ready[0],
                ready_tasks=ready,
                role_entries=role_entries,
                active_by_role=active_by_role,
                active_by_endpoint=active_by_ep,
                running_tasks=running,
                estimator=cold_est,
                now_mono=now,
                any_running=True,
            )
            self.assertTrue(adm_cold)
            self.assertEqual(dec_cold["reason"], "cold_start")

    def test_empirical_per_slot_allocation_scenarios(self) -> None:
        """Verify 3-task & 4-task routing decisions from observed per-k curves."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "emp.db"
            cfg = _make_pool_cfg(db_path)
            fast_r, fast_ep, _ = cfg.get_role("fast-coder")
            pool_r, pool_ep, _ = cfg.get_role("pool-coder")
            assert fast_r and fast_ep and pool_r and pool_ep

            # Seed SQLite with empirical k=1 (200 tok/s) on fast-coder and
            # k=1 (140 tok/s -> 28.57s) + k=2 (100 tok/s -> 40.0s) on pool-coder.
            store = sessions_mod.SessionStore(db_path)
            try:
                sf, _ = store.register(
                    tool="benchmark_roles",
                    role=fast_r,
                    endpoint=fast_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="f1",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(sf, ok=True, exit_code=0, duration_s=20.0, output="ok", metrics={"output_tokens": 4000})

                sp1, _ = store.register(
                    tool="benchmark_roles",
                    role=pool_r,
                    endpoint=pool_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="p1",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(sp1, ok=True, exit_code=0, duration_s=28.57, output="ok", metrics={"output_tokens": 4000})

                sp2, _ = store.register(
                    tool="benchmark_roles",
                    role=pool_r,
                    endpoint=pool_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="p2",
                    effort="medium",
                    active_slots=2,
                )
                store.finish(sp2, ok=True, exit_code=0, duration_s=40.0, output="ok", metrics={"output_tokens": 4000})

                perf = store.get_role_perf_stats(
                    ["fast-coder", "pool-coder"],
                    contention_by_role={"fast-coder": 0.0, "pool-coder": 0.99},  # mismatch should NOT distort empirical buckets
                )
            finally:
                store.close()

            self.assertAlmostEqual(perf["pool-coder"]["by_slots"]["1"]["ewma_duration_s"], 28.57, places=1)
            self.assertAlmostEqual(perf["pool-coder"]["by_slots"]["2"]["ewma_duration_s"], 40.0, places=1)
            self.assertAlmostEqual(perf["pool-coder"]["by_slots"]["2"]["ewma_tok_s"], 100.0, places=1)
            self.assertAlmostEqual(perf["pool-coder"]["ewma_tok_s"], 140.0, places=1)

            entries = [
                {"role": fast_r, "endpoint": fast_ep, "concurrency": 1},
                {"role": pool_r, "endpoint": pool_ep, "concurrency": 2},
            ]
            role_map = {e["role"].name: e for e in entries}
            est = wave_mod.RoleSpeedEstimator(entries, perf)
            now = 5000.0

            # Scenario A (3 tasks, P(1)=28.57s, P(2)=40.0s, F(1)=20.0s):
            # 1) P slot 1 admits (makespan 40s vs holding F-only 60s)
            ready_2 = [{"id": "t2", "weight": "normal"}, {"id": "t3", "weight": "normal"}]
            running_f = [{"role_name": "fast-coder", "endpoint_name": "fast-gpu", "started_mono": now, "est_dur": 20.0}]
            adm_p1, dec_p1 = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=1,
                next_task=ready_2[0],
                ready_tasks=ready_2,
                role_entries=role_map,
                active_by_role={"fast-coder": 1, "pool-coder": 0},
                active_by_endpoint={"fast-gpu": 1, "multi-slot-host": 0},
                running_tasks=running_f,
                estimator=est,
                now_mono=now,
                any_running=True,
            )
            self.assertTrue(adm_p1, msg=dec_p1)
            self.assertEqual(dec_p1["t_take_s"], 40.0)
            self.assertEqual(dec_p1["t_leave_s"], 60.0)

            # 2) Last task (t3): P slot 2 (40.0s + slowing sibling to 40.0s) ties F taking t3 at 40.0s -> backs off!
            running_fp = [
                *running_f,
                {"role_name": "pool-coder", "endpoint_name": "multi-slot-host", "started_mono": now, "est_dur": 28.57},
            ]
            adm_p2_3t, dec_p2_3t = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=2,
                next_task={"id": "t3", "weight": "normal"},
                ready_tasks=[{"id": "t3", "weight": "normal"}],
                role_entries=role_map,
                active_by_role={"fast-coder": 1, "pool-coder": 1},
                active_by_endpoint={"fast-gpu": 1, "multi-slot-host": 1},
                running_tasks=running_fp,
                estimator=est,
                now_mono=now,
                any_running=True,
            )
            self.assertFalse(adm_p2_3t, msg=dec_p2_3t)
            self.assertEqual(dec_p2_3t["reason"], "backed_off_eft")
            self.assertAlmostEqual(float(dec_p2_3t["sibling_slowdown_ratio"]), 1.4, places=2)

            # Scenario B (4 tasks with same curve): P slot 2 IS admitted (40.0s vs 57.14s)
            ready_2_more = [{"id": "t3", "weight": "normal"}, {"id": "t4", "weight": "normal"}]
            adm_p2_4t, dec_p2_4t = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=2,
                next_task=ready_2_more[0],
                ready_tasks=ready_2_more,
                role_entries=role_map,
                active_by_role={"fast-coder": 1, "pool-coder": 1},
                active_by_endpoint={"fast-gpu": 1, "multi-slot-host": 1},
                running_tasks=running_fp,
                estimator=est,
                now_mono=now,
                any_running=True,
            )
            self.assertTrue(adm_p2_4t, msg=dec_p2_4t)
            self.assertAlmostEqual(float(dec_p2_4t["t_take_s"]), 40.0, places=1)
            self.assertAlmostEqual(float(dec_p2_4t["t_leave_s"]), 57.14, places=1)

            # Scenario C (3 tasks when P(2)=38.0s / ~105 tok/s): P slot 2 IS admitted up front (38s < 40s)
            est_fast2 = wave_mod.RoleSpeedEstimator(
                entries,
                {
                    "fast-coder": perf["fast-coder"],
                    "pool-coder": {
                        "samples": 2,
                        "ewma_duration_s": 28.57,
                        "ewma_tok_s": 140.0,
                        "by_slots": {
                            "1": {"samples": 1, "ewma_duration_s": 28.57, "ewma_tok_s": 140.0},
                            "2": {"samples": 1, "ewma_duration_s": 38.0, "ewma_tok_s": 105.3},
                        },
                    },
                },
            )
            adm_c, dec_c = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=2,
                next_task={"id": "t3", "weight": "normal"},
                ready_tasks=[{"id": "t3", "weight": "normal"}],
                role_entries=role_map,
                active_by_role={"fast-coder": 1, "pool-coder": 1},
                active_by_endpoint={"fast-gpu": 1, "multi-slot-host": 1},
                running_tasks=running_fp,
                estimator=est_fast2,
                now_mono=now,
                any_running=True,
            )
            self.assertTrue(adm_c, msg=dec_c)
            self.assertEqual(dec_c["t_take_s"], 38.0)

            # Scenario D (3 tasks when P(1)=67s / ~60 tok/s): P slot 1 backs off, queuing all 3 on fast-coder (60s < 67s)
            est_slow1 = wave_mod.RoleSpeedEstimator(
                entries,
                {
                    "fast-coder": perf["fast-coder"],
                    "pool-coder": {
                        "samples": 1,
                        "ewma_duration_s": 67.0,
                        "ewma_tok_s": 60.0,
                        "by_slots": {"1": {"samples": 1, "ewma_duration_s": 67.0, "ewma_tok_s": 60.0}},
                    },
                },
            )
            adm_d, dec_d = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=1,
                next_task=ready_2[0],
                ready_tasks=ready_2,
                role_entries=role_map,
                active_by_role={"fast-coder": 1, "pool-coder": 0},
                active_by_endpoint={"fast-gpu": 1, "multi-slot-host": 0},
                running_tasks=running_f,
                estimator=est_slow1,
                now_mono=now,
                any_running=True,
            )
            self.assertFalse(adm_d, msg=dec_d)
            self.assertEqual(dec_d["t_leave_s"], 60.0)
            self.assertEqual(dec_d["t_take_s"], 67.0)

    def test_solo_host_negative_scaling_knee_caps_concurrency(self) -> None:
        """Solo multi-slot host admits k=2 (200 agg tok/s) and backs off k=3 (150 agg tok/s)."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_pool_cfg(Path(tmp) / "knee.db")
            pool_r, pool_ep, _ = cfg.get_role("pool-coder")
            assert pool_r and pool_ep
            entries = [{"role": pool_r, "endpoint": pool_ep, "concurrency": 4}]
            role_map = {"pool-coder": entries[0]}
            est = wave_mod.RoleSpeedEstimator(
                entries,
                {
                    "pool-coder": {
                        "samples": 3,
                        "ewma_duration_s": 40.0,
                        "ewma_tok_s": 100.0,
                        "by_slots": {
                            "1": {"samples": 1, "ewma_duration_s": 40.0, "ewma_tok_s": 100.0},
                            "2": {"samples": 1, "ewma_duration_s": 40.0, "ewma_tok_s": 100.0},
                            "3": {"samples": 1, "ewma_duration_s": 80.0, "ewma_tok_s": 50.0},
                        },
                    }
                },
            )
            now = 2000.0
            ready = [{"id": f"t{i}", "weight": "normal"} for i in range(2, 11)]

            # k=2 improves makespan from 400s to 200s -> admitted
            adm2, dec2 = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=2,
                next_task=ready[0],
                ready_tasks=ready,
                role_entries=role_map,
                active_by_role={"pool-coder": 1},
                active_by_endpoint={"multi-slot-host": 1},
                running_tasks=[{"role_name": "pool-coder", "endpoint_name": "multi-slot-host", "started_mono": now, "est_dur": 40.0}],
                estimator=est,
                now_mono=now,
                any_running=True,
            )
            self.assertTrue(adm2, msg=dec2)
            self.assertEqual(dec2["t_take_s"], 200.0)
            self.assertEqual(dec2["t_leave_s"], 400.0)

            # k=3 causes 2x sibling slowdown (40s -> 80s), lengthening makespan (320s > 200s) -> backs off!
            adm3, dec3 = wave_mod.evaluate_slot_admission(
                "pool-coder",
                candidate_k=3,
                next_task=ready[1],
                ready_tasks=ready[1:],
                role_entries=role_map,
                active_by_role={"pool-coder": 2},
                active_by_endpoint={"multi-slot-host": 2},
                running_tasks=[
                    {"role_name": "pool-coder", "endpoint_name": "multi-slot-host", "started_mono": now, "est_dur": 40.0},
                    {"role_name": "pool-coder", "endpoint_name": "multi-slot-host", "started_mono": now, "est_dur": 40.0},
                ],
                estimator=est,
                now_mono=now,
                any_running=True,
            )
            self.assertFalse(adm3, msg=dec3)
            self.assertEqual(dec3["reason"], "backed_off_eft")
            self.assertEqual(dec3["sibling_slowdown_ratio"], 2.0)
            self.assertEqual(dec3["t_leave_s"], 200.0)
            self.assertEqual(dec3["t_take_s"], 320.0)

    def test_heterogeneous_work_stealing_overlap_and_lpt_ordering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "steal.db"
            cfg = _make_pool_cfg(db_path)
            fast_r, fast_ep, _ = cfg.get_role("fast-coder")
            pool_r, pool_ep, _ = cfg.get_role("pool-coder")
            assert fast_r and fast_ep and pool_r and pool_ep

            store = sessions_mod.SessionStore(db_path)
            # Seed speed stats: fast-coder ~0.55s, pool-coder ~1.4s (so EFT allows overlap on 6 tasks)
            for _ in range(3):
                s_f, _ = store.register(
                    tool="run_worker",
                    role=fast_r,
                    endpoint=fast_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="seed-f",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(s_f, ok=True, exit_code=0, duration_s=0.6, output="ok", metrics={"output_tokens": 120})
                s_p, _ = store.register(
                    tool="run_worker",
                    role=pool_r,
                    endpoint=pool_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="seed-p",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(s_p, ok=True, exit_code=0, duration_s=1.4, output="ok", metrics={"output_tokens": 80})

            events_lock = threading.Lock()
            timeline: list[tuple[str, str, float, float]] = []
            orig_run = wave_mod.run_worker_backend

            def _fake_backend(**kwargs: object) -> dict[str, object]:
                role_obj = kwargs["role"]
                assert isinstance(role_obj, cfg_mod.RoleConfig)
                prompt = str(kwargs["prompt"])
                delay = 0.04 if role_obj.name == "fast-coder" else 0.28
                t0 = time.monotonic()
                time.sleep(delay)
                t1 = time.monotonic()
                with events_lock:
                    timeline.append((role_obj.name, prompt, t0, t1))
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": delay,
                    "metrics": {"turns": 1, "tool_calls": 1, "output_tokens": 60, "total_tokens": 100},
                    "output": f"ran on {role_obj.name}",
                }

            wave_mod.run_worker_backend = _fake_backend  # type: ignore[assignment]
            try:
                tasks = [
                    {"id": "light-1", "prompt": "light-1", "cwd": tmp, "weight": "light"},
                    {"id": "norm-1", "prompt": "norm-1", "cwd": tmp, "weight": "normal"},
                    {"id": "heavy-1", "prompt": "heavy-1", "cwd": tmp, "weight": "heavy"},
                    {"id": "norm-2", "prompt": "norm-2", "cwd": tmp, "weight": "normal"},
                    {"id": "norm-3", "prompt": "norm-3", "cwd": tmp, "weight": "normal"},
                    {"id": "norm-4", "prompt": "norm-4", "cwd": tmp, "weight": "normal"},
                ]
                ok, report = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_names=["fast-coder", "pool-coder"],
                    role_concurrency={"pool-coder": 2},
                    tasks=tasks,
                    wake=False,
                )
            finally:
                wave_mod.run_worker_backend = orig_run
                store.close()

            self.assertTrue(ok, msg=report)
            self.assertIn("Heterogeneous parallel wave completed: 6/6 succeeded", report)

            fast_runs = [e for e in timeline if e[0] == "fast-coder"]
            pool_runs = [e for e in timeline if e[0] == "pool-coder"]
            self.assertGreater(len(fast_runs), len(pool_runs))
            # LPT: heavy-1 is dispatched first onto fastest slot (fast-coder)
            self.assertEqual(fast_runs[0][1], "heavy-1")
            # True wall-clock overlap between fast-coder and pool-coder
            overlap = any(
                f_t0 < p_t1 and p_t0 < f_t1
                for _, _, f_t0, f_t1 in fast_runs
                for _, _, p_t0, p_t1 in pool_runs
            )
            self.assertTrue(overlap, msg=f"Expected endpoint overlap in timeline: {timeline}")


class DagAndResilienceTests(unittest.TestCase):
    def test_dag_validation_ordering_and_failure_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dag.db"
            cfg = _make_pool_cfg(db_path)
            store = sessions_mod.SessionStore(db_path)
            try:
                # Cycle rejected
                ok_cyc, msg_cyc = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_name="fast-coder",
                    tasks=[
                        {"id": "a", "prompt": "A", "depends_on": ["b"]},
                        {"id": "b", "prompt": "B", "depends_on": ["a"]},
                    ],
                    wake=False,
                )
                self.assertFalse(ok_cyc)
                self.assertIn("Cycle", msg_cyc)

                # Unknown dep rejected
                ok_unk, msg_unk = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_name="fast-coder",
                    tasks=[{"id": "a", "prompt": "A", "depends_on": ["missing"]}],
                    wake=False,
                )
                self.assertFalse(ok_unk)
                self.assertIn("unknown task id", msg_unk)

                # Run DAG where a -> b -> c, and independent x succeeds while a fails -> b and c skipped
                ran_ids: list[str] = []
                orig_run = wave_mod.run_worker_backend

                def _fake_dag_run(**kwargs: object) -> dict[str, object]:
                    p = str(kwargs["prompt"])
                    ran_ids.append(p)
                    if p == "fail-a":
                        return {
                            "ok": False,
                            "exit_code": 1,
                            "duration_s": 0.05,
                            "metrics": None,
                            "output": "boom",
                        }
                    time.sleep(0.03)
                    return {
                        "ok": True,
                        "exit_code": 0,
                        "duration_s": 0.03,
                        "metrics": {"turns": 1, "tool_calls": 0, "total_tokens": 10},
                        "output": f"ok:{p}",
                    }

                wave_mod.run_worker_backend = _fake_dag_run  # type: ignore[assignment]
                try:
                    ok_dag, rep_dag = wave_mod.execute_parallel_wave(
                        cfg,
                        store,
                        role_names=["fast-coder", "pool-coder"],
                        tasks=[
                            {"id": "a", "prompt": "fail-a", "cwd": tmp},
                            {"id": "b", "prompt": "step-b", "cwd": tmp, "depends_on": ["a"]},
                            {"id": "c", "prompt": "step-c", "cwd": tmp, "depends_on": ["b"]},
                            {"id": "x", "prompt": "ok-x", "cwd": tmp},
                            {"id": "y", "prompt": "ok-y", "cwd": tmp, "depends_on": ["x"]},
                        ],
                        wake=False,
                    )
                finally:
                    wave_mod.run_worker_backend = orig_run

                self.assertTrue(ok_dag)  # x and y succeeded (2/5)
                self.assertIn("ok-x", ran_ids)
                self.assertIn("ok-y", ran_ids)
                self.assertLess(ran_ids.index("ok-x"), ran_ids.index("ok-y"))
                self.assertNotIn("step-b", ran_ids)
                self.assertNotIn("step-c", ran_ids)
                self.assertIn("2/5 succeeded", rep_dag)
                self.assertIn("Skipped because prerequisite", rep_dag)
            finally:
                store.close()

    def test_partial_preflight_failure_continues_on_healthy_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "partial.db"
            cfg = _make_pool_cfg(db_path)
            store = sessions_mod.SessionStore(db_path)

            orig_prewarm = wave_mod.prewarm_model
            orig_run = wave_mod.run_worker_backend

            def _fake_prewarm(ep: cfg_mod.EndpointConfig, model: str, timeout: int) -> tuple[bool, str]:
                if ep.name == "multi-slot-host":
                    return False, "host unreachable"
                return True, "ready"

            def _fake_run(**kwargs: object) -> dict[str, object]:
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.05,
                    "metrics": {"turns": 1, "tool_calls": 0, "total_tokens": 20},
                    "output": "ran on healthy fast-coder",
                }

            wave_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            wave_mod.run_worker_backend = _fake_run  # type: ignore[assignment]
            try:
                ok, report = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_names=["fast-coder", "pool-coder"],
                    tasks=[{"id": "t1", "prompt": "do work", "cwd": tmp}],
                    wake=False,
                )
            finally:
                wave_mod.prewarm_model = orig_prewarm
                wave_mod.run_worker_backend = orig_run
                store.close()

            self.assertTrue(ok)
            self.assertIn("Warning: skipping unavailable target multi-slot-host/coder-pool", report)
            self.assertIn("role=fast-coder", report)

    def test_mcp_schema_and_cli_multi_role_wave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "mcp_wave.db"
            cfg = _make_pool_cfg(db_path)
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "state_db": str(db_path),
                        "endpoints": {
                            "fast-gpu": {"url": "http://127.0.0.1:8080", "api": "openai"},
                            "multi-slot-host": {"url": "http://192.0.2.50:8080", "api": "openai"},
                        },
                        "roles": {
                            "fast-coder": {"endpoint": "fast-gpu", "model": "m1", "mode": "edit", "max_concurrency": 1},
                            "pool-coder": {"endpoint": "multi-slot-host", "model": "m2", "mode": "edit", "max_concurrency": 3},
                        },
                    }
                ),
                encoding="utf-8",
            )

            tools = mcp_mod.build_tools_schema(cfg)
            rp = next(t for t in tools if t["name"] == "run_parallel_workers")
            props = rp["inputSchema"]["properties"]
            self.assertIn("roles", props)
            self.assertIn("role_concurrency", props)
            self.assertIn("weight", props["tasks"]["items"]["properties"])
            self.assertIn("depends_on", props["tasks"]["items"]["properties"])

            tasks_file = Path(tmp) / "tasks.json"
            tasks_file.write_text(
                json.dumps([{"id": "t1", "prompt": "hi", "cwd": tmp, "weight": "heavy"}]),
                encoding="utf-8",
            )

            orig_run = wave_mod.run_worker_backend
            wave_mod.run_worker_backend = lambda **kwargs: {  # type: ignore[assignment]
                "ok": True,
                "exit_code": 0,
                "duration_s": 0.05,
                "metrics": None,
                "output": "ok",
            }
            try:
                rc = wave_mod.main(
                    ["--config", str(cfg_path), "--tasks-file", str(tasks_file), "--no-wake", "fast-coder,pool-coder:2"]
                )
            finally:
                wave_mod.run_worker_backend = orig_run
                with mcp_mod._STORE_LOCK:
                    cached = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
                    if cached is not None:
                        cached.close()

            self.assertEqual(rc, 0)

    def test_wave_queue_live_snapshot_and_eft_backoff_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wq.db"
            cfg = _make_pool_cfg(db_path)
            fast_r, fast_ep, _ = cfg.get_role("fast-coder")
            pool_r, pool_ep, _ = cfg.get_role("pool-coder")
            assert fast_r and fast_ep and pool_r and pool_ep

            store = sessions_mod.SessionStore(db_path)
            # Seed speeds matching EFT tail-reservation so pool-coder backs off on slot 2
            for _ in range(3):
                s_f, _ = store.register(
                    tool="run_worker",
                    role=fast_r,
                    endpoint=fast_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="seed-f",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(s_f, ok=True, exit_code=0, duration_s=10.0, output="ok", metrics={"output_tokens": 1800})
                s_p, _ = store.register(
                    tool="run_worker",
                    role=pool_r,
                    endpoint=pool_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="seed-p",
                    effort="medium",
                    active_slots=1,
                )
                store.finish(s_p, ok=True, exit_code=0, duration_s=28.0, output="ok", metrics={"output_tokens": 1400})

            observed_running: list[dict[str, object]] = []
            orig_run = wave_mod.run_worker_backend

            def _snap_run(**kwargs: object) -> dict[str, object]:
                time.sleep(0.08)
                with events_guard:
                    snap = store.list_wave_queues()
                    if snap and not observed_running:
                        observed_running.append(snap[0])
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.08,
                    "metrics": {"turns": 1, "tool_calls": 0, "output_tokens": 50, "total_tokens": 80},
                    "output": "ok",
                }

            events_guard = threading.Lock()
            wave_mod.run_worker_backend = _snap_run  # type: ignore[assignment]
            try:
                tasks = [
                    {"id": "t1", "prompt": "step one", "cwd": tmp, "weight": "heavy"},
                    {"id": "t2", "prompt": "step two", "cwd": tmp, "weight": "normal"},
                    {"id": "t3", "prompt": "step three", "cwd": tmp, "weight": "normal"},
                    {"id": "t4", "prompt": "blocked step", "cwd": tmp, "depends_on": ["t1"]},
                ]
                ok, report = wave_mod.execute_parallel_wave(
                    cfg,
                    store,
                    role_names=["fast-coder", "pool-coder"],
                    role_concurrency={"pool-coder": 3},
                    tasks=tasks,
                    wake=False,
                )
            finally:
                wave_mod.run_worker_backend = orig_run
                final_queues = store.list_wave_queues()
                store.close()

            self.assertTrue(ok, msg=report)
            self.assertTrue(observed_running, "Expected live running wave queue snapshot")
            live_q = observed_running[0]
            self.assertEqual(live_q["status"], "running")
            self.assertGreaterEqual(len(live_q["in_flight"]), 1)
            self.assertTrue(
                any(t["id"] == "t4" for t in live_q["waiting_deps"]),
                msg=f"Expected blocked t4 in waiting_deps: {live_q}",
            )
            decisions = live_q.get("eft_decisions") or []
            self.assertTrue(
                any(d.get("role") == "pool-coder" and d.get("reason") == "backed_off_eft" for d in decisions),
                msg=f"Expected EFT backoff decision recorded: {decisions}",
            )

            self.assertEqual(len(final_queues), 1)
            fin_q = final_queues[0]
            self.assertEqual(fin_q["status"], "finished")
            self.assertEqual(fin_q["counts"]["completed"], 4)
            self.assertEqual(fin_q["counts"]["ready"], 0)
            self.assertEqual(fin_q["counts"]["waiting_deps"], 0)


if __name__ == "__main__":
    unittest.main()
