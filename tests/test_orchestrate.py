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
                            "--parent-session-id",
                            "agy-conv-1",
                            "--project",
                            "demo-proj",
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
            self.assertEqual(extra_env["LOCAL_AI_ROOT_SESSION_ID"], "agy-conv-1")
            self.assertEqual(extra_env["LOCAL_AI_PROJECT"], "demo-proj")
            self.assertEqual(extra_env["LOCAL_AI_ALLOWED_ROLES"], "fast-primary,gpu-coder")
            self.assertEqual(json.loads(extra_env["LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES"]), {"fast-primary": 5, "gpu-coder": 2})

            # Verify orchestrator row recorded outer caller parent/root & child inherits root_session_id
            verify_orch = sessions_mod.SessionStore(db_path)
            try:
                orch_sid = extra_env["LOCAL_AI_PARENT_SESSION_ID"]
                orch_rec = verify_orch.get(orch_sid)
                assert orch_rec is not None
                self.assertEqual(orch_rec["parent_session_id"], "agy-conv-1")
                self.assertEqual(orch_rec["root_session_id"], "agy-conv-1")
                self.assertEqual(orch_rec["project"], "demo-proj")

                with _EnvPatch(
                    {
                        "LOCAL_AI_PARENT_SESSION_ID": orch_sid,
                        "LOCAL_AI_ROOT_SESSION_ID": extra_env["LOCAL_AI_ROOT_SESSION_ID"],
                        "LOCAL_AI_PROJECT": extra_env["LOCAL_AI_PROJECT"],
                    }
                ):
                    c_role2, c_ep2, _ = cfg_mod.load_config(cfg_path).get_role("gpu-coder")
                    assert c_role2 and c_ep2
                    leaf_sid, _ = verify_orch.register(
                        tool="run_worker",
                        role=c_role2,
                        endpoint=c_ep2,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Leaf check",
                        effort="medium",
                    )
                    verify_orch.finish(leaf_sid, ok=True, exit_code=0, duration_s=1.0, output="ok")
                leaf_rec = verify_orch.get(leaf_sid)
                assert leaf_rec is not None
                self.assertEqual(leaf_rec["parent_session_id"], orch_sid)
                self.assertEqual(leaf_rec["root_session_id"], "agy-conv-1")
                self.assertEqual(leaf_rec["project"], "demo-proj")
            finally:
                verify_orch.close()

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


