#!/usr/bin/env python3
"""Generic stdio MCP server for delegating work to local/LAN OpenAI-compatible AI workers.

Reads topology (endpoints, wake hooks, and worker roles) from
``~/.config/local-ai-orchestrator/config.json`` (or ``LOCAL_AI_CONFIG``).

Exposes four hardware-agnostic MCP tools:
  - ``local_ai_status``
  - ``run_worker``
  - ``run_parallel_workers``
  - ``wake_endpoint``
"""

from __future__ import annotations

import atexit
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

from local_ai_benchmark import BENCHMARK_MODES, run_role_benchmark
from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    TASK_WEIGHTS,
    OrchestratorConfig,
    __version__,
    allowed_roles_from_env,
    check_role_dispatch_policy,
    effective_role_concurrency,
    load_config,
    sanitize_output,
)
from local_ai_runner import (
    build_status_report,
    prewarm_model,
    resolve_backend,
    resolve_cwd,
    run_worker_backend,
)
from local_ai_sessions import SessionStore
from local_ai_wake import endpoint_wake_status, ensure_endpoint_awake
from local_ai_wave import execute_parallel_wave, format_metrics_summary

# Dedicated stream and lock for MCP JSON-RPC stdout framing so in-process SDK
# code and concurrent request threads cannot corrupt stdout.
_RPC_OUT = sys.stdout
_RPC_LOCK = threading.Lock()
_CFG_LOCK = threading.Lock()
_CACHED_CFG: OrchestratorConfig | None = None
_CACHED_MTIME: float | None = None

_STORE_LOCK = threading.Lock()
_STORES: dict[Path, SessionStore] = {}


def get_session_store(cfg: OrchestratorConfig) -> SessionStore:
    db_path = cfg.state_db.expanduser()
    with _STORE_LOCK:
        store = _STORES.get(db_path)
        if store is None:
            store = SessionStore(
                db_path,
                max_finished_rows=cfg.dashboard.max_finished_rows,
                host_id=cfg.dashboard.host_id,
                max_event_bytes=cfg.dashboard.max_session_event_bytes,
                dashboard=cfg.dashboard,
            )
            _STORES[db_path] = store
        return store


def _close_all_stores() -> None:
    with _STORE_LOCK:
        stores = list(_STORES.values())
        _STORES.clear()
    for store in stores:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(_close_all_stores)


def get_config() -> OrchestratorConfig:
    """Load config.json, reloading automatically whenever its mtime changes."""
    global _CACHED_CFG, _CACHED_MTIME
    with _CFG_LOCK:
        probe_cfg = _CACHED_CFG
        if probe_cfg is not None:
            try:
                mtime: float | None = probe_cfg.config_path.stat().st_mtime
            except OSError:
                mtime = None
            if mtime == _CACHED_MTIME:
                return probe_cfg
        cfg = load_config()
        try:
            _CACHED_MTIME = cfg.config_path.stat().st_mtime if cfg.exists else None
        except OSError:
            _CACHED_MTIME = None
        _CACHED_CFG = cfg
        return cfg


