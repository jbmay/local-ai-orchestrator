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

import concurrent.futures
import json
import logging
import sys
import threading
import time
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
from local_ai_wake import endpoint_wake_status, ensure_endpoint_awake

# Dedicated stream and lock for MCP JSON-RPC stdout framing so in-process SDK
# code and concurrent request threads cannot corrupt stdout.
_RPC_OUT = sys.stdout
_RPC_LOCK = threading.Lock()
_CFG_LOCK = threading.Lock()
_CACHED_CFG: OrchestratorConfig | None = None
_CACHED_MTIME: float | None = None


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
                "mutual-exclusivity flags, wake capabilities, roles, and available sub-agent backends."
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
                        "maximum": 1800,
                        "default": 600,
                        "description": "Execution timeout in seconds.",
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
                "parallel wave of disjoint tasks up to the role's configured max_concurrency."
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
                        "maximum": 1800,
                        "default": 600,
                        "description": "Per-task timeout in seconds.",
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
    ]


def tool_local_ai_status(cfg: OrchestratorConfig, _args: dict[str, Any]) -> tuple[bool, str]:
    report = build_status_report(cfg)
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
    timeout_seconds = int(args.get("timeout_seconds", 300 if role.is_scout else 600))

    if wake and endpoint.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
        if not wake_ok:
            return False, f"Endpoint '{endpoint.name}' wake pre-flight failed:\n{wake_msg}"

    warm_ok, warm_msg = prewarm_model(endpoint, role.model, timeout_seconds)
    if not warm_ok:
        return False, warm_msg

    result = run_worker_backend(
        backend=backend,
        role=role,
        endpoint=endpoint,
        prompt=prompt,
        cwd=cwd,
        effort=effort,
        timeout_seconds=timeout_seconds,
        max_output_chars=cfg.max_output_chars,
    )
    header = (
        f"[{role.name} | backend={backend} | endpoint={endpoint.name} | model={role.model_spec} "
        f"| effort={effort} | exit={result['exit_code']} | duration={result['duration_s']}s]"
    )
    return result["ok"], f"{header}\n\n{result['output']}"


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
    timeout_seconds = int(args.get("timeout_seconds", 600))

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

    if wake and endpoint.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
        if not wake_ok:
            return False, f"Endpoint '{endpoint.name}' wake pre-flight failed:\n{wake_msg}"

    warm_ok, warm_msg = prewarm_model(endpoint, role.model, timeout_seconds)
    if not warm_ok:
        return False, warm_msg

    workers = min(len(validated), max_concurrency)
    per_task_limit = max(2000, cfg.max_output_chars // max(1, len(validated)))

    def execute_one(item: dict[str, Any]) -> dict[str, Any]:
        stagger = 0.25 * (item["idx"] % workers)
        if stagger > 0:
            time.sleep(stagger)
        res = run_worker_backend(
            backend=item["backend"],
            role=role,
            endpoint=endpoint,
            prompt=item["prompt"],
            cwd=item["cwd"],
            effort=item["effort"],
            timeout_seconds=timeout_seconds,
            max_output_chars=cfg.max_output_chars,
        )
        return {
            "id": item["id"],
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

    succeeded = sum(1 for item in results if item["ok"])
    sections = [
        f"Parallel wave completed: {succeeded}/{len(results)} succeeded "
        f"(role={role.name}, backend={wave_backend}, endpoint={endpoint.name}, "
        f"model={role.model_spec}, max_concurrency={workers})."
    ]
    for item in results:
        status_label = "ok" if item["ok"] else f"failed(exit={item['exit_code']})"
        sections.append(
            f"### {item['id']} [backend={item['backend']}, {status_label}, effort={item['effort']}, "
            f"duration={item['duration_s']}s, cwd={item['cwd']}]\n\n{item['output']}"
        )

    return succeeded > 0, "\n\n".join(sections)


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


TOOL_HANDLERS = {
    "local_ai_status": tool_local_ai_status,
    "run_worker": tool_run_worker,
    "run_parallel_workers": tool_run_parallel_workers,
    "wake_endpoint": tool_wake_endpoint,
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
        ok, text = TOOL_HANDLERS[name](active_cfg, args)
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