class PlanExecuteModeTests(unittest.TestCase):
    def test_resolve_plan_execute_plan_antithrash(self) -> None:
        cfg = cfg_mod.parse_config_dict(_make_multi_host_raw(), Path("/tmp/cfg.json"))

        # Cross-endpoint planner + executor succeeds.
        plan, err = cfg_mod.resolve_plan_execute_plan(cfg, "fast-primary", "gpu-coder")
        self.assertIsNone(err, msg=err)
        assert plan is not None
        self.assertFalse(plan["same_model"])

        # Same endpoint + same model succeeds.
        same_plan, same_err = cfg_mod.resolve_plan_execute_plan(cfg, "fast-primary", "single-primary")
        self.assertIsNone(same_err, msg=same_err)
        assert same_plan is not None
        self.assertTrue(same_plan["same_model"])

        # Same mutually_exclusive endpoint + different model blocked unless allow_model_thrash=True.
        bad, bad_err = cfg_mod.resolve_plan_execute_plan(cfg, "fast-primary", "other-primary")
        self.assertIsNone(bad)
        assert bad_err is not None
        self.assertIn("mutually_exclusive", bad_err)

        ok, ok_err = cfg_mod.resolve_plan_execute_plan(
            cfg,
            "fast-primary",
            "other-primary",
            allow_model_thrash=True,
        )
        self.assertIsNone(ok_err, msg=ok_err)
        assert ok is not None

    def test_extract_opencode_session_id_and_multi_provider_overlay(self) -> None:
        self.assertEqual(
            runner_mod.extract_opencode_session_id('noise\n{"type":"step_start","sessionID":"ses_abc123"}\n'),
            "ses_abc123",
        )
        self.assertEqual(
            runner_mod.extract_opencode_session_id('{"type":"text","part":{"sessionID":"ses_part"}}\n'),
            "ses_part",
        )
        self.assertEqual(
            runner_mod.extract_opencode_session_id('{"session_id":"ses_snake"}\n'),
            "ses_snake",
        )
        self.assertIsNone(runner_mod.extract_opencode_session_id("plain text only"))

        cfg = cfg_mod.parse_config_dict(_make_multi_host_raw(), Path("/tmp/cfg.json"))
        p_role, p_ep, _ = cfg.get_role("fast-primary")
        e_role, e_ep, _ = cfg.get_role("gpu-coder")
        assert p_role and p_ep and e_role and e_ep
        overlay = runner_mod.build_opencode_multi_provider_overlay(
            [(p_role, p_ep, "medium"), (e_role, e_ep, "high")]
        )
        self.assertIn("primary", overlay["provider"])
        self.assertIn("gpu-box", overlay["provider"])
        self.assertIn("fast-model", overlay["provider"]["primary"]["models"])
        self.assertIn("coder-model", overlay["provider"]["gpu-box"]["models"])

    def test_plan_execute_multi_handoff_and_auto_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pe.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            fake_plugin = tmp_path / "orchestrator.js"
            fake_plugin.write_text("// mock plugin\n", encoding="utf-8")

            calls: list[dict[str, object]] = []
            mid_execute_metrics: list[dict[str, object]] = []
            orig_prewarm = orch_mod.prewarm_model
            orig_run = orch_mod.run_worker_backend

            def _fake_prewarm(_ep: object, _model: str, _timeout: int) -> tuple[bool, str]:
                return True, "ok"

            def _fake_run(**kwargs: object) -> dict[str, object]:
                calls.append(dict(kwargs))
                env = kwargs["extra_env"]
                assert isinstance(env, dict)
                handoff_file = Path(env["OPENCODE_ORCHESTRATOR_HANDOFF_FILE"])
                turn = len(calls)
                if turn == 1:
                    on_ev = kwargs.get("on_event")
                    if callable(on_ev):
                        on_ev(
                            "metrics",
                            {
                                "input_tokens": 100,
                                "output_tokens": 20,
                                "total_tokens": 120,
                                "context_tokens": 4100,
                                "peak_context_tokens": 4100,
                                "turns": 2,
                            },
                        )
                    handoff_file.write_text(
                        json.dumps({"action": "execute", "plan": "1. Edit a.py\n2. Run tests"}),
                        encoding="utf-8",
                    )
                    return {
                        "ok": True,
                        "exit_code": 0,
                        "duration_s": 1.2,
                        "opencode_session_id": "ses_shared_1",
                        "metrics": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "total_tokens": 120,
                            "context_tokens": 4100,
                            "peak_context_tokens": 4100,
                            "prefill_tokens": 100,
                            "prefill_s": 0.5,
                            "prefill_tok_s": 200.0,
                            "decode_tokens": 20,
                            "decode_s": 0.5,
                            "decode_tok_s": 40.0,
                            "turns": 2,
                        },
                        "output": "Plan created.",
                    }
                if turn == 2:
                    on_ev = kwargs.get("on_event")
                    if callable(on_ev):
                        on_ev(
                            "metrics",
                            {
                                "input_tokens": 90,
                                "output_tokens": 25,
                                "total_tokens": 115,
                                "context_tokens": 7800,
                                "peak_context_tokens": 7800,
                                "turns": 1,
                            },
                        )
                    mid_store = sessions_mod.SessionStore(db_path)
                    try:
                        mid_snap = mid_store.snapshot()
                        mid_row = next(r for r in mid_snap["active"] if r["tool"] == "orchestrate")
                        if isinstance(mid_row.get("metrics"), dict):
                            mid_execute_metrics.append(dict(mid_row["metrics"]))
                    finally:
                        mid_store.close()
                    # Executor ends without writing handoff -> triggers auto-review back to planner.
                    return {
                        "ok": True,
                        "exit_code": 0,
                        "duration_s": 2.3,
                        "opencode_session_id": "ses_shared_1",
                        "metrics": {
                            "input_tokens": 200,
                            "output_tokens": 50,
                            "total_tokens": 250,
                            "context_tokens": 9500,
                            "peak_context_tokens": 9500,
                            "prefill_tokens": 200,
                            "prefill_s": 0.1,
                            "prefill_tok_s": 2000.0,
                            "decode_tokens": 50,
                            "decode_s": 0.25,
                            "decode_tok_s": 200.0,
                            "turns": 3,
                        },
                        "output": "Edits done.",
                    }
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.9,
                    "opencode_session_id": "ses_shared_1",
                    "metrics": {
                        "input_tokens": 80,
                        "output_tokens": 15,
                        "total_tokens": 95,
                        "context_tokens": 5200,
                        "peak_context_tokens": 5200,
                        "prefill_tokens": 80,
                        "prefill_s": 0.3,
                        "prefill_tok_s": 266.7,
                        "decode_tokens": 15,
                        "decode_s": 0.5,
                        "decode_tok_s": 30.0,
                        "turns": 1,
                    },
                    "output": "Verified and complete.",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _fake_run  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--mode",
                            "plan-execute",
                            "--orchestrator",
                            "fast-primary",
                            "--executor",
                            "gpu-coder",
                            "--plugin-path",
                            str(fake_plugin),
                            "--dir",
                            tmp,
                            "--no-wake",
                            "Implement feature",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 3)
            # First call discovers session; subsequent calls reuse it.
            self.assertIsNone(calls[0]["session_id"])
            self.assertEqual(calls[1]["session_id"], "ses_shared_1")
            self.assertEqual(calls[2]["session_id"], "ses_shared_1")
            # Zero leaf subagents: no MCP server injected; external plugin injected.
            extra_cfg = calls[0]["opencode_extra_config"]
            assert isinstance(extra_cfg, dict)
            self.assertNotIn("mcp", extra_cfg)
            self.assertEqual(extra_cfg["plugin"], [f"file://{fake_plugin.resolve()}"])
            # Phases alternate plan -> execute -> plan.
            self.assertEqual(calls[0]["role"].opencode_agent, "plan")  # type: ignore[union-attr]
            self.assertEqual(calls[1]["role"].opencode_agent, "build")  # type: ignore[union-attr]
            self.assertEqual(calls[2]["role"].opencode_agent, "plan")  # type: ignore[union-attr]
            self.assertIn(orch_mod.HANDOFF_EXECUTE_SENTINEL, str(calls[1]["prompt"]))
            self.assertIn(orch_mod.HANDOFF_PLAN_SENTINEL, str(calls[2]["prompt"]))

            check_store = sessions_mod.SessionStore(db_path)
            try:
                snap = check_store.snapshot()
                row = next(r for r in snap["recent"] if r["tool"] == "orchestrate")
                self.assertEqual(row["status"], "completed")
                self.assertEqual(row["mode"], "plan-execute")
                m = row["metrics"]
                self.assertEqual(m["turns"], 6)
                self.assertEqual(m["total_tokens"], 465)
                self.assertEqual(m["context_tokens"], 5200)
                self.assertEqual(m["peak_context_tokens"], 9500)
                pe = m["plan_execute"]
                self.assertEqual(pe["active_phase"], "finished")
                self.assertEqual(pe["handoffs"], 2)
                self.assertEqual(pe["planner"]["role"], "fast-primary")
                self.assertEqual(pe["planner"]["endpoint"], "primary")
                self.assertEqual(pe["planner"]["model"], "fast-model")
                self.assertEqual(pe["planner"]["passes"], 2)
                self.assertEqual(pe["planner"]["metrics"]["turns"], 3)
                self.assertEqual(pe["planner"]["metrics"]["total_tokens"], 215)
                self.assertEqual(pe["planner"]["metrics"]["context_tokens"], 5200)
                self.assertEqual(pe["planner"]["metrics"]["prefill_tok_s"], 225.0)
                self.assertEqual(pe["planner"]["metrics"]["decode_tok_s"], 35.0)
                self.assertEqual(pe["executor"]["role"], "gpu-coder")
                self.assertEqual(pe["executor"]["endpoint"], "gpu-box")
                self.assertEqual(pe["executor"]["model"], "coder-model")
                self.assertEqual(pe["executor"]["passes"], 1)
                self.assertEqual(pe["executor"]["metrics"]["turns"], 3)
                self.assertEqual(pe["executor"]["metrics"]["total_tokens"], 250)
                self.assertEqual(pe["executor"]["metrics"]["context_tokens"], 9500)
                self.assertEqual(pe["executor"]["metrics"]["prefill_tok_s"], 2000.0)
                self.assertEqual(pe["executor"]["metrics"]["decode_tok_s"], 200.0)
                self.assertEqual(m["prefill_tok_s"], 422.2)
                self.assertEqual(m["decode_tok_s"], 68.0)

                events = check_store.list_events(row["session_id"], limit=200)
                # Metrics snapshots update sessions.metrics_json directly without bloating session_events.
                self.assertFalse(any(ev["event_type"] == "metrics" for ev in events))
                # Verify live mid-pass metrics during execute pass preserved prior Planner tokens and updated Executor live.
                self.assertEqual(len(mid_execute_metrics), 1)
                exec_mid = mid_execute_metrics[0]
                self.assertEqual(exec_mid["plan_execute"]["active_phase"], "execute")
                self.assertEqual(exec_mid["plan_execute"]["executor"]["metrics"]["turns"], 1)
                self.assertEqual(exec_mid["plan_execute"]["planner"]["metrics"]["total_tokens"], 120)
                self.assertEqual(exec_mid["plan_execute"]["executor"]["metrics"]["total_tokens"], 115)
                self.assertEqual(exec_mid["plan_execute"]["executor"]["metrics"]["context_tokens"], 7800)
                self.assertEqual(exec_mid["turns"], 3)
                self.assertEqual(exec_mid["total_tokens"], 235)

                full = check_store.get(row["session_id"])
                assert full is not None
                self.assertIn("Plan-Execute Telemetry", full["output_text"])
                self.assertIn("ses_shared_1", full["output_text"])
                self.assertIn("Handoffs: 2 (unlimited)", full["output_text"])
                self.assertIn("total=215", full["output_text"])
                self.assertIn("total=465", full["output_text"])
            finally:
                check_store.close()

    def test_plan_execute_max_handoffs_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pe_cap.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            fake_plugin = tmp_path / "orchestrator.js"
            fake_plugin.write_text("// mock plugin\n", encoding="utf-8")

            calls = 0
            orig_prewarm = orch_mod.prewarm_model
            orig_run = orch_mod.run_worker_backend

            def _fake_prewarm(_ep: object, _model: str, _timeout: int) -> tuple[bool, str]:
                return True, "ok"

            def _always_handoff(**kwargs: object) -> dict[str, object]:
                nonlocal calls
                calls += 1
                env = kwargs["extra_env"]
                assert isinstance(env, dict)
                handoff_file = Path(env["OPENCODE_ORCHESTRATOR_HANDOFF_FILE"])
                next_action = "execute" if env["OPENCODE_ORCHESTRATOR_PHASE"] == "plan" else "plan"
                handoff_file.write_text(
                    json.dumps({"action": next_action, "plan": "loop", "reason": "loop"}),
                    encoding="utf-8",
                )
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.1,
                    "opencode_session_id": "ses_cap",
                    "metrics": {"total_tokens": 10, "turns": 1},
                    "output": f"turn {calls}",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _always_handoff  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--mode",
                            "plan-execute",
                            "--orchestrator",
                            "fast-primary",
                            "--executor",
                            "gpu-coder",
                            "--max-handoffs",
                            "2",
                            "--plugin-path",
                            str(fake_plugin),
                            "--dir",
                            tmp,
                            "--no-wake",
                            "Loop test",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 0)
            self.assertEqual(calls, 3)