def build_tools_schema(cfg: OrchestratorConfig) -> list[dict[str, Any]]:
    backend_prop = {
        "type": "string",
        "enum": list(BACKENDS),
        "description": f"Sub-agent execution backend (defaults to config/LOCAL_AI_BACKEND, currently '{cfg.default_backend}').",
    }

    allowed = allowed_roles_from_env()
    role_names = [
        name for name in sorted(cfg.roles) if allowed is None or name in allowed
    ]
    role_summary = (
        "; ".join(
            f"{r.name} ({r.mode}, endpoint={r.endpoint}, model={r.model}, max_concurrency={effective_role_concurrency(r)})"
            for r in (cfg.roles[name] for name in role_names)
        )
        if role_names
        else "no roles configured yet — call local_ai_status for config path"
    )
    role_prop: dict[str, Any] = {
        "type": "string",
        "description": f"Configured worker role name. Available: {role_summary}.",
    }
    if role_names:
        role_prop["enum"] = role_names

    endpoint_names = sorted(cfg.endpoints)
    wakeable = [name for name in endpoint_names if cfg.endpoints[name].wake is not None]
    ep_prop: dict[str, Any] = {
        "type": "string",
        "description": (
            f"Configured endpoint name (wake-enabled: {', '.join(wakeable) or 'none'}; "
            f"all: {', '.join(endpoint_names) or 'none'})."
        ),
    }
    if endpoint_names:
        ep_prop["enum"] = endpoint_names

    return [
        {
            "name": "local_ai_status",
            "description": (
                "Inspect configured local AI endpoints, live loaded/available models, "
                "mutual-exclusivity flags, wake capabilities, roles, available sub-agent backends, "
                "and durable SQLite worker session tracking (sessions.active for running or orphaned workers, "
                "plus sessions.recent with output previews and metrics). "
                "Call immediately after any MCP timeout or disconnect, and use worker_session(action='list'|'attach'|'cancel') "
                "to inspect, reconnect to, or stop orphaned sessions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "run_worker",
            "description": (
                "Run a single scoped local AI worker or read-only scout for any configured role, "
                "handling optional endpoint wake and model pre-warming automatically. "
                "Note: a client-side MCP timeout or disconnect does NOT cancel an in-flight server-side worker; "
                "always call local_ai_status or worker_session(action='list'|'attach'|'cancel') "
                "(and check git status) before spawning a replacement worker on overlapping files. "
                f"Configured roles: {role_summary}."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "role": role_prop,
                    "prompt": {
                        "type": "string",
                        "description": "Scoped task or diagnostic prompt specifying target files/resources and verification evidence.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Working directory for execution (defaults to current working directory).",
                    },
                    "backend": backend_prop,
                    "reasoning_effort": {
                        "type": "string",
                        "enum": list(EFFORT_LEVELS),
                        "description": "Reasoning effort level (defaults to the role's default_effort).",
                    },
                    "wake": {
                        "type": "boolean",
                        "default": True,
                        "description": "Wake the role's endpoint before running if a wake hook is configured.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": cfg.max_timeout_seconds,
                        "default": cfg.default_timeout_seconds,
                        "description": (
                            f"Execution timeout in seconds (default {cfg.default_timeout_seconds}s, "
                            f"max {cfg.max_timeout_seconds}s)."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": "Optional project tag for dashboard filtering (defaults to git/cwd root name).",
                    },
                    "parent_session_id": {
                        "type": "string",
                        "description": "Optional parent agy conversation or orchestrator session ID for dashboard grouping.",
                    },
                },
                "required": ["role", "prompt"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_parallel_workers",
            "description": (
                "Wake and pre-warm one or more roles across endpoints concurrently, then execute a shared "
                "work-stealing wave of disjoint tasks (with EFT speed-aware slot admission and intra-wave depends_on DAGs). "
                "Pass 'roles' (or single 'role') to saturate heterogeneous endpoints from a single MCP call. "
                "Note: a client-side MCP timeout or disconnect does NOT cancel in-flight server-side workers; "
                "always call local_ai_status or worker_session(action='list'|'attach'|'cancel') "
                "(and check git status) before spawning replacement workers on overlapping files."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "role": role_prop,
                    "roles": {
                        "type": "array",
                        "minItems": 1,
                        "items": role_prop,
                        "description": (
                            "Heterogeneous pool of worker roles across distinct endpoints (or same model on one endpoint) "
                            "driven concurrently from a shared work-stealing queue."
                        ),
                    },
                    "role_concurrency": {
                        "type": "object",
                        "additionalProperties": {"type": "integer", "minimum": 1, "maximum": 32},
                        "description": "Optional per-role concurrency caps (clamped to each role's configured max_concurrency).",
                    },
                    "tasks": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Disjoint tasks (and optional intra-wave depends_on DAG) to execute in parallel.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "Short unique task identifier (required when referenced by depends_on)."},
                                "prompt": {
                                    "type": "string",
                                    "description": "Bounded task prompt naming owned files and verification commands.",
                                },
                                "cwd": {"type": "string", "description": "Optional working directory."},
                                "backend": backend_prop,
                                "reasoning_effort": {
                                    "type": "string",
                                    "enum": list(EFFORT_LEVELS),
                                },
                                "weight": {
                                    "type": "string",
                                    "enum": list(TASK_WEIGHTS),
                                    "default": "normal",
                                    "description": "Relative size hint ('heavy', 'normal', 'light') for Longest-Processing-Time-First scheduling.",
                                },
                                "depends_on": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Optional list of sibling task IDs in this wave that must succeed before this task enters the queue.",
                                },
                            },
                            "required": ["prompt"],
                            "additionalProperties": False,
                        },
                    },
                    "backend": backend_prop,
                    "max_concurrency": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 32,
                        "description": "Optional concurrency cap (clamped to the role's configured max_concurrency, or total pool slots).",
                    },
                    "wake": {
                        "type": "boolean",
                        "default": True,
                        "description": "Wake the role's endpoint before running if a wake hook is configured.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": cfg.max_timeout_seconds,
                        "default": cfg.default_timeout_seconds,
                        "description": (
                            f"Per-task timeout in seconds (default {cfg.default_timeout_seconds}s, "
                            f"max {cfg.max_timeout_seconds}s)."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": "Optional project tag for dashboard filtering (defaults to git/cwd root name).",
                    },
                    "parent_session_id": {
                        "type": "string",
                        "description": "Optional parent agy conversation or orchestrator session ID for dashboard grouping.",
                    },
                },
                "required": ["tasks"],
                "additionalProperties": False,
            },
        },
        {
            "name": "wake_endpoint",
            "description": "Check reachability/wake status or wake any configured endpoint with a wake hook.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "endpoint": ep_prop,
                    "action": {
                        "type": "string",
                        "enum": ["ensure", "status"],
                        "default": "ensure",
                    },
                },
                "required": ["endpoint"],
                "additionalProperties": False,
            },
        },
        {
            "name": "worker_session",
            "description": (
                "List, reconnect to (attach/wait for full output and metrics), or cancel active, orphaned, "
                "or recently finished worker sessions stored in the durable SQLite session database. "
                "Use after a client-side MCP timeout or disconnect to recover finished output or stop a stuck worker."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "attach", "cancel"],
                        "description": "'list' active/recent sessions, 'attach' to wait/retrieve full output, or 'cancel' a running/orphaned worker.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Target session_id (required for 'attach' and 'cancel').",
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": cfg.max_timeout_seconds,
                        "default": min(120, cfg.default_timeout_seconds),
                        "description": "Maximum seconds for 'attach' to wait for an active session to complete (0 polls immediately).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 15,
                        "description": "Maximum recent finished sessions returned by 'list'.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        {
            "name": "benchmark_roles",
            "description": (
                "Run an out-of-band baseline benchmark across configured roles to measure tok/s, "
                "scaled 1-slot task duration, and optional multi-slot contention, seeding SQLite EWMA stats "
                "for dynamic EFT scheduling and dashboard visibility."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "roles": {
                        "type": "array",
                        "minItems": 1,
                        "items": role_prop,
                        "description": "Subset of role names to benchmark (defaults to all configured roles).",
                    },
                    "mode": {
                        "type": "string",
                        "enum": list(BENCHMARK_MODES),
                        "default": "api",
                        "description": "'api' runs fast direct /v1/chat/completions probes; 'worker' runs a small read-only harness task.",
                    },
                    "samples": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "default": 1,
                        "description": "Sequential probe samples per role (api mode).",
                    },
                    "max_tokens": {
                        "type": "integer",
                        "minimum": 64,
                        "maximum": 2048,
                        "default": 384,
                        "description": "Maximum completion tokens per API probe.",
                    },
                    "baseline_task_tokens": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 20000,
                        "default": 4000,
                        "description": "Representative task token volume used to scale measured tok/s into seeded D(1) seconds.",
                    },
                    "test_concurrency": {
                        "type": "boolean",
                        "default": True,
                        "description": "Sweep concurrency k=1..max_concurrency on multi-slot roles to measure real per-k tok/s curves.",
                    },
                    "backend": backend_prop,
                    "wake": {
                        "type": "boolean",
                        "default": True,
                        "description": "Wake endpoints before benchmarking if configured.",
                    },
                    "seed_store": {
                        "type": "boolean",
                        "default": True,
                        "description": "Record seeded baseline samples in SQLite so EFT scheduling uses them immediately.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": cfg.max_timeout_seconds,
                        "default": 180,
                        "description": "Per-probe timeout in seconds.",
                    },
                    "context_sizes": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 16,
                        "items": {"type": "integer", "minimum": 0, "maximum": 2097152},
                        "description": "Optional list of target prompt context sizes in tokens to sweep (e.g. [0, 8192, 32768]). Defaults to [0] (short prompt).",
                    },
                    "cache_bust": {
                        "type": "boolean",
                        "default": True,
                        "description": "Prepend a unique nonce per probe so KV prefix caching does not skew prefill measurements.",
                    },
                },
                "additionalProperties": False,
            },
        },
    ]


