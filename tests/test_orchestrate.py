"""Tests for dynamic async local orchestrator, parallel wave CLI, and policy guardrails."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import local_ai_config as cfg_mod  # noqa: E402
import local_ai_mcp as mcp_mod  # noqa: E402
import local_ai_orchestrate as orch_mod  # noqa: E402
import local_ai_runner as runner_mod  # noqa: E402
import local_ai_sessions as sessions_mod  # noqa: E402
import local_ai_wave as wave_mod  # noqa: E402
import local_ai_worker as worker_mod  # noqa: E402


def _make_multi_host_raw(db_path: Path | None = None) -> dict[str, object]:
    data: dict[str, object] = {
        "default_backend": "opencode",
        "endpoints": {
            "primary": {
                "url": "http://127.0.0.1:8080",
                "api": "openai",
                "mutually_exclusive_models": True,
            },
            "gpu-box": {
                "url": "http://192.0.2.50:8080",
                "api": "openai",
                "mutually_exclusive_models": True,
            },
        },
        "roles": {
            "fast-primary": {
                "endpoint": "primary",
                "model": "fast-model",
                "mode": "edit",
                "max_concurrency": 6,
            },
            "single-primary": {
                "endpoint": "primary",
                "model": "fast-model",
                "mode": "read-only",
                "max_concurrency": 1,
            },
            "other-primary": {
                "endpoint": "primary",
                "model": "heavy-model",
                "mode": "edit",
                "max_concurrency": 2,
            },
            "gpu-coder": {
                "endpoint": "gpu-box",
                "model": "coder-model",
                "mode": "edit",
                "max_concurrency": 2,
            },
        },
    }
    if db_path is not None:
        data["state_db"] = str(db_path)
    return data


class _EnvPatch:
    def __init__(self, updates: dict[str, str | None]) -> None:
        self._updates = updates
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> _EnvPatch:
        for k, v in self._updates.items():
            self._saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *args: object) -> None:
        for k, prev in self._saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class OrchestrationPlanAndPolicyTests(unittest.TestCase):
    def test_resolve_orchestration_plan_slot_caps_and_antithrash(self) -> None:
        cfg = cfg_mod.parse_config_dict(_make_multi_host_raw(), Path("/tmp/cfg.json"))

        # Shared (endpoint, model) subtracts 1 slot automatically (6 -> 5, 1 -> 1); cross-endpoint keeps full concurrency.
        plan, err = cfg_mod.resolve_orchestration_plan(
            cfg,
            "fast-primary",
            ["fast-primary,single-primary,gpu-coder"],
        )
        self.assertIsNone(err, msg=err)
        assert plan is not None
        self.assertEqual(
            plan["concurrency_overrides"],
            {"fast-primary": 5, "single-primary": 1, "gpu-coder": 2},
        )
        self.assertEqual(plan["allowed_roles"], ["fast-primary", "single-primary", "gpu-coder"])

        # Explicit :N override works within bounds and rejects out-of-bounds.
        plan_ov, err_ov = cfg_mod.resolve_orchestration_plan(
            cfg,
            "fast-primary",
            ["fast-primary:4", "gpu-coder:1"],
        )
        self.assertIsNone(err_ov, msg=err_ov)
        assert plan_ov is not None
        self.assertEqual(plan_ov["concurrency_overrides"], {"fast-primary": 4, "gpu-coder": 1})

        bad_plan, bad_err = cfg_mod.resolve_orchestration_plan(cfg, "fast-primary", ["fast-primary:7"])
        self.assertIsNone(bad_plan)
        assert bad_err is not None
        self.assertIn("out of bounds", bad_err)

        # Different model on same mutually_exclusive_models=true endpoint fails unless allow_model_thrash=True.
        thrash_plan, thrash_err = cfg_mod.resolve_orchestration_plan(
            cfg,
            "fast-primary",
            ["other-primary"],
        )
        self.assertIsNone(thrash_plan)
        assert thrash_err is not None
        self.assertIn("mutually_exclusive", thrash_err)

        ok_thrash, err_thrash = cfg_mod.resolve_orchestration_plan(
            cfg,
            "fast-primary",
            ["other-primary"],
            allow_model_thrash=True,
        )
        self.assertIsNone(err_thrash, msg=err_thrash)
        assert ok_thrash is not None

    def test_hard_env_enforcement_in_mcp_and_clis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "env.db"
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            cfg = cfg_mod.load_config(cfg_path)

            with _EnvPatch(
                {
                    "LOCAL_AI_ORCHESTRATOR_DEPTH": "1",
                    "LOCAL_AI_ALLOWED_ROLES": "gpu-coder",
                    "LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES": json.dumps({"gpu-coder": 1}),
                }
            ):
                tools = mcp_mod.build_tools_schema(cfg)
                run_worker_tool = next(t for t in tools if t["name"] == "run_worker")
                self.assertEqual(run_worker_tool["inputSchema"]["properties"]["role"]["enum"], ["gpu-coder"])

                ok_status, status_text = mcp_mod.tool_local_ai_status(cfg, {})
                self.assertTrue(ok_status)
                status_data = json.loads(status_text)
                self.assertEqual(list(status_data["roles"].keys()), ["gpu-coder"])
                self.assertEqual(status_data["roles"]["gpu-coder"]["max_concurrency"], 1)

                # Unapproved role rejected in MCP run_worker and run_parallel_workers
                ok_rw, msg_rw = mcp_mod.tool_run_worker(cfg, {"role": "fast-primary", "prompt": "hi"})
                self.assertFalse(ok_rw)
                self.assertIn("not permitted", msg_rw)

                ok_rp, msg_rp = mcp_mod.tool_run_parallel_workers(
                    cfg, {"role": "fast-primary", "tasks": [{"prompt": "hi"}]}
                )
                self.assertFalse(ok_rp)
                self.assertIn("not permitted", msg_rp)

                # CLI worker rejects unapproved role
                rc_cli = worker_mod.main(["--config", str(cfg_path), "fast-primary", "hi"])
                self.assertEqual(rc_cli, 2)

                # Nested local-ai-orchestrate blocked at depth >= 1
                rc_orch = orch_mod.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--orchestrator",
                        "fast-primary",
                        "--workers",
                        "gpu-coder",
                        "nested",
                    ]
                )
                self.assertEqual(rc_orch, 2)

            # Depth >= 2 blocks leaf workers from spawning any subagent
            with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": "2", "LOCAL_AI_ALLOWED_ROLES": None}):
                ok_leaf, msg_leaf = mcp_mod.tool_run_worker(cfg, {"role": "gpu-coder", "prompt": "hi"})
                self.assertFalse(ok_leaf)
                self.assertIn("cannot spawn nested subagents", msg_leaf)

        # Clean up cached store opened by mcp_mod
        with mcp_mod._STORE_LOCK:
            cached = mcp_mod._STORES.pop(db_path.resolve(), None) or mcp_mod._STORES.pop(db_path, None)
            if cached is not None:
                cached.close()


class ParentChildAndWaveTests(unittest.TestCase):
    def test_parent_session_id_and_cascade_cancel_real_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tree.db"
            cfg = cfg_mod.parse_config_dict(_make_multi_host_raw(db_path), Path(tmp) / "cfg.json")
            orch_role, orch_ep, _ = cfg.get_role("fast-primary")
            child_role, child_ep, _ = cfg.get_role("gpu-coder")
            assert orch_role and orch_ep and child_role and child_ep

            store = sessions_mod.SessionStore(db_path)
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                parent_id, _ = store.register(
                    tool="orchestrate",
                    role=orch_role,
                    endpoint=orch_ep,
                    backend="opencode",
                    cwd=tmp,
                    prompt="Implement milestone",
                    effort="medium",
                    phase="running",
                )
                with _EnvPatch({"LOCAL_AI_PARENT_SESSION_ID": parent_id}):
                    child_id, child_handle = store.register(
                        tool="cli_wave",
                        role=child_role,
                        endpoint=child_ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Child task",
                        effort="medium",
                        task_id="t1",
                        phase="running",
                        wave_id="wave-tree-1",
                    )
                store.attach_process(child_id, proc.pid, lambda p=proc: runner_mod._kill_process_group(p))

                children = store.list_children(parent_id)
                self.assertEqual(len(children), 1)
                self.assertEqual(children[0]["session_id"], child_id)
                self.assertEqual(children[0]["parent_session_id"], parent_id)

                ok_can, _, _ = store.cancel(parent_id, cascade=True)
                self.assertTrue(ok_can)
                self.assertTrue(child_handle.cancel_event.is_set())
                rc = proc.wait(timeout=5)
                self.assertNotEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                store.close()

    def test_local_ai_wave_cli_runs_tasks_and_links_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wave.db"
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            tasks_file = Path(tmp) / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {"id": "a", "prompt": "Task A", "cwd": tmp},
                        {"id": "b", "prompt": "Task B", "cwd": tmp},
                    ]
                ),
                encoding="utf-8",
            )

            orig_run = wave_mod.run_worker_backend

            def _fake_run(**kwargs: object) -> dict[str, object]:
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.1,
                    "metrics": {"turns": 1, "tool_calls": 1, "total_tokens": 50},
                    "output": f"done:{kwargs['prompt']}",
                }

            wave_mod.run_worker_backend = _fake_run  # type: ignore[assignment]
            try:
                with _EnvPatch(
                    {
                        "LOCAL_AI_PARENT_SESSION_ID": "orch-parent-123",
                        "LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES": json.dumps({"fast-primary": 2}),
                    }
                ):
                    rc = wave_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--tasks-file",
                            str(tasks_file),
                            "--no-wake",
                            "fast-primary",
                        ]
                    )
            finally:
                wave_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 0)
            store = sessions_mod.SessionStore(db_path)
            try:
                children = store.list_children("orch-parent-123")
                self.assertEqual(len(children), 2)
                self.assertEqual(children[0]["tool"], "cli_wave")
                self.assertEqual(children[0]["wave_id"], children[1]["wave_id"])
            finally:
                store.close()


class OrchestrateCliTests(unittest.TestCase):
    def test_orchestrate_end_to_end_policies_mcp_injection_and_timeout_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orch.db"
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            spec_file = Path(tmp) / "milestone.md"
            spec_file.write_text("# Milestone 1\n- Build feature X\n", encoding="utf-8")
            checkpoint_file = Path(tmp) / "checkpoint.md"
            decisions_file = Path(tmp) / "decisions.md"

            captured: dict[str, object] = {}
            orig_run = orch_mod.run_worker_backend

            def _fake_orch_run(**kwargs: object) -> dict[str, object]:
                captured.update(kwargs)
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 1.5,
                    "metrics": {"turns": 4, "tool_calls": 3, "total_tokens": 250},
                    "output": "## Completed\n- Feature X\n## Files Changed\n- x.py\n## Decisions Made\n- Used approach A\n## Verification\n- Passed\n## Blockers\n- None",
                }

            orch_mod.run_worker_backend = _fake_orch_run  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--orchestrator",
                            "fast-primary",
                            "--workers",
                            "fast-primary,gpu-coder",
                            "--dir",
                            tmp,
                            "--spec-file",
                            str(spec_file),
                            "--checkpoint-file",
                            str(checkpoint_file),
                            "--decisions-file",
                            str(decisions_file),
                            "--ambiguity-policy",
                            "decide",
                            "--max-steps",
                            "80",
                            "--no-wake",
                            "Execute milestone",
                        ]
                    )
            finally:
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 0)
            self.assertIsNone(captured["timeout_seconds"])
            self.assertTrue(captured["raw_prompt"])
            self.assertTrue(captured["is_orchestrator"])
            orch_role = captured["role"]
            assert isinstance(orch_role, cfg_mod.RoleConfig)
            self.assertEqual(orch_role.opencode_agent, "local-orchestrator")
            self.assertEqual(orch_role.max_steps, 80)
            self.assertIn("Ambiguity Policy (`decide`)", orch_role.system_instructions)
            self.assertIn(str(checkpoint_file), orch_role.system_instructions)
            self.assertIn(str(decisions_file), orch_role.system_instructions)
            self.assertIn("max_concurrency=5", orch_role.system_instructions)
            self.assertIn("Ambiguity Policy (`decide`)", str(captured["prompt"]))
            self.assertIn("max_concurrency=5", str(captured["prompt"]))

            extra_env = captured["extra_env"]
            assert isinstance(extra_env, dict)
            self.assertEqual(extra_env["LOCAL_AI_ORCHESTRATOR_DEPTH"], "1")
            self.assertEqual(extra_env["LOCAL_AI_ALLOWED_ROLES"], "fast-primary,gpu-coder")
            self.assertEqual(json.loads(extra_env["LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES"]), {"fast-primary": 5, "gpu-coder": 2})

            oc_extra = captured["opencode_extra_config"]
            assert isinstance(oc_extra, dict)
            self.assertEqual(oc_extra["agent"]["local-orchestrator"]["steps"], 80)
            self.assertTrue(oc_extra["mcp"]["local-ai-workers"]["enabled"])

            # Verify --ambiguity-policy block and timeout partial handoff + cascade cancel
            def _fake_timeout_run(**kwargs: object) -> dict[str, object]:
                captured["block_role"] = kwargs["role"]
                parent_sid = kwargs["extra_env"]["LOCAL_AI_PARENT_SESSION_ID"]  # type: ignore[index]
                cfg_obj = cfg_mod.load_config(cfg_path)
                c_role, c_ep, _ = cfg_obj.get_role("gpu-coder")
                assert c_role and c_ep
                s = sessions_mod.SessionStore(db_path)
                try:
                    cid, _ = s.register(
                        tool="cli",
                        role=c_role,
                        endpoint=c_ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Hanging child",
                        effort="medium",
                        parent_session_id=parent_sid,
                        phase="running",
                    )
                    s.attach_process(cid, None, None)
                finally:
                    s.close()
                return {
                    "ok": False,
                    "exit_code": 124,
                    "duration_s": 60.0,
                    "metrics": {"turns": 2, "tool_calls": 1, "total_tokens": 90},
                    "output": "Timed out after 60s.\n\nPartial wave 1 done",
                }

            orch_mod.run_worker_backend = _fake_timeout_run  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc_to = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--orchestrator",
                            "fast-primary",
                            "--workers",
                            "gpu-coder",
                            "--dir",
                            tmp,
                            "--ambiguity-policy",
                            "block",
                            "--timeout",
                            "60",
                            "--no-wake",
                            "Timed run",
                        ]
                    )
            finally:
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc_to, 124)
            block_role = captured["block_role"]
            assert isinstance(block_role, cfg_mod.RoleConfig)
            self.assertIn("Ambiguity Policy (`block`)", block_role.system_instructions)

            check_store = sessions_mod.SessionStore(db_path)
            try:
                snap = check_store.snapshot()
                orch_row = next(r for r in snap["recent"] if r["tool"] == "orchestrate")
                self.assertEqual(orch_row["status"], "timed_out")
                full_orch = check_store.get(orch_row["session_id"])
                assert full_orch is not None
                self.assertIn("Orchestrator Partial Output", full_orch["output_text"])
                children = check_store.list_children(orch_row["session_id"])
                self.assertEqual(len(children), 1)
                self.assertEqual(children[0]["status"], "cancelled")
            finally:
                check_store.close()

    def test_orchestrate_and_wave_version_flags(self) -> None:
        for script_name in ("local-ai-orchestrate", "local-ai-wave"):
            script = REPO_ROOT / "bin" / script_name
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