class MaxStepsEnforcementTests(unittest.TestCase):
    def test_runner_hard_max_steps_enforces_opencode_and_pi_and_allows_exact_finish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. OpenCode runaway stream (6 turns) halted at <= 3 when max_steps=3
            oc_runaway = tmp_path / "oc_runaway.py"
            oc_runaway.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "for i in range(1, 7):",
                        "    print(json.dumps({'type': 'step_start', 'part': {'step': i}}), flush=True)",
                        "    time.sleep(0.05)",
                        "    print(json.dumps({'type': 'tool_use', 'part': {'tool': 'read', 'callID': f'c{i}', 'state': {'status': 'completed', 'input': {'path': 'a.py'}, 'output': 'ok'}}}), flush=True)",
                        "    print(json.dumps({'type': 'step_finish', 'part': {'tokens': {'input': 10, 'output': 5, 'total': 15}}}), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            seen_oc: list[tuple[str, dict[str, object]]] = []
            res_oc = runner_mod._run_managed_subprocess(
                runner_name="opencode",
                cmd=[sys.executable, str(oc_runaway)],
                cwd=tmp_path,
                env=runner_mod._clean_subprocess_env(),
                timeout_seconds=10,
                max_output_chars=8000,
                parser=runner_mod._parse_opencode_jsonl,
                role_name="orch",
                on_event=lambda et, pl: seen_oc.append((et, pl)),
                line_observer_factory=lambda on_step: runner_mod._OpencodeStreamObserver(
                    lambda et, pl: seen_oc.append((et, pl)),
                    on_step_progress=on_step,
                ),
                max_steps=3,
                step_limit_grace_seconds=0.3,
            )
            self.assertFalse(res_oc["ok"])
            self.assertEqual(res_oc["exit_code"], 125)
            self.assertTrue(res_oc.get("step_limit_reached"))
            self.assertIn("max_steps limit (3)", str(res_oc["output"]))
            self.assertIsNotNone(res_oc["metrics"]["turns"])
            self.assertLessEqual(int(res_oc["metrics"]["turns"] or 0), 3)

            # 2. OpenCode cleanly completing on exact turn 3 when max_steps=3 succeeds within grace window
            oc_exact = tmp_path / "oc_exact.py"
            oc_exact.write_text(
                "\n".join(
                    [
                        "import json, sys",
                        "for i in range(1, 4):",
                        "    print(json.dumps({'type': 'step_start', 'part': {'step': i}}), flush=True)",
                        "    print(json.dumps({'type': 'step_finish', 'part': {'tokens': {'input': 10, 'output': 5, 'total': 15}}}), flush=True)",
                        "print(json.dumps({'type': 'text', 'part': {'text': 'Finished on budget'}}), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            res_exact = runner_mod._run_managed_subprocess(
                runner_name="opencode",
                cmd=[sys.executable, str(oc_exact)],
                cwd=tmp_path,
                env=runner_mod._clean_subprocess_env(),
                timeout_seconds=10,
                max_output_chars=8000,
                parser=runner_mod._parse_opencode_jsonl,
                role_name="orch",
                line_observer_factory=lambda on_step: runner_mod._OpencodeStreamObserver(
                    None, on_step_progress=on_step
                ),
                max_steps=3,
                step_limit_grace_seconds=1.0,
            )
            self.assertTrue(res_exact["ok"])
            self.assertEqual(res_exact["exit_code"], 0)
            self.assertFalse(res_exact.get("step_limit_reached", False))
            self.assertEqual(res_exact["metrics"]["turns"], 3)
            self.assertEqual(res_exact["output"], "Finished on budget")

            # 3. Pi runaway stream (5 turns) halted at <= 2 when max_steps=2
            pi_runaway = tmp_path / "pi_runaway.py"
            pi_runaway.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "for i in range(1, 6):",
                        "    print(json.dumps({'type': 'turn_start'}), flush=True)",
                        "    print(json.dumps({'type': 'message_start', 'message': {'role': 'assistant'}}), flush=True)",
                        "    time.sleep(0.05)",
                        "    print(json.dumps({'type': 'tool_execution_start', 'toolCallId': f'p{i}', 'toolName': 'bash', 'args': {'command': 'ls'}}), flush=True)",
                        "    print(json.dumps({'type': 'tool_execution_end', 'toolCallId': f'p{i}', 'toolName': 'bash', 'result': 'ok', 'isError': False}), flush=True)",
                        "    print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'toolCall', 'name': 'bash'}], 'usage': {'input': 10, 'output': 5, 'totalTokens': 15}}}), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            res_pi = runner_mod._run_managed_subprocess(
                runner_name="pi",
                cmd=[sys.executable, str(pi_runaway)],
                cwd=tmp_path,
                env=runner_mod._clean_subprocess_env(),
                timeout_seconds=10,
                max_output_chars=8000,
                parser=runner_mod._parse_pi_jsonl,
                role_name="pi-worker",
                line_observer_factory=lambda on_step: runner_mod._PiStreamObserver(
                    None, on_step_progress=on_step
                ),
                max_steps=2,
                step_limit_grace_seconds=0.3,
            )
            self.assertFalse(res_pi["ok"])
            self.assertEqual(res_pi["exit_code"], 125)
            self.assertTrue(res_pi.get("step_limit_reached"))
            self.assertLessEqual(int(res_pi["metrics"]["turns"] or 0), 2)

    def test_run_opencode_passes_standalone_and_injects_role_steps(self) -> None:
        cfg = cfg_mod.parse_config_dict(_make_multi_host_raw(), Path("/tmp/cfg.json"))
        role, ep, err = cfg.get_role("fast-primary")
        self.assertIsNone(err)
        assert role is not None and ep is not None

        orig_which = runner_mod.shutil.which
        orig_standalone_fn = runner_mod._opencode_supports_standalone
        orig_standalone_cache = runner_mod._OPENCODE_STANDALONE_SUPPORTED
        orig_run_sub = runner_mod._run_managed_subprocess
        captured_calls: list[dict[str, object]] = []

        def _fake_run_sub(**kwargs: object) -> dict[str, object]:
            captured_calls.append(kwargs)
            return {"ok": True, "exit_code": 0, "duration_s": 0.1, "metrics": runner_mod._empty_metrics(), "output": "ok"}

        try:
            runner_mod.shutil.which = lambda _name: "/usr/bin/opencode"  # type: ignore[assignment]
            runner_mod._run_managed_subprocess = _fake_run_sub  # type: ignore[assignment]

            runner_mod._opencode_supports_standalone = lambda: True  # type: ignore[assignment]
            runner_mod.run_opencode(role, ep, "Test", Path("/tmp"), "medium", 60)

            runner_mod._opencode_supports_standalone = lambda: False  # type: ignore[assignment]
            runner_mod.run_opencode(
                role,
                ep,
                "Test 2",
                Path("/tmp"),
                "medium",
                60,
                opencode_extra_config={"agent": {role.opencode_agent: {"steps": 142}}},
            )
        finally:
            runner_mod.shutil.which = orig_which
            runner_mod._opencode_supports_standalone = orig_standalone_fn
            runner_mod._OPENCODE_STANDALONE_SUPPORTED = orig_standalone_cache
            runner_mod._run_managed_subprocess = orig_run_sub

        self.assertEqual(len(captured_calls), 2)
        cmd1 = captured_calls[0]["cmd"]
        env1 = captured_calls[0]["env"]
        assert isinstance(cmd1, list) and isinstance(env1, dict)
        self.assertIn("--standalone", cmd1)
        self.assertEqual(captured_calls[0]["max_steps"], role.max_steps)
        oc_cfg1 = json.loads(env1["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(oc_cfg1["agent"][role.opencode_agent]["steps"], role.max_steps)

        cmd2 = captured_calls[1]["cmd"]
        env2 = captured_calls[1]["env"]
        assert isinstance(cmd2, list) and isinstance(env2, dict)
        self.assertNotIn("--standalone", cmd2)
        oc_cfg2 = json.loads(env2["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(oc_cfg2["agent"][role.opencode_agent]["steps"], 142)

    def test_orchestrate_step_limit_partial_report_and_plan_execute_remaining_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "steps_orch.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            fake_plugin = tmp_path / "orchestrator.js"
            fake_plugin.write_text("// mock plugin\n", encoding="utf-8")

            orig_prewarm = orch_mod.prewarm_model
            orig_run = orch_mod.run_worker_backend

            def _fake_prewarm(_ep: object, _model: str, _timeout: int) -> tuple[bool, str]:
                return True, "ok"

            def _fake_step_limit_run(**kwargs: object) -> dict[str, object]:
                extra_env = kwargs["extra_env"]
                assert isinstance(extra_env, dict)
                parent_sid = extra_env["LOCAL_AI_PARENT_SESSION_ID"]
                c_cfg = cfg_mod.load_config(cfg_path)
                c_role, c_ep, _ = c_cfg.get_role("gpu-coder")
                assert c_role and c_ep
                s = sessions_mod.SessionStore(db_path)
                try:
                    cid, _ = s.register(
                        tool="cli",
                        role=c_role,
                        endpoint=c_ep,
                        backend="opencode",
                        cwd=tmp,
                        prompt="Running leaf child",
                        effort="medium",
                        parent_session_id=parent_sid,
                        phase="running",
                    )
                    s.attach_process(cid, None, None)
                finally:
                    s.close()
                return {
                    "ok": False,
                    "exit_code": 125,
                    "step_limit_reached": True,
                    "duration_s": 12.0,
                    "metrics": {"turns": 15, "tool_calls": 18, "total_tokens": 500},
                    "output": "Stopped after reaching max_steps limit (15).",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _fake_step_limit_run  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--orchestrator",
                            "fast-primary",
                            "--workers",
                            "gpu-coder",
                            "--dir",
                            tmp,
                            "--max-steps",
                            "15",
                            "--no-wake",
                            "Run work",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 125)
            check_store = sessions_mod.SessionStore(db_path)
            try:
                snap = check_store.snapshot()
                orch_row = next(r for r in snap["recent"] if r["tool"] == "orchestrate")
                self.assertEqual(orch_row["status"], "failed")
                full = check_store.get(orch_row["session_id"])
                assert full is not None
                self.assertIn("reached max_steps limit (15)", str(full["output_text"]))
                self.assertIn("Cascade-cancelled 1 active child session", str(full["output_text"]))
            finally:
                check_store.close()

            # Plan-execute tracks cumulative turns across handoffs and decrements remaining budget
            pe_calls: list[dict[str, object]] = []

            def _pe_handoff_then_exhaust(**kwargs: object) -> dict[str, object]:
                pe_calls.append(kwargs)
                env = kwargs["extra_env"]
                assert isinstance(env, dict)
                hf = Path(env["OPENCODE_ORCHESTRATOR_HANDOFF_FILE"])
                if len(pe_calls) == 1:
                    hf.write_text(json.dumps({"action": "execute", "plan": "Step 1"}), encoding="utf-8")
                    return {
                        "ok": True,
                        "exit_code": 0,
                        "duration_s": 0.1,
                        "opencode_session_id": "ses_budget",
                        "metrics": {"turns": 3, "tool_calls": 2, "total_tokens": 100},
                        "output": "planned",
                    }
                hf.write_text(json.dumps({"action": "plan", "reason": "done"}), encoding="utf-8")
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.1,
                    "opencode_session_id": "ses_budget",
                    "metrics": {"turns": 2, "tool_calls": 2, "total_tokens": 120},
                    "output": "executed",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _pe_handoff_then_exhaust  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc_pe = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--mode",
                            "plan-execute",
                            "--orchestrator",
                            "fast-primary",
                            "--executor",
                            "gpu-coder",
                            "--max-steps",
                            "5",
                            "--plugin-path",
                            str(fake_plugin),
                            "--dir",
                            tmp,
                            "--no-wake",
                            "Budget test",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc_pe, 125)
            self.assertEqual(len(pe_calls), 2)
            self.assertEqual(pe_calls[0]["role"].max_steps, 5)  # type: ignore[union-attr]
            self.assertEqual(pe_calls[1]["role"].max_steps, 2)  # type: ignore[union-attr]
            self.assertEqual(pe_calls[0]["opencode_extra_config"]["agent"]["plan"]["steps"], 5)  # type: ignore[index]
            self.assertEqual(pe_calls[1]["opencode_extra_config"]["agent"]["build"]["steps"], 2)  # type: ignore[index]

    def test_plan_execute_interrupted_handoff_and_checkpoint_steps_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pe_int.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(json.dumps(_make_multi_host_raw(db_path)), encoding="utf-8")
            fake_plugin = tmp_path / "orchestrator.js"
            fake_plugin.write_text("// mock plugin\n", encoding="utf-8")

            orig_prewarm = orch_mod.prewarm_model
            orig_run = orch_mod.run_worker_backend
            calls: list[dict[str, object]] = []

            def _fake_prewarm(_ep: object, _model: str, _timeout: int) -> tuple[bool, str]:
                return True, "ok"

            def _fake_interrupt_handoffs(**kwargs: object) -> dict[str, object]:
                calls.append(kwargs)
                env = kwargs["extra_env"]
                assert isinstance(env, dict)
                self.assertEqual(env["OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS"], "10")
                hf = Path(env["OPENCODE_ORCHESTRATOR_HANDOFF_FILE"])
                if len(calls) == 1:
                    hf.write_text(json.dumps({"action": "execute", "plan": "Do X"}), encoding="utf-8")
                    return {
                        "ok": False,
                        "exit_code": 1,
                        "duration_s": 0.1,
                        "opencode_session_id": "ses_int",
                        "metrics": {"turns": 1, "tool_calls": 1, "total_tokens": 50},
                        "output": "interrupted after exit_plan_mode",
                    }
                if len(calls) == 2:
                    hf.write_text(json.dumps({"action": "plan", "reason": "checkpoint"}), encoding="utf-8")
                    return {
                        "ok": False,
                        "exit_code": 1,
                        "duration_s": 0.1,
                        "opencode_session_id": "ses_int",
                        "metrics": {"turns": 2, "tool_calls": 3, "total_tokens": 80},
                        "output": "interrupted at checkpoint",
                    }
                return {
                    "ok": True,
                    "exit_code": 0,
                    "duration_s": 0.1,
                    "opencode_session_id": "ses_int",
                    "metrics": {"turns": 1, "tool_calls": 0, "total_tokens": 40},
                    "output": "final summary",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _fake_interrupt_handoffs  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--mode",
                            "plan-execute",
                            "--orchestrator",
                            "fast-primary",
                            "--executor",
                            "gpu-coder",
                            "--checkpoint-steps",
                            "10",
                            "--plugin-path",
                            str(fake_plugin),
                            "--dir",
                            tmp,
                            "--no-wake",
                            "Interrupt handoff test",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 3)
            self.assertIn("[Phase: EXECUTE | Handoff 1]", str(calls[1]["prompt"]))
            self.assertIn("[Phase: PLAN (Review) | Handoff 2]", str(calls[2]["prompt"]))

            # Without a handoff file, ok=False still fails cleanly.
            def _fake_real_failure(**_kwargs: object) -> dict[str, object]:
                return {
                    "ok": False,
                    "exit_code": 1,
                    "duration_s": 0.1,
                    "opencode_session_id": "ses_fail",
                    "metrics": {"turns": 1, "tool_calls": 0, "total_tokens": 10},
                    "output": "boom",
                }

            orch_mod.prewarm_model = _fake_prewarm  # type: ignore[assignment]
            orch_mod.run_worker_backend = _fake_real_failure  # type: ignore[assignment]
            try:
                with _EnvPatch({"LOCAL_AI_ORCHESTRATOR_DEPTH": None}):
                    rc_fail = orch_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--mode",
                            "plan-execute",
                            "--orchestrator",
                            "fast-primary",
                            "--executor",
                            "gpu-coder",
                            "--plugin-path",
                            str(fake_plugin),
                            "--dir",
                            tmp,
                            "--no-wake",
                            "Failure test",
                        ]
                    )
            finally:
                orch_mod.prewarm_model = orig_prewarm
                orch_mod.run_worker_backend = orig_run

            self.assertEqual(rc_fail, 1)

    def test_bundled_plugin_discovery_and_xdg_global_detection(self) -> None:
        bundled = (REPO_ROOT / "plugins" / "opencode-orchestrator" / "orchestrator.js").resolve()
        self.assertTrue(bundled.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home_dir = tmp_path / "home"
            xdg_dir = tmp_path / "xdg"
            home_dir.mkdir()
            xdg_dir.mkdir()

            # 1. Falls back cleanly to bundled plugin inside this repo.
            with _EnvPatch(
                {
                    "HOME": str(home_dir),
                    "XDG_CONFIG_HOME": str(xdg_dir),
                    "LOCAL_AI_OPENCODE_ORCHESTRATOR_PLUGIN": None,
                    "LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN": None,
                }
            ):
                found = orch_mod._discover_orchestrator_plugin(None)
                self.assertEqual(found, bundled)
                self.assertFalse(orch_mod._is_under_global_opencode_plugins(bundled))

            # 2. Installed global XDG plugin takes precedence over bundled env/path and skips duplicate injection.
            global_plugin = xdg_dir / "opencode" / "plugins" / "orchestrator.js"
            global_plugin.parent.mkdir(parents=True)
            global_plugin.write_text("// global plugin\n", encoding="utf-8")
            with _EnvPatch(
                {
                    "HOME": str(home_dir),
                    "XDG_CONFIG_HOME": str(xdg_dir),
                    "LOCAL_AI_OPENCODE_ORCHESTRATOR_PLUGIN": None,
                    "LOCAL_AI_BUNDLED_OPENCODE_ORCHATOR_FALLBACK": None,
                    "LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN": str(bundled),
                }
            ):
                found_global = orch_mod._discover_orchestrator_plugin(None)
                self.assertEqual(found_global, global_plugin.resolve())
                self.assertTrue(orch_mod._is_under_global_opencode_plugins(global_plugin))

            # 3. Explicit LOCAL_AI_OPENCODE_ORCHESTRATOR_PLUGIN overrides global.
            override_plugin = tmp_path / "custom.js"
            override_plugin.write_text("// custom plugin\n", encoding="utf-8")
            with _EnvPatch(
                {
                    "HOME": str(home_dir),
                    "XDG_CONFIG_HOME": str(xdg_dir),
                    "LOCAL_AI_OPENCODE_ORCHESTRATOR_PLUGIN": str(override_plugin),
                }
            ):
                self.assertEqual(orch_mod._discover_orchestrator_plugin(None), override_plugin.resolve())

    def test_install_script_customizes_opencode_orchestrator(self) -> None:
        install_sh = REPO_ROOT / "scripts" / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home_dir = tmp_path / "home"
            xdg_dir = tmp_path / "xdg"
            gemini_dir = tmp_path / "gemini"
            bin_dir = tmp_path / "bin"
            home_dir.mkdir()
            (xdg_dir / "local-ai-orchestrator").mkdir(parents=True)
            cfg_file = xdg_dir / "local-ai-orchestrator" / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "endpoints": {
                            "primary": {"url": "http://127.0.0.1:8080", "api": "openai"},
                            "gpu-box": {"url": "http://192.0.2.50:8080", "api": "openai"},
                        },
                        "roles": {
                            "planner": {
                                "endpoint": "primary",
                                "model": "planner-model",
                                "mode": "read-only",
                                "default_effort": "medium",
                            },
                            "coder": {
                                "endpoint": "gpu-box",
                                "model": "coder-model",
                                "mode": "edit",
                                "default_effort": "high",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "HOME": str(home_dir),
                "XDG_CONFIG_HOME": str(xdg_dir),
                "GEMINI_CONFIG_DIR": str(gemini_dir),
                "LOCAL_AI_BIN_DIR": str(bin_dir),
                "LOCAL_AI_CONFIG": str(cfg_file),
            }

            # 1. Install using --planner-role / --executor-role resolved from config.json.
            proc = subprocess.run(
                [
                    "bash",
                    str(install_sh),
                    "--planner-role",
                    "planner",
                    "--executor-role",
                    "coder",
                    "--max-executor-steps",
                    "20",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + "\n" + proc.stdout)
            plugin_dst = xdg_dir / "opencode" / "plugins" / "orchestrator.js"
            orch_cfg_dst = xdg_dir / "opencode" / "orchestrator.json"
            self.assertTrue(plugin_dst.is_file() and not plugin_dst.is_symlink())
            self.assertTrue(orch_cfg_dst.is_file() and not orch_cfg_dst.is_symlink())
            data = json.loads(orch_cfg_dst.read_text(encoding="utf-8"))
            self.assertEqual(data["planner"], "primary/planner-model#medium")
            self.assertEqual(data["executor"], "gpu-box/coder-model#high")
            self.assertEqual(data["maxExecutorSteps"], 20)

            # 2. Explicit specs update existing orchestrator.json cleanly.
            proc2 = subprocess.run(
                [
                    "bash",
                    str(install_sh),
                    "--planner",
                    "primary/p2#low",
                    "--executor",
                    "gpu-box/e2#high",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr + "\n" + proc2.stdout)
            data2 = json.loads(orch_cfg_dst.read_text(encoding="utf-8"))
            self.assertEqual(data2["planner"], "primary/p2#low")
            self.assertEqual(data2["executor"], "gpu-box/e2#high")
            self.assertEqual(data2["maxExecutorSteps"], 20)

            # 3. Zero-arg re-install preserves existing orchestrator.json.
            proc3 = subprocess.run(
                ["bash", str(install_sh)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc3.returncode, 0, msg=proc3.stderr + "\n" + proc3.stdout)
            data3 = json.loads(orch_cfg_dst.read_text(encoding="utf-8"))
            self.assertEqual(data3["planner"], "primary/p2#low")


if __name__ == "__main__":
    unittest.main()