def _format_worker_header(
    *,
    role_name: str,
    session_id: str,
    backend: str,
    endpoint_name: str,
    model_spec: str,
    effort: str,
    exit_code: int | None,
    duration_s: float | None,
    metrics: dict[str, Any] | None,
    status: str | None = None,
) -> str:
    metrics_str = format_metrics_summary(metrics)
    metrics_suffix = f" | {metrics_str}" if metrics_str else ""
    status_part = f" | status={status}" if status else ""
    dur_part = f"{duration_s}s" if duration_s is not None else "n/a"
    return (
        f"[{role_name} | session={session_id}{status_part} | backend={backend} | endpoint={endpoint_name} "
        f"| model={model_spec} | effort={effort} | exit={exit_code} | duration={dur_part}{metrics_suffix}]"
    )


def tool_local_ai_status(cfg: OrchestratorConfig, _args: dict[str, Any]) -> tuple[bool, str]:
    report = build_status_report(cfg)
    allowed = allowed_roles_from_env()
    if allowed is not None and isinstance(report.get("roles"), dict):
        report["roles"] = {
            r_name: {
                **r_info,
                "max_concurrency": effective_role_concurrency(cfg.roles[r_name]),
            }
            for r_name, r_info in report["roles"].items()
            if r_name in allowed and r_name in cfg.roles
        }
    store = get_session_store(cfg)
    roles_dict = report.get("roles")
    if isinstance(roles_dict, dict) and roles_dict:
        contention_by_role = {
            r_name: cfg.endpoints[cfg.roles[r_name].endpoint].contention_factor
            for r_name in roles_dict
            if r_name in cfg.roles and cfg.roles[r_name].endpoint in cfg.endpoints
        }
        perf_stats = store.get_role_perf_stats(
            list(roles_dict.keys()),
            contention_by_role=contention_by_role,
        )
        for r_name, r_info in roles_dict.items():
            if isinstance(r_info, dict):
                r_info["observed_perf"] = perf_stats.get(
                    r_name, {"samples": 0, "ewma_duration_s": None, "ewma_tok_s": None}
                )
    store.report_endpoints(report["endpoints"])
    report["sessions"] = store.snapshot()
    return cfg.load_error is None, json.dumps(report, indent=2)


