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
import concurrent.futures
import json
import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    OrchestratorConfig,
    __version__,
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

    role_names = sorted(cfg.roles)
    role_summary = (
        "; ".join(
            f"{r.name} ({r.mode}, endpoint={r.endpoint}, model={r.model}, max_concurrency={r.max_concurrency})"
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
                },
                "required": ["role", "prompt"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_parallel_workers",
            "description": (
                "Wake (if configured) and pre-warm a role's model once, then execute a model-homogeneous "
                "parallel wave of disjoint tasks up to the role's configured max_concurrency. "
                "Note: a client-side MCP timeout or disconnect does NOT cancel in-flight server-side workers; "
                "always call local_ai_status or worker_session(action='list'|'attach'|'cancel') "
                "(and check git status) before spawning replacement workers on overlapping files."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "role": role_prop,
                    "tasks": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Disjoint tasks to execute in parallel.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "Short task identifier."},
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
                        "description": "Optional concurrency cap (clamped to the role's configured max_concurrency).",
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
                },
                "required": ["role", "tasks"],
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
    ]


def format_metrics_summary(metrics: dict[str, Any] | None) -> str:
    if not isinstance(metrics, dict):
        return ""
    parts: list[str] = []
    turns = metrics.get("turns")
    if isinstance(turns, int):
        parts.append(f"turns={turns}")
    tool_calls = metrics.get("tool_calls")
    if isinstance(tool_calls, int):
        parts.append(f"tools={tool_calls}")
    total_tokens = metrics.get("total_tokens")
    in_tok = metrics.get("input_tokens")
    out_tok = metrics.get("output_tokens")
    think_tok = metrics.get("reasoning_tokens")
    cached_tok = metrics.get("cached_tokens")
    breakdown: list[str] = []
    if isinstance(in_tok, int):
        breakdown.append(f"in={in_tok}")
    if isinstance(out_tok, int):
        breakdown.append(f"out={out_tok}")
    if isinstance(think_tok, int) and think_tok > 0:
        breakdown.append(f"think={think_tok}")
    if isinstance(cached_tok, int) and cached_tok > 0:
        breakdown.append(f"cached={cached_tok}")
    if isinstance(total_tokens, int):
        tok_str = f"tokens={total_tokens}"
        if breakdown:
            tok_str += f" ({', '.join(breakdown)})"
        parts.append(tok_str)
    elif breakdown:
        parts.append(f"tokens=({', '.join(breakdown)})")
    return " | ".join(parts)


