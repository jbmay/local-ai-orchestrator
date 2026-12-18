#!/usr/bin/env python3
"""Dynamic async-friendly local orchestrator CLI (``local-ai-orchestrate``)."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    OrchestratorConfig,
    RoleConfig,
    __version__,
    check_role_dispatch_policy,
    load_config,
    resolve_orchestration_plan,
    sanitize_output,
)
from local_ai_runner import (
    prewarm_model,
    resolve_backend,
    resolve_cwd,
    resolve_mcp_command,
    run_worker_backend,
)
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake


def _build_orchestrator_instructions(
    *,
    orch_role: RoleConfig,
    workers: list[dict[str, Any]],
    backend: str,
    ambiguity_policy: str,
    max_steps: int,
    checkpoint_file: Path | None,
    decisions_file: Path | None,
) -> str:
    worker_lines = []
    for item in workers:
        w_role: RoleConfig = item["role"]
        w_ep = item["endpoint"]
        conc = item["effective_concurrency"]
        note = " [shares model with orchestrator]" if item.get("shared_model_with_orchestrator") else ""
        desc = f" — {w_role.description}" if w_role.description else ""
        worker_lines.append(
            f"- `{w_role.name}`: mode={w_role.mode}, endpoint={w_ep.name}, model={w_role.model}, "
            f"max_concurrency={conc}, context_window={w_role.context_window}{note}{desc}"
        )

    edit_roles = [item["role"].name for item in workers if item["role"].mode == "edit"]
    scout_roles = [item["role"].name for item in workers if item["role"].mode == "read-only"]

    if backend == "opencode":
        if len(edit_roles) > 1:
            pool_str = json.dumps(edit_roles)
            dispatch_guide = (
                f"You have BOTH the scoped `local-ai-workers` MCP tools (`local_ai_status`, `run_worker`, `run_parallel_workers`) "
                f"AND the CLI tools (`local-ai-worker`, `local-ai-wave`). To saturate all endpoints concurrently without idle gaps, "
                f"submit disjoint implementation tasks (and intra-wave `depends_on` follow-ups, plus `weight: \"heavy\"|\"normal\"|\"light\"`) "
                f"into a single `run_parallel_workers(roles={pool_str}, tasks=[...])` call (or `local-ai-wave {','.join(edit_roles)} --tasks-file <tasks.json>`). "
                "The EFT work-stealing scheduler automatically routes heavy/ready work to the fastest idle endpoint."
            )
        else:
            dispatch_guide = (
                "You have BOTH the scoped `local-ai-workers` MCP tools (`local_ai_status`, `run_worker`, `run_parallel_workers`) "
                "AND the CLI tools (`local-ai-worker`, `local-ai-wave`). Prefer `run_parallel_workers` with `weight` and intra-wave "
                "`depends_on` DAG links for structured parallel batches, or `local-ai-wave <roles> --tasks-file <tasks.json>` from bash."
            )
    else:
        if len(edit_roles) > 1:
            dispatch_guide = (
                "Dispatch single tasks with `local-ai-worker <role> --dir <dir> \"<prompt>\"` and heterogeneous parallel batches "
                f"across endpoints with `local-ai-wave {','.join(edit_roles)} --tasks-file <tasks.json>` "
                "(JSON array of `{id, prompt, cwd?, weight?, depends_on?}`)."
            )
        else:
            dispatch_guide = (
                "Dispatch child workers via bash using `local-ai-worker <role> --dir <dir> \"<prompt>\"` for single tasks "
                "and `local-ai-wave <role> --tasks-file <tasks.json>` for parallel batches (JSON array of `{id, prompt, cwd?, weight?, depends_on?}`)."
            )
    if len(scout_roles) > 1:
        dispatch_guide += f" For multi-host read-only reconnaissance, pool scout roles too (`{','.join(scout_roles)}`)."

    if ambiguity_policy == "block":
        ambiguity_block = (
            "Ambiguity Policy (`block`):\n"
            "- Do NOT guess on architectural tradeoffs, breaking public-API changes, or conflicting requirements.\n"
            "- If you hit a genuine ambiguity or unresolved blocker, stop speculative edits, update any checkpoint file, "
            "and list concrete blockers under `## Blockers` so the parent `agy` session can resolve them.\n"
            "- Never invoke `agy-delegate`."
        )
    else:
        ambiguity_block = (
            "Ambiguity Policy (`decide`):\n"
            "- Resolve minor and architectural ambiguities pragmatically on your own so the milestone finishes end-to-end.\n"
            "- Record every decision, rationale, and rejected alternative under `## Decisions Made`"
            + (f" AND append it immediately to `{decisions_file}`" if decisions_file else "")
            + ".\n"
            "- Never invoke `agy-delegate`."
        )

    durability_lines: list[str] = []
    if checkpoint_file is not None:
        durability_lines.append(
            f"- Durable checkpoint file (`{checkpoint_file}`): After each completed wave/milestone item, update this file "
            "with completed items, modified files, verification status, and remaining items."
        )
    if decisions_file is not None:
        durability_lines.append(
            f"- Durable decisions log (`{decisions_file}`): Append each non-trivial decision (context, decision, rationale, alternatives) "
            "immediately when made rather than waiting until the end."
        )
    durability_section = ("\nDurable Checkpointing:\n" + "\n".join(durability_lines) + "\n") if durability_lines else ""

    return (
        f"You are an autonomous local orchestrator running on role '{orch_role.name}' ({orch_role.model_spec}).\n\n"
        "Approved Worker Roles (hard-enforced by runtime policy):\n"
        + "\n".join(worker_lines)
        + "\n\nDispatch Mechanism:\n"
        f"- {dispatch_guide}\n"
        "- Group read-only reconnaissance first, then dispatch parallel edit waves with strictly disjoint file ownership.\n"
        "- Respect each worker's `max_concurrency` and `context_window`.\n"
        "- You may run verification commands and make small glue/integration edits directly; never run git commit/push/tag/reset or sudo.\n\n"
        f"{ambiguity_block}\n"
        f"{durability_section}\n"
        f"Step Budget:\n- You have a budget of {max_steps} agent steps. Keep a final step to run full verification and write your report.\n\n"
        "Final Output Format (return ONLY these five Markdown sections):\n"
        "## Completed\n## Files Changed\n## Decisions Made\n## Verification\n## Blockers"
    )


def _build_orchestrator_prompt(
    *,
    prompt: str,
    spec_file: Path | None,
    checkpoint_file: Path | None,
    decisions_file: Path | None,
    runtime_instructions: str | None = None,
) -> str:
    parts: list[str] = []
    if runtime_instructions:
        parts.append(f"### Orchestration Policy & Approved Workers\n\n{runtime_instructions}")
    if spec_file is not None:
        spec_text = sanitize_output(spec_file.read_text(encoding="utf-8", errors="replace"), max_chars=24000)
        parts.append(f"### Specification File: {spec_file}\n\n{spec_text}")
    if prompt.strip():
        parts.append(f"### Task Instructions\n\n{prompt.strip()}")
    if checkpoint_file is not None:
        parts.append(f"Checkpoint file path: `{checkpoint_file}`")
    if decisions_file is not None:
        parts.append(f"Decisions file path: `{decisions_file}`")
    parts.append(
        "Return ONLY five concise Markdown sections:\n"
        "## Completed\n## Files Changed\n## Decisions Made\n## Verification\n## Blockers"
    )
    return "\n\n".join(parts)


def _git_status_short(cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or "(clean)"
        return f"(git status exited {proc.returncode})"
    except Exception as exc:  # noqa: BLE001
        return f"(unavailable: {exc})"


def _build_partial_handoff_report(
    store: SessionStore,
    session_id: str,
    cwd: Path,
    base_output: str,
    cancelled_children: list[str],
    checkpoint_file: Path | None,
    decisions_file: Path | None,
    reason: str,
) -> str:
    children = store.list_children(session_id)
    child_lines: list[str] = []
    for ch in children:
        label = ch.get("task_id") or ch.get("session_id")
        dur = ch.get("duration_s")
        dur_str = f"{dur}s" if dur is not None else "n/a"
        child_lines.append(
            f"- {label} (`{ch['session_id']}`): role={ch['role']}, status={ch['status']}, duration={dur_str}"
        )
    if not child_lines:
        child_lines.append("- No child worker sessions were recorded.")

    files_summary = _git_status_short(cwd)
    notes: list[str] = [f"Orchestrator interrupted ({reason})."]
    if cancelled_children:
        notes.append(f"Cascade-cancelled {len(cancelled_children)} active child session(s): {', '.join(cancelled_children)}.")
    if checkpoint_file is not None:
        notes.append(f"Checkpoint file: {checkpoint_file}")
    if decisions_file is not None:
        notes.append(f"Decisions file: {decisions_file}")

    sections = [
        "## Completed\n" + "\n".join(child_lines),
        f"## Files Changed\n```text\n{files_summary}\n```",
        "## Decisions Made\n- Review decisions file (if configured) and partial orchestrator output below.",
        f"## Verification\n- Partial / interrupted ({reason}).\n\n### Orchestrator Partial Output\n{base_output}",
        "## Blockers\n" + "\n".join(f"- {n}" for n in notes),
    ]
    return "\n\n".join(sections)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-ai-orchestrate",
        description="Run a dynamically composed local orchestrator over approved worker roles.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--orchestrator", required=True, help="Configured role name to act as orchestrator.")
    parser.add_argument(
        "--workers",
        action="append",
        required=True,
        help="Comma-separated worker role specs (role or role:slots); may be repeated.",
    )
    parser.add_argument("--dir", default=".", help="Working directory (default: current directory).")
    parser.add_argument("--spec-file", type=Path, default=None, help="Optional milestone/architecture spec Markdown file.")
    parser.add_argument(
        "--ambiguity-policy",
        choices=("decide", "block"),
        default="decide",
        help="How to handle ambiguities ('decide' autonomously with durable notes, or 'block' to wake agy).",
    )
    parser.add_argument("--decisions-file", type=Path, default=None, help="Optional durable decisions Markdown path.")
    parser.add_argument("--checkpoint-file", type=Path, default=None, help="Optional durable checkpoint Markdown path.")
    parser.add_argument("--effort", choices=EFFORT_LEVELS, default=None, help="Reasoning effort override.")
    parser.add_argument("--backend", choices=BACKENDS, default=None, help="Execution backend override.")
    parser.add_argument(
        "--timeout",
        type=int,
        default=0,
        help="Optional wall-clock timeout in seconds (0 disables wall-clock kill; bounded by --max-steps).",
    )
    parser.add_argument("--max-steps", type=int, default=100, help="Maximum orchestrator agent steps (default: 100).")
    parser.add_argument(
        "--allow-model-thrash",
        action="store_true",
        help="Allow mixing different models on the same mutually_exclusive_models endpoint.",
    )
    parser.add_argument("--no-wake", action="store_true", help="Skip endpoint wake pre-flight.")
    parser.add_argument("prompt", nargs="*", help="Task prompt (optional when --spec-file or stdin is provided).")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if cfg.load_error:
        print(cfg.load_error, file=sys.stderr)
        return 2

    depth_err = check_role_dispatch_policy(args.orchestrator, is_orchestrator=True)
    if depth_err:
        print(depth_err, file=sys.stderr)
        return 2

    plan, plan_err = resolve_orchestration_plan(
        cfg,
        args.orchestrator,
        args.workers,
        allow_model_thrash=args.allow_model_thrash,
    )
    if plan_err or plan is None:
        print(plan_err or "Invalid orchestration plan.", file=sys.stderr)
        return 2

    cwd, cwd_err = resolve_cwd(args.dir)
    if cwd_err or cwd is None:
        print(cwd_err or "Invalid directory.", file=sys.stderr)
        return 2

    spec_file: Path | None = None
    if args.spec_file is not None:
        candidate = args.spec_file.expanduser()
        if not candidate.is_absolute():
            candidate = (cwd / candidate).resolve()
        if not candidate.is_file():
            print(f"Specification file not found: {candidate}", file=sys.stderr)
            return 2
        spec_file = candidate

    prompt_text = " ".join(args.prompt).strip() if args.prompt else ""
    if not prompt_text and not sys.stdin.isatty():
        prompt_text = sys.stdin.read().strip()
    if not prompt_text and spec_file is None:
        parser.error("Provide a prompt, --spec-file, or stdin input.")

    backend, backend_err = resolve_backend(args.backend, default=cfg.default_backend)
    if backend_err or backend is None:
        print(backend_err or "Invalid backend.", file=sys.stderr)
        return 2

    orch_base_role: RoleConfig = plan["orchestrator_role"]
    orch_endpoint = plan["orchestrator_endpoint"]
    effort = args.effort or orch_base_role.default_effort
    max_steps = max(5, int(args.max_steps))
    timeout_seconds: int | None = int(args.timeout) if args.timeout and int(args.timeout) > 0 else None

    decisions_file = args.decisions_file.expanduser() if args.decisions_file is not None else None
    checkpoint_file = args.checkpoint_file.expanduser() if args.checkpoint_file is not None else None

    dyn_instructions = _build_orchestrator_instructions(
        orch_role=orch_base_role,
        workers=plan["workers"],
        backend=backend,
        ambiguity_policy=args.ambiguity_policy,
        max_steps=max_steps,
        checkpoint_file=checkpoint_file,
        decisions_file=decisions_file,
    )
    orch_role = replace(
        orch_base_role,
        mode="edit",
        opencode_agent="local-orchestrator",
        max_steps=max_steps,
        system_instructions=dyn_instructions,
    )
    full_prompt = _build_orchestrator_prompt(
        prompt=prompt_text,
        spec_file=spec_file,
        checkpoint_file=checkpoint_file,
        decisions_file=decisions_file,
        runtime_instructions=dyn_instructions if backend == "opencode" else None,
    )

    store = SessionStore(
        cfg.state_db,
        max_finished_rows=cfg.dashboard.max_finished_rows,
        host_id=cfg.dashboard.host_id,
        max_event_bytes=cfg.dashboard.max_session_event_bytes,
        dashboard=cfg.dashboard,
    )
    started_mono = time.monotonic()
    session_id, handle = store.register(
        tool="orchestrate",
        role=orch_role,
        endpoint=orch_endpoint,
        backend=backend,
        cwd=cwd,
        prompt=prompt_text or f"Implement spec {spec_file}",
        effort=effort,
        phase="starting",
    )
    finished = False

    def _on_sigterm(_signum: int, _frame: object) -> None:
        store.cancel(session_id, cascade=True)

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        if not args.no_wake and orch_endpoint.wake is not None:
            store.update_phase(session_id, "waking")
            wake_ok, wake_msg = ensure_endpoint_awake(orch_endpoint)
            if not wake_ok:
                err_msg = f"Wake pre-flight failed: {wake_msg}"
                store.finish(
                    session_id,
                    ok=False,
                    exit_code=1,
                    duration_s=round(time.monotonic() - started_mono, 2),
                    output=err_msg,
                )
                finished = True
                print(err_msg, file=sys.stderr)
                return 1

        store.update_phase(session_id, "prewarming")
        warm_ok, warm_msg = prewarm_model(
            orch_endpoint,
            orch_role.model,
            min(cfg.prewarm_timeout_seconds, cfg.max_timeout_seconds),
        )
        if not warm_ok:
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output=warm_msg,
            )
            finished = True
            print(warm_msg, file=sys.stderr)
            return 1

        child_env = {
            "LOCAL_AI_ORCHESTRATOR_DEPTH": "1",
            "LOCAL_AI_PARENT_SESSION_ID": session_id,
            "LOCAL_AI_ALLOWED_ROLES": ",".join(plan["allowed_roles"]),
            "LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES": json.dumps(
                plan["concurrency_overrides"], separators=(",", ":")
            ),
            "LOCAL_AI_CONFIG": str(cfg.config_path),
            "LOCAL_AI_STATE_DB": str(cfg.state_db),
        }
        opencode_extra_config = {
            "agent": {"local-orchestrator": {"steps": max_steps}},
            "mcp": {
                "local-ai-workers": {
                    "type": "local",
                    "command": resolve_mcp_command(),
                    "enabled": True,
                    "environment": child_env,
                }
            },
        }

        store.update_phase(session_id, "running")
        result = run_worker_backend(
            backend=backend,
            role=orch_role,
            endpoint=orch_endpoint,
            prompt=full_prompt,
            cwd=cwd,
            effort=effort,
            timeout_seconds=timeout_seconds,
            max_output_chars=max(cfg.max_output_chars, 24000),
            provider_timeout_seconds=cfg.provider_timeout_seconds,
            cancel_event=handle.cancel_event,
            on_process_start=lambda pid, cb, s=session_id: store.attach_process(s, pid, cb),
            on_event=lambda et, pl, s=session_id: store.append_event(s, et, pl),
            extra_env=child_env,
            opencode_extra_config=opencode_extra_config,
            raw_prompt=True,
            is_orchestrator=True,
        )

        output_text = str(result["output"])
        exit_code = int(result["exit_code"])
        was_cancelled = bool(result.get("cancelled", False))
        if exit_code == 124 or was_cancelled:
            cancelled_children = store.cancel_children(session_id)
            reason = "cancelled" if was_cancelled else f"timed out after {timeout_seconds}s"
            output_text = _build_partial_handoff_report(
                store,
                session_id,
                cwd,
                output_text,
                cancelled_children,
                checkpoint_file,
                decisions_file,
                reason,
            )

        store.finish(
            session_id,
            ok=bool(result["ok"]),
            exit_code=exit_code,
            duration_s=float(result["duration_s"]),
            output=output_text,
            metrics=result.get("metrics"),
            cancelled=was_cancelled,
        )
        finished = True
        print(f"[orchestrator | session={session_id} | role={orch_role.name} | workers={','.join(plan['allowed_roles'])}]\n\n{output_text}")
        return 0 if result["ok"] else (exit_code or 1)
    except KeyboardInterrupt:
        store.cancel(session_id, cascade=True)
        cancelled_children = store.cancel_children(session_id)
        report = _build_partial_handoff_report(
            store,
            session_id,
            cwd,
            "Interrupted by user (SIGINT).",
            cancelled_children,
            checkpoint_file,
            decisions_file,
            "interrupted by SIGINT",
        )
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=130,
                duration_s=round(time.monotonic() - started_mono, 2),
                output=report,
                cancelled=True,
            )
            finished = True
        print(report)
        return 130
    except Exception as exc:  # noqa: BLE001
        store.cancel_children(session_id)
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output=f"Orchestrator execution failed unexpectedly: {exc}",
            )
            finished = True
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if not finished:
            store.cancel_children(session_id)
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output="Orchestrator execution aborted unexpectedly.",
            )
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