def tool_run_worker(cfg: OrchestratorConfig, args: dict[str, Any]) -> tuple[bool, str]:
    role_name = args.get("role")
    if not isinstance(role_name, str) or not role_name.strip():
        return False, "Missing required non-empty 'role' argument."
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return False, "Missing required non-empty 'prompt' argument."

    policy_err = check_role_dispatch_policy(role_name.strip())
    if policy_err:
        return False, policy_err

    role, endpoint, role_err = cfg.get_role(role_name.strip())
    if role_err or role is None or endpoint is None:
        return False, role_err or "Invalid role."

    cwd, cwd_err = resolve_cwd(args.get("cwd"))
    if cwd_err or cwd is None:
        return False, cwd_err or "Invalid working directory."

    backend, backend_err = resolve_backend(args.get("backend"), default=cfg.default_backend)
    if backend_err or backend is None:
        return False, backend_err or "Invalid backend."

    effort = str(args.get("reasoning_effort") or role.default_effort)
    wake = bool(args.get("wake", True))
    default_timeout = role.timeout_seconds or cfg.default_timeout_seconds
    raw_timeout = args.get("timeout_seconds")
    timeout_seconds = max(
        30,
        min(int(raw_timeout) if raw_timeout is not None else default_timeout, cfg.max_timeout_seconds),
    )

    store = get_session_store(cfg)
    started_mono = time.monotonic()
    session_id, handle = store.register(
        tool="run_worker",
        role=role,
        endpoint=endpoint,
        backend=backend,
        cwd=cwd,
        prompt=prompt,
        effort=effort,
        phase="starting",
        parent_session_id=str(args["parent_session_id"]).strip() if isinstance(args.get("parent_session_id"), str) and args["parent_session_id"].strip() else None,
        project=str(args["project"]).strip() if isinstance(args.get("project"), str) and args["project"].strip() else None,
    )
    finished = False

    try:
        if wake and endpoint.wake is not None:
            store.update_phase(session_id, "waking")
            wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
            if not wake_ok:
                err_msg = f"Endpoint '{endpoint.name}' wake pre-flight failed:\n{wake_msg}"
                store.finish(
                    session_id,
                    ok=False,
                    exit_code=1,
                    duration_s=round(time.monotonic() - started_mono, 2),
                    output=err_msg,
                )
                finished = True
                return False, err_msg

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
            return False, warm_msg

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

        header = _format_worker_header(
            role_name=role.name,
            session_id=session_id,
            backend=backend,
            endpoint_name=endpoint.name,
            model_spec=role.model_spec,
            effort=effort,
            exit_code=int(result["exit_code"]),
            duration_s=float(result["duration_s"]),
            metrics=result.get("metrics"),
        )
        return result["ok"], f"{header}\n\n{result['output']}"
    except Exception as exc:  # noqa: BLE001
        if not finished:
            store.finish(
                session_id,
                ok=False,
                exit_code=1,
                duration_s=round(time.monotonic() - started_mono, 2),
                output=f"Worker execution failed unexpectedly: {exc}",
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
                output="Worker execution aborted unexpectedly.",
            )


