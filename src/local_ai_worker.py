#!/usr/bin/env python3
"""Generic CLI runner for local-ai-orchestrator roles (usable from shell, Pi, or OpenCode)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from local_ai_config import BACKENDS, EFFORT_LEVELS, __version__, load_config
from local_ai_runner import (
    build_status_report,
    prewarm_model,
    resolve_backend,
    resolve_cwd,
    run_worker_backend,
)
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
    parser.add_argument("role", nargs="?", default=None, help="Configured role name from config.json.")
    parser.add_argument("prompt", nargs="*", help="Prompt text (or pass via stdin).")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.status:
        print(json.dumps(build_status_report(cfg), indent=2))
        return 0 if cfg.load_error is None else 1

    if args.list_roles:
        if cfg.load_error:
            print(cfg.load_error, file=sys.stderr)
            return 1
        if not cfg.roles:
            print(f"No roles configured in {cfg.config_path}.", file=sys.stderr)
            return 1
        print("ROLE\tMODE\tENDPOINT\tMODEL\tCONCURRENCY\tCONTEXT")
        for role in cfg.roles.values():
            print(
                f"{role.name}\t{role.mode}\t{role.endpoint}\t{role.model}\t"
                f"{role.max_concurrency}\t{role.context_window}"
            )
        return 0

    if not args.role:
        parser.error("ROLE is required unless --list-roles or --status is passed.")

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

    if not args.no_wake and endpoint.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
        if not wake_ok:
            print(f"Wake pre-flight failed: {wake_msg}", file=sys.stderr)
            return 1

    warm_ok, warm_msg = prewarm_model(
        endpoint,
        role.model,
        min(cfg.prewarm_timeout_seconds, cfg.max_timeout_seconds),
    )
    if not warm_ok:
        print(warm_msg, file=sys.stderr)
        return 1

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
    )
    print(result["output"])
    return 0 if result["ok"] else (int(result["exit_code"]) or 1)


if __name__ == "__main__":
    raise SystemExit(main())
