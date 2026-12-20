#!/usr/bin/env python3
"""Generic CLI runner for local-ai-orchestrator roles (usable from shell, Pi, or OpenCode)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    __version__,
    allowed_roles_from_env,
    check_role_dispatch_policy,
    effective_role_concurrency,
    load_config,
)
from local_ai_runner import (
    build_status_report,
    prewarm_model,
    resolve_backend,
    resolve_cwd,
    run_worker_backend,
)
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-ai-worker",
        description="Run a configured local-ai-orchestrator role from the command line.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--list-roles", action="store_true", help="List configured roles and exit.")
    parser.add_argument("--status", action="store_true", help="Print live JSON status report and exit.")
    parser.add_argument("--dir", default=".", help="Working directory (default: current directory).")
    parser.add_argument("--effort", choices=EFFORT_LEVELS, default=None, help="Reasoning effort override.")
    parser.add_argument("--backend", choices=BACKENDS, default=None, help="Execution backend override.")
    parser.add_argument("--timeout", type=int, default=None, help="Execution timeout in seconds.")
    parser.add_argument("--no-wake", action="store_true", help="Skip endpoint wake pre-flight.")
    parser.add_argument("--parent-session-id", default=None, help="Optional parent caller/orchestrator session ID.")
    parser.add_argument("--project", default=None, help="Optional project tag for dashboard filtering.")
    parser.add_argument("role", nargs="?", default=None, help="Configured role name from config.json.")
    parser.add_argument("prompt", nargs="*", help="Prompt text (or pass via stdin).")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.status:
        report = build_status_report(cfg)
        if cfg.dashboard.push_url:
            store = SessionStore(
                cfg.state_db,
                max_finished_rows=cfg.dashboard.max_finished_rows,
                host_id=cfg.dashboard.host_id,
                max_event_bytes=cfg.dashboard.max_session_event_bytes,
                dashboard=cfg.dashboard,
            )
            try:
                store.report_endpoints(report["endpoints"])
            finally:
                store.close()
        print(json.dumps(report, indent=2))
        return 0 if cfg.load_error is None else 1

    if args.list_roles:
        if cfg.load_error:
            print(cfg.load_error, file=sys.stderr)
            return 1
        if not cfg.roles:
            print(f"No roles configured in {cfg.config_path}.", file=sys.stderr)
            return 1
        allowed = allowed_roles_from_env()
        print("ROLE\tMODE\tENDPOINT\tMODEL\tCONCURRENCY\tCONTEXT")
        for role in cfg.roles.values():
            if allowed is not None and role.name not in allowed:
                continue
            print(
                f"{role.name}\t{role.mode}\t{role.endpoint}\t{role.model}\t"
                f"{effective_role_concurrency(role)}\t{role.context_window}"
            )
        return 0

    if not args.role:
        parser.error("ROLE is required unless --list-roles or --status is passed.")

    policy_err = check_role_dispatch_policy(args.role)
    if policy_err:
        print(policy_err, file=sys.stderr)
        return 2

    role, endpoint, role_err = cfg.get_role(args.role)
    if role_err or role is None or endpoint is None:
        print(role_err or "Invalid role.", file=sys.stderr)
        return 2

    if args.prompt:
        prompt = " ".join(args.prompt).strip()
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read().strip()
    else:
        parser.error("Prompt is required via arguments or stdin.")

    if not prompt:
        print("Prompt must not be empty.", file=sys.stderr)
        return 2

    cwd, cwd_err = resolve_cwd(args.dir)
    if cwd_err or cwd is None:
        print(cwd_err or "Invalid directory.", file=sys.stderr)
        return 2

    backend, backend_err = resolve_backend(args.backend, default=cfg.default_backend)
    if backend_err or backend is None:
        print(backend_err or "Invalid backend.", file=sys.stderr)
        return 2

    effort = args.effort or role.default_effort
    default_timeout = role.timeout_seconds or cfg.default_timeout_seconds
    timeout_seconds = max(
        30,
        min(args.timeout if args.timeout is not None else default_timeout, cfg.max_timeout_seconds),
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
        tool="cli",
        role=role,
        endpoint=endpoint,
        backend=backend,
        cwd=cwd,
        prompt=prompt,
        effort=effort,
        phase="starting",
        parent_session_id=(
            args.parent_session_id.strip()
            if isinstance(args.parent_session_id, str) and args.parent_session_id.strip()
            else None
        ),
        project=args.project.strip() if isinstance(args.project, str) and args.project.strip() else None,
    )
    finished = False

    try:
        if not args.no_wake and endpoint.wake is not None:
            store.update_phase(session_id, "waking")
            wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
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
            endpoint,
            role.model,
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

        store.update_phase(session_id, "running")
        result = run_worker_backend(
            backend=backend,
            role=role,
            endpoint=endpoint,
            prompt=prompt,
            cwd=cwd,
            effort=effort,
            timeout_seconds=timeout_seconds,
            max_output_chars=cfg.max_output_chars,
            provider_timeout_seconds=cfg.provider_timeout_seconds,
            cancel_event=handle.cancel_event,
            on_process_start=lambda pid, cb, s=session_id: store.attach_process(s, pid, cb),
            on_event=lambda et, pl, s=session_id: store.append_event(s, et, pl),
        )
        store.finish(
            session_id,
            ok=bool(result["ok"]),
            exit_code=int(result["exit_code"]),
            duration_s=float(result["duration_s"]),
            output=str(result["output"]),
            metrics=result.get("metrics"),
            cancelled=bool(result.get("cancelled", False)),
        )
        finished = True
        print(result["output"])
        return 0 if result["ok"] else (int(result["exit_code"]) or 1)
    except KeyboardInterrupt:
        store.cancel(session_id)
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=130,
                duration_s=round(time.monotonic() - started_mono, 2),
                output="Interrupted by user (SIGINT).",
                cancelled=True,
            )
            finished = True
        return 130
    except Exception as exc:  # noqa: BLE001
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output=f"CLI execution failed unexpectedly: {exc}",
            )
            finished = True
        raise
    finally:
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output="CLI execution aborted unexpectedly.",
            )
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