def tool_run_parallel_workers(cfg: OrchestratorConfig, args: dict[str, Any]) -> tuple[bool, str]:
    role_name = args.get("role")
    roles_arg = args.get("roles")
    if role_name is not None and not isinstance(role_name, str):
        return False, "'role' must be a string."
    if roles_arg is not None and (not isinstance(roles_arg, list) or not all(isinstance(r, str) for r in roles_arg)):
        return False, "'roles' must be a non-empty array of role strings."

    has_role = isinstance(role_name, str) and bool(role_name.strip())
    has_roles = isinstance(roles_arg, list) and any(r.strip() for r in roles_arg)
    if not has_role and not has_roles:
        return False, "Missing required non-empty 'role' or 'roles' argument."

    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return False, "Missing required non-empty 'tasks' array."

    raw_role_conc = args.get("role_concurrency")
    role_concurrency: dict[str, int] | None = None
    if raw_role_conc is not None:
        if not isinstance(raw_role_conc, dict):
            return False, "'role_concurrency' must be an object mapping role names to positive integers."
        role_concurrency = {}
        for k, v in raw_role_conc.items():
            if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int) or v < 1:
                return False, f"Invalid role_concurrency entry {k!r}: {v!r}; expected positive integer."
            role_concurrency[k.strip()] = v

    raw_conc = args.get("max_concurrency")
    raw_timeout = args.get("timeout_seconds")
    return execute_parallel_wave(
        cfg,
        get_session_store(cfg),
        role_name=role_name.strip() if isinstance(role_name, str) else None,
        role_names=roles_arg,
        tasks=tasks,
        backend=args.get("backend"),
        max_concurrency=int(raw_conc) if raw_conc is not None else None,
        role_concurrency=role_concurrency,
        wake=bool(args.get("wake", True)),
        timeout_seconds=int(raw_timeout) if raw_timeout is not None else None,
        tool_name="run_parallel_workers",
        project=str(args["project"]).strip() if isinstance(args.get("project"), str) and args["project"].strip() else None,
        parent_session_id=str(args["parent_session_id"]).strip() if isinstance(args.get("parent_session_id"), str) and args["parent_session_id"].strip() else None,
    )