def _aggregate_metrics(results: list[dict[str, Any]]) -> dict[str, int | None]:
    agg: dict[str, int | None] = {
        "turns": None,
        "tool_calls": None,
        "input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "total_tokens": None,
    }
    for item in results:
        m = item.get("metrics")
        if not isinstance(m, dict):
            continue
        for key in agg:
            val = m.get(key)
            if isinstance(val, int):
                agg[key] = val if agg[key] is None else agg[key] + val
    return agg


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
    store = get_session_store(cfg)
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
    if not isinstance(role_name, str) or not role_name.strip():
        return False, "Missing required non-empty 'role' argument."
    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return False, "Missing required non-empty 'tasks' array."

    role, endpoint, role_err = cfg.get_role(role_name.strip())
    if role_err or role is None or endpoint is None:
        return False, role_err or "Invalid role."

    wave_backend, backend_err = resolve_backend(args.get("backend"), default=cfg.default_backend)
    if backend_err or wave_backend is None:
        return False, backend_err or "Invalid backend."

    requested_conc = int(args.get("max_concurrency", role.max_concurrency))
    max_concurrency = max(1, min(requested_conc, role.max_concurrency))
    wake = bool(args.get("wake", True))
    default_timeout = role.timeout_seconds or cfg.default_timeout_seconds
    raw_timeout = args.get("timeout_seconds")
    timeout_seconds = max(
        30,
        min(int(raw_timeout) if raw_timeout is not None else default_timeout, cfg.max_timeout_seconds),
    )

    validated: list[dict[str, Any]] = []
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            return False, f"Task at index {idx} must be an object."
        task_id = str(task.get("id") or f"task-{idx + 1}")
        prompt = task.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return False, f"Task '{task_id}' is missing a non-empty 'prompt'."
        cwd, cwd_err = resolve_cwd(task.get("cwd"))
        if cwd_err or cwd is None:
            return False, f"Task '{task_id}': {cwd_err}"
        effort = str(task.get("reasoning_effort") or role.default_effort)
        if effort not in EFFORT_LEVELS:
            return False, f"Task '{task_id}': invalid reasoning_effort '{effort}'."
        task_backend, task_backend_err = resolve_backend(
            task.get("backend"),
            default=cfg.default_backend,
            fallback=wave_backend,
        )
        if task_backend_err or task_backend is None:
            return False, f"Task '{task_id}': {task_backend_err}"
        validated.append(
            {
                "idx": idx,
                "id": task_id,
                "prompt": prompt,
                "cwd": cwd,
                "effort": effort,
                "backend": task_backend,
            }
        )

    store = get_session_store(cfg)
    wave_started = time.monotonic()
    wave_id = f"wave-{os.getpid()}-{secrets.token_hex(3)}"
    for item in validated:
        sid, handle = store.register(
            tool="run_parallel_workers",
            role=role,
            endpoint=endpoint,
            backend=item["backend"],
            cwd=item["cwd"],
            prompt=item["prompt"],
            effort=item["effort"],
            task_id=item["id"],
            phase="starting",
            wave_id=wave_id,
        )
        item["session_id"] = sid
        item["handle"] = handle

    def _finish_remaining(message: str) -> None:
        elapsed = round(time.monotonic() - wave_started, 2)
        for item in validated:
            store.finish(
                item["session_id"],
                ok=False,
                exit_code=1,
                duration_s=elapsed,
                output=message,
            )

    try:
        if wake and endpoint.wake is not None:
            for item in validated:
                store.update_phase(item["session_id"], "waking")
            wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
            if not wake_ok:
                err_msg = f"Endpoint '{endpoint.name}' wake pre-flight failed:\n{wake_msg}"
                _finish_remaining(err_msg)
                return False, err_msg

        for item in validated:
            store.update_phase(item["session_id"], "prewarming")
        warm_ok, warm_msg = prewarm_model(
            endpoint,
            role.model,
            min(cfg.prewarm_timeout_seconds, cfg.max_timeout_seconds),
        )
        if not warm_ok:
            _finish_remaining(warm_msg)
            return False, warm_msg

        workers = min(len(validated), max_concurrency)
        per_task_limit = max(2000, cfg.max_output_chars // max(1, len(validated)))

        def execute_one(item: dict[str, Any]) -> dict[str, Any]:
            sid = item["session_id"]
            handle = item["handle"]
            stagger = 0.25 * (item["idx"] % workers)
            if stagger > 0:
                time.sleep(stagger)
            store.update_phase(sid, "running")
            task_started = time.monotonic()
            try:
                res = run_worker_backend(
                    backend=item["backend"],
                    role=role,
                    endpoint=endpoint,
                    prompt=item["prompt"],
                    cwd=item["cwd"],
                    effort=item["effort"],
                    timeout_seconds=timeout_seconds,
                    max_output_chars=cfg.max_output_chars,
                    provider_timeout_seconds=cfg.provider_timeout_seconds,
                    cancel_event=handle.cancel_event,
                    on_process_start=lambda pid, cb, s=sid: store.attach_process(s, pid, cb),
                    on_event=lambda et, pl, s=sid: store.append_event(s, et, pl),
                )
            except Exception as exc:  # noqa: BLE001
                res = {
                    "ok": False,
                    "exit_code": 1,
                    "duration_s": round(time.monotonic() - task_started, 2),
                    "metrics": None,
                    "output": f"Worker execution failed unexpectedly: {exc}",
                }
            store.finish(
                sid,
                ok=bool(res["ok"]),
                exit_code=int(res["exit_code"]),
                duration_s=float(res["duration_s"]),
                output=str(res["output"]),
                metrics=res.get("metrics"),
                cancelled=bool(res.get("cancelled", False)),
            )
            return {
                "id": item["id"],
                "session_id": sid,
                "backend": item["backend"],
                "effort": item["effort"],
                "cwd": str(item["cwd"]),
                **res,
                "output": sanitize_output(res["output"], max_chars=per_task_limit),
            }

        results: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute_one, item) for item in validated]
            for fut in futures:
                results.append(fut.result())

        wave_duration = round(time.monotonic() - wave_started, 2)
        succeeded = sum(1 for item in results if item["ok"])
        wave_metrics = format_metrics_summary(_aggregate_metrics(results))
        wave_metrics_suffix = f", {wave_metrics}" if wave_metrics else ""
        sections = [
            f"Parallel wave completed: {succeeded}/{len(results)} succeeded "
            f"(role={role.name}, backend={wave_backend}, endpoint={endpoint.name}, "
            f"model={role.model_spec}, max_concurrency={workers}, duration={wave_duration}s{wave_metrics_suffix})."
        ]
        for item in results:
            status_label = "ok" if item["ok"] else f"failed(exit={item['exit_code']})"
            task_metrics = format_metrics_summary(item.get("metrics"))
            task_metrics_suffix = f", {task_metrics}" if task_metrics else ""
            sections.append(
                f"### {item['id']} [session={item['session_id']}, backend={item['backend']}, {status_label}, "
                f"effort={item['effort']}, duration={item['duration_s']}s{task_metrics_suffix}, cwd={item['cwd']}]\n\n{item['output']}"
            )

        return succeeded > 0, "\n\n".join(sections)
    finally:
        _finish_remaining("Parallel wave aborted unexpectedly.")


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


TOOL_HANDLERS = {
    "local_ai_status": tool_local_ai_status,
    "run_worker": tool_run_worker,
    "run_parallel_workers": tool_run_parallel_workers,
    "wake_endpoint": tool_wake_endpoint,
    "worker_session": tool_worker_session,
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
        if progress_token is not None and name in ("run_worker", "run_parallel_workers", "worker_session"):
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