def tool_wake_endpoint(cfg: OrchestratorConfig, args: dict[str, Any]) -> tuple[bool, str]:
    ep_name = args.get("endpoint")
    if not isinstance(ep_name, str) or not ep_name.strip():
        return False, "Missing required non-empty 'endpoint' argument."
    action = str(args.get("action") or "ensure").strip().lower()
    if action not in ("ensure", "status"):
        return False, f"Invalid action '{action}'; expected 'ensure' or 'status'."

    endpoint, err = cfg.get_endpoint(ep_name.strip())
    if err or endpoint is None:
        return False, err or "Unknown endpoint."

    if action == "ensure":
        return ensure_endpoint_awake(endpoint)
    return endpoint_wake_status(endpoint)


def tool_worker_session(cfg: OrchestratorConfig, args: dict[str, Any]) -> tuple[bool, str]:
    action = str(args.get("action") or "").strip().lower()
    if action not in ("list", "attach", "cancel"):
        return False, f"Invalid action {action!r}; expected 'list', 'attach', or 'cancel'."

    store = get_session_store(cfg)
    if action == "list":
        limit = max(1, min(int(args.get("limit", 15)), 50))
        return True, json.dumps(store.snapshot(recent_limit=limit), indent=2)

    sid = args.get("session_id")
    if not isinstance(sid, str) or not sid.strip():
        return False, f"Missing required non-empty 'session_id' for action='{action}'."
    sid = sid.strip()

    if action == "attach":
        default_wait = min(120, cfg.default_timeout_seconds)
        raw_wait = args.get("wait_seconds")
        wait_seconds = max(
            0,
            min(int(raw_wait) if raw_wait is not None else default_wait, cfg.max_timeout_seconds),
        )
        row = store.wait(sid, wait_seconds)
        if row is None:
            known = ", ".join(store.known_session_ids()) or "none"
            return False, f"Unknown session_id '{sid}'. Known session IDs: {known}."

        if row["status"] in ("running", "orphaned_running"):
            payload = {
                **row,
                "still_running": True,
                "hint": "Call worker_session(action='attach', session_id=...) again to keep waiting, or action='cancel' to stop it.",
            }
            return True, json.dumps(payload, indent=2)

        role_obj = cfg.roles.get(row["role"])
        model_spec = role_obj.model_spec if role_obj is not None else f"{row['endpoint']}/{row['model']}"
        header = _format_worker_header(
            role_name=row["role"],
            session_id=row["session_id"],
            backend=row["backend"],
            endpoint_name=row["endpoint"],
            model_spec=model_spec,
            effort=row["effort"],
            exit_code=row.get("exit_code"),
            duration_s=row.get("duration_s"),
            metrics=row.get("metrics"),
            status=row["status"],
        )
        body = sanitize_output(str(row.get("output_text") or "(no output)"), cfg.max_output_chars)
        return row["status"] == "completed", f"{header}\n\n{body}"

    ok, msg, row = store.cancel(sid)
    if row is None:
        return ok, msg
    return ok, json.dumps({"message": msg, "session": row}, indent=2)


def tool_benchmark_roles(cfg: OrchestratorConfig, args: dict[str, Any]) -> tuple[bool, str]:
    raw_roles = args.get("roles")
    if raw_roles is not None and (not isinstance(raw_roles, list) or not all(isinstance(r, str) for r in raw_roles)):
        return False, "'roles' must be an array of role name strings."
    raw_ctx = args.get("context_sizes")
    context_sizes: list[int] | None = None
    if raw_ctx is not None:
        if not isinstance(raw_ctx, list) or any(isinstance(x, bool) or not isinstance(x, int) for x in raw_ctx):
            return False, "'context_sizes' must be an array of integer token counts."
        context_sizes = [int(x) for x in raw_ctx]
    store = get_session_store(cfg)
    ok, report = run_role_benchmark(
        cfg,
        store,
        role_names=raw_roles,
        mode=str(args.get("mode") or "api"),
        samples=int(args.get("samples", 1)),
        max_tokens=int(args.get("max_tokens", 384)),
        baseline_task_tokens=int(args.get("baseline_task_tokens", 4000)),
        test_concurrency=bool(args.get("test_concurrency", True)),
        backend=args.get("backend"),
        wake=bool(args.get("wake", True)),
        seed_store=bool(args.get("seed_store", True)),
        timeout_seconds=int(args.get("timeout_seconds", 180)),
        context_sizes=context_sizes,
        cache_bust=bool(args.get("cache_bust", True)),
    )
    return ok, json.dumps(report, indent=2)


TOOL_HANDLERS = {
    "local_ai_status": tool_local_ai_status,
    "run_worker": tool_run_worker,
    "run_parallel_workers": tool_run_parallel_workers,
    "wake_endpoint": tool_wake_endpoint,
    "worker_session": tool_worker_session,
    "benchmark_roles": tool_benchmark_roles,
}


def write_response(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    with _RPC_LOCK:
        _RPC_OUT.write(line)
        _RPC_OUT.flush()


def handle_request(msg: dict[str, Any], cfg: OrchestratorConfig | None = None) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if req_id is None:
        return None

    if method == "initialize":
        proto = params.get("protocolVersion") or "2025-03-26"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local-ai-workers", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    active_cfg = cfg if cfg is not None else get_config()

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": build_tools_schema(active_cfg)}}

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(name, str) or name not in TOOL_HANDLERS:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name!r}"},
            }
        if not isinstance(args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Tool arguments must be an object."},
            }
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        stop_heartbeat = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        if progress_token is not None and name in ("run_worker", "run_parallel_workers", "worker_session", "benchmark_roles"):
            started_hb = time.monotonic()

            def _emit_progress() -> None:
                tick = 0
                while not stop_heartbeat.wait(30.0):
                    tick += 1
                    elapsed = int(time.monotonic() - started_hb)
                    write_response(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {
                                "progressToken": progress_token,
                                "progress": tick,
                                "message": f"{name} running ({elapsed}s elapsed)",
                            },
                        }
                    )

            heartbeat_thread = threading.Thread(target=_emit_progress, daemon=True)
            heartbeat_thread.start()

        try:
            ok, text = TOOL_HANDLERS[name](active_cfg, args)
        finally:
            stop_heartbeat.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=1.0)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": not ok,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method!r}"},
    }


def _dispatch_async(msg: dict[str, Any]) -> None:
    try:
        response = handle_request(msg)
        if response is not None:
            write_response(response)
    except Exception as exc:  # noqa: BLE001
        req_id = msg.get("id")
        if req_id is not None:
            write_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
            )


def main() -> int:
    # Keep MCP stdout framing completely clean even if in-process SDK code logs/prints.
    sys.stdout = sys.stderr
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    in_flight: list[threading.Thread] = []

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            write_response(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue

        if not isinstance(msg, dict):
            continue

        # Dispatch tools/call on worker threads so slow or timed-out worker runs
        # never block local_ai_status, wake_endpoint, or independent host calls.
        if msg.get("method") == "tools/call" and msg.get("id") is not None:
            in_flight = [t for t in in_flight if t.is_alive()]
            worker = threading.Thread(target=_dispatch_async, args=(msg,), daemon=True)
            worker.start()
            in_flight.append(worker)
        else:
            response = handle_request(msg)
            if response is not None:
                write_response(response)

    for worker in in_flight:
        worker.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
