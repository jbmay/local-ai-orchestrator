"""Shared endpoint probing, model pre-warming, and multi-backend worker execution."""

from __future__ import annotations

import asyncio
import fnmatch
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    EndpointConfig,
    OrchestratorConfig,
    RoleConfig,
    default_pi_scout_skill_path,
    default_sdk_venv_path,
    http_get_json,
    orchestrator_depth,
    repo_root,
    sanitize_output,
)

# Read-only allowlist and destructive denylist mirrored from agents/opencode/local-scout.md
SCOUT_CMD_ALLOW_PATTERNS = (
    "git status*",
    "git log*",
    "git diff*",
    "git show*",
    "ls *",
    "ls",
    "find *",
    "rg *",
    "grep *",
    "cat *",
    "head *",
    "tail *",
    "wc *",
    "jq *",
    "yq *",
    "journalctl *",
    "systemctl status *",
    "systemctl is-active *",
    "systemctl list-units*",
    "docker ps*",
    "docker logs *",
    "docker inspect *",
    "ip *",
    "ss *",
    "dig *",
    "df *",
    "df",
    "free *",
    "free",
    "ps *",
    "uptime*",
    "uname *",
    "curl -fsS *",
    "kubectl get *",
    "kubectl describe *",
    "kubectl logs *",
    "kubectl top *",
    "kubectl events *",
    "kubectl api-resources*",
    "kubectl cluster-info*",
    "kubectl config current-context*",
    "kubectl config get-contexts*",
    "kubectl version*",
    "helm list*",
    "helm status *",
    "helm get *",
    "talosctl get *",
    "talosctl logs *",
    "talosctl dmesg*",
    "talosctl health*",
    "talosctl service*",
    "talosctl version*",
    "ssh * journalctl *",
    "ssh * systemctl status *",
    "ssh * systemctl is-active *",
    "ssh * kubectl get *",
    "ssh * kubectl describe *",
    "ssh * kubectl logs *",
    "ssh * df *",
    "ssh * free *",
    "ssh * uptime*",
    "ssh * uname *",
    "ssh * ps *",
    "ssh * ss *",
    "ssh * ip *",
    "ssh * ls *",
    "ssh * cat *",
    "ssh * tail *",
    "ssh * head *",
    "ssh * grep *",
    "ssh * rg *",
    "ssh * dmesg*",
    "ssh * docker ps*",
    "ssh * docker logs *",
    "ssh * docker inspect *",
)

SCOUT_CMD_DENY_PATTERNS = (
    "* rm *",
    "rm *",
    "*kubectl apply*",
    "*kubectl delete*",
    "*kubectl patch*",
    "*kubectl edit*",
    "*kubectl scale*",
    "*kubectl rollout*",
    "*kubectl exec*",
    "*systemctl restart*",
    "*systemctl stop*",
    "*systemctl start*",
    "*reboot*",
    "*shutdown*",
    "*sudo *",
    "sudo *",
    "*talosctl dashboard*",
    "*sed -i*",
    "*tee *",
    "*chmod *",
    "*chown *",
    "*mv *",
    "*cp *",
    "*dd *",
    "*mkfs*",
    "*>*",
)

WORKER_CMD_DENY_PATTERNS = (
    "git push*",
    "*&&*git push*",
    "*;*git push*",
    "git commit*",
    "*&&*git commit*",
    "*;*git commit*",
    "git tag*",
    "*&&*git tag*",
    "*;*git tag*",
    "git reset --hard*",
    "*git reset --hard*",
    "sudo *",
    "*sudo *",
    "rm -rf /",
    "rm -rf /*",
    "*rm -rf /*",
)

ORCHESTRATED_CMD_DENY_PATTERNS = (
    "agy-delegate*",
    "*&&*agy-delegate*",
    "*;*agy-delegate*",
    "local-ai-orchestrate*",
    "*&&*local-ai-orchestrate*",
    "*;*local-ai-orchestrate*",
)


def resolve_mcp_command() -> list[str]:
    which_bin = shutil.which("local-ai-mcp")
    if which_bin:
        return [which_bin]
    return [sys.executable, str(repo_root() / "src" / "local_ai_mcp.py")]


def _build_subprocess_env(
    *,
    extra_env: dict[str, str] | None = None,
    is_orchestrator: bool = False,
) -> dict[str, str]:
    env = _clean_subprocess_env()
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)
    if not is_orchestrator:
        env["LOCAL_AI_ORCHESTRATOR_DEPTH"] = str(max(2, orchestrator_depth() + 1))
    return env


def resolve_backend(
    raw_backend: Any,
    default: str,
    fallback: str | None = None,
) -> tuple[str | None, str | None]:
    if raw_backend is None or raw_backend == "":
        chosen = fallback if fallback is not None else default
    elif isinstance(raw_backend, str):
        chosen = raw_backend.strip().lower()
    else:
        return None, f"Invalid backend type: {type(raw_backend).__name__}"

    if chosen not in BACKENDS:
        return None, f"Invalid backend '{chosen}'; expected one of {BACKENDS}."
    return chosen, None


def sdk_availability() -> dict[str, Any]:
    venv = str(default_sdk_venv_path())
    try:
        spec = importlib.util.find_spec("google.antigravity")
    except ModuleNotFoundError:
        spec = None
    if spec is None:
        return {
            "available": False,
            "module": None,
            "venv": venv,
            "hint": "Install google-antigravity via 'local-ai-sdk-install' or add it to PYTHONPATH.",
        }
    return {
        "available": True,
        "module": spec.origin,
        "venv": venv,
    }


def backend_status_summary(default_backend: str) -> dict[str, Any]:
    opencode_bin = shutil.which("opencode")
    pi_bin = shutil.which("pi")
    pi_skill = default_pi_scout_skill_path()
    return {
        "default_backend": default_backend,
        "supported": list(BACKENDS),
        "available": {
            "opencode": {"available": bool(opencode_bin), "path": opencode_bin},
            "pi": {
                "available": bool(pi_bin),
                "path": pi_bin,
                "scout_skill": str(pi_skill) if pi_skill.is_file() else None,
            },
            "sdk": sdk_availability(),
        },
    }


def probe_endpoint(
    endpoint: EndpointConfig,
    role_models: list[str],
    timeout: float = 3.0,
) -> dict[str, Any]:
    headers = endpoint.auth_headers()
    ok_models, _, models_payload, err_models = http_get_json(
        f"{endpoint.openai_base_url}/models",
        timeout=timeout,
        headers=headers,
    )

    running: list[Any] = []
    ok_running = False
    err_running: str | None = None
    if endpoint.api == "llama-swap":
        ok_running, _, running_payload, err_running = http_get_json(
            f"{endpoint.management_base_url}/running",
            timeout=timeout,
            headers=headers,
        )
        if ok_running and isinstance(running_payload, dict):
            raw_running = running_payload.get("running", [])
            if isinstance(raw_running, list):
                running = raw_running

    available_ids: list[str] = []
    configured_models: dict[str, Any] = {}
    if ok_models and isinstance(models_payload, dict):
        for entry in models_payload.get("data", []):
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            if isinstance(model_id, str):
                available_ids.append(model_id)
                if model_id in role_models:
                    configured_models[model_id] = {
                        "status": (entry.get("status") or {}).get("value", "available"),
                        "meta": (entry.get("meta") or {}).get("llamaswap", {}),
                    }

    return {
        "url": endpoint.url,
        "api": endpoint.api,
        "description": endpoint.description,
        "mutually_exclusive_models": endpoint.mutually_exclusive_models,
        "contention_factor": endpoint.contention_factor,
        "wake_configured": endpoint.wake is not None,
        "wake_type": endpoint.wake.type if endpoint.wake else None,
        "reachable": ok_models or ok_running,
        "running": running,
        "configured_models": configured_models,
        "total_models": len(available_ids),
        "error": None if (ok_models or ok_running) else (err_models or err_running),
    }


def _is_model_running_ready(endpoint: EndpointConfig, model_id: str, timeout: float = 3.0) -> bool:
    if endpoint.api != "llama-swap":
        return False
    ok, _, payload, _ = http_get_json(
        f"{endpoint.management_base_url}/running",
        timeout=timeout,
        headers=endpoint.auth_headers(),
    )
    if not ok or not isinstance(payload, dict):
        return False
    for entry in payload.get("running") or []:
        if isinstance(entry, dict) and entry.get("model") == model_id and entry.get("state") == "ready":
            return True
    return False


def prewarm_model(
    endpoint: EndpointConfig,
    model_id: str,
    timeout_seconds: int,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    if cancel_event is not None and cancel_event.is_set():
        return False, "Cancelled by user"
    if not endpoint.prewarm_path:
        return True, "skipped"
    if _is_model_running_ready(endpoint, model_id):
        return True, "ready"

    encoded = urllib.parse.quote(model_id, safe="")
    wait_timeout = max(10, int(timeout_seconds))
    path = endpoint.prewarm_path.replace("{model}", encoded)
    if not path.startswith("/"):
        path = "/" + path
    url = f"{endpoint.management_base_url}{path}"

    # For llama-swap endpoints, /upstream/{model}/health blocks until the model's
    # configured checkEndpoint passes before forwarding /health (200 OK).
    ok, status, payload, err = http_get_json(
        url,
        timeout=float(wait_timeout),
        headers=endpoint.auth_headers(),
        cancel_event=cancel_event,
    )
    if cancel_event is not None and cancel_event.is_set():
        return False, "Cancelled by user"
    if ok or _is_model_running_ready(endpoint, model_id, timeout=5.0):
        return True, "ready"
    detail = err or f"status={status} payload={payload}"
    return False, f"Failed to pre-warm model '{model_id}' on endpoint '{endpoint.name}' ({url}): {detail}"


def resolve_cwd(raw_cwd: Any) -> tuple[Path | None, str | None]:
    if raw_cwd is None or raw_cwd == "":
        return Path.cwd().resolve(), None
    if not isinstance(raw_cwd, str):
        return None, f"Invalid cwd type: {type(raw_cwd).__name__}"
    candidate = Path(raw_cwd).expanduser()
    if not candidate.is_dir():
        return None, f"Working directory does not exist: {candidate}"
    return candidate.resolve(), None


def format_worker_prompt(prompt: str, is_scout: bool) -> str:
    if is_scout:
        footer = (
            "Return ONLY three concise Markdown sections: "
            "## Findings, ## Commands Run, ## Blockers. Keep reasoning concise."
        )
    else:
        footer = (
            "Return ONLY three concise Markdown sections: "
            "## Changes, ## Commands Run, ## Blockers."
        )
    return f"{prompt.strip()}\n\n{footer}"


def _clean_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["CLICOLOR"] = "0"
    return env


def _empty_metrics() -> dict[str, Any]:
    return {
        "turns": None,
        "tool_calls": None,
        "tool_errors": 0,
        "tool_denied": 0,
        "input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "total_tokens": None,
        "context_tokens": None,
        "peak_context_tokens": None,
        "compactions": 0,
        "prefill_tokens": None,
        "prefill_s": None,
        "prefill_tok_s": None,
        "decode_tokens": None,
        "decode_s": None,
        "decode_tok_s": None,
    }


def _opt_int(delta: Any) -> int | None:
    if isinstance(delta, bool) or not isinstance(delta, (int, float)):
        return None
    return int(delta)


def _opt_float(delta: Any) -> float | None:
    if isinstance(delta, bool) or not isinstance(delta, (int, float)):
        return None
    return float(delta)


def _ms_to_seconds(val: Any) -> float | None:
    num = _opt_float(val)
    if num is None or num <= 0:
        return None
    return num / 1000.0 if num > 1e11 else num


def _extract_event_ts_s(event: dict[str, Any], part: dict[str, Any] | None = None) -> float:
    ts = _ms_to_seconds(event.get("timestamp"))
    if ts is not None:
        return ts
    if isinstance(part, dict):
        ts = _ms_to_seconds(part.get("timestamp"))
        if ts is not None:
            return ts
    return time.monotonic()


def _accumulate_speed_sample(
    metrics: dict[str, Any],
    *,
    prefill_tokens: int | None = None,
    prefill_s: float | None = None,
    decode_tokens: int | None = None,
    decode_s: float | None = None,
) -> None:
    """Accumulate timed prefill/decode tokens & durations and recompute weighted tok/s rates."""
    if prefill_tokens is not None and prefill_tokens > 0 and prefill_s is not None and prefill_s >= 0.02:
        prev_pt = _opt_int(metrics.get("prefill_tokens")) or 0
        prev_ps = _opt_float(metrics.get("prefill_s")) or 0.0
        new_pt = prev_pt + int(prefill_tokens)
        new_ps = prev_ps + float(prefill_s)
        metrics["prefill_tokens"] = new_pt
        metrics["prefill_s"] = round(new_ps, 3)
        metrics["prefill_tok_s"] = round(float(new_pt) / new_ps, 1)

    if decode_tokens is not None and decode_tokens > 0 and decode_s is not None and decode_s >= 0.02:
        prev_dt = _opt_int(metrics.get("decode_tokens")) or 0
        prev_ds = _opt_float(metrics.get("decode_s")) or 0.0
        new_dt = prev_dt + int(decode_tokens)
        new_ds = prev_ds + float(decode_s)
        metrics["decode_tokens"] = new_dt
        metrics["decode_s"] = round(new_ds, 3)
        metrics["decode_tok_s"] = round(float(new_dt) / new_ds, 1)


_SPEED_METRIC_KEYS = (
    "prefill_tokens",
    "prefill_s",
    "prefill_tok_s",
    "decode_tokens",
    "decode_s",
    "decode_tok_s",
)


def _merge_speed_metrics(
    target: dict[str, Any],
    source: dict[str, Any] | None,
    *,
    overwrite: bool = False,
) -> None:
    if not isinstance(source, dict):
        return
    for key in _SPEED_METRIC_KEYS:
        val = source.get(key)
        if val is None or isinstance(val, bool):
            continue
        if overwrite or target.get(key) is None:
            target[key] = val


def _extract_explicit_opencode_speed(
    metrics: dict[str, Any],
    event: dict[str, Any],
    part: dict[str, Any],
    s_in: int | None,
    s_out: int | None,
    s_reas: int | None,
) -> bool:
    """Extract per-turn prefill/decode timings from explicit OpenCode time/timings objects if present."""
    timings = part.get("timings") if isinstance(part.get("timings"), dict) else event.get("timings")
    if isinstance(timings, dict):
        p_n = _opt_int(timings.get("prompt_n")) or s_in
        p_ms = _opt_float(timings.get("prompt_ms"))
        d_n = _opt_int(timings.get("predicted_n")) or ((s_out or 0) + (s_reas or 0))
        d_ms = _opt_float(timings.get("predicted_ms"))
        if (p_ms and p_ms >= 20) or (d_ms and d_ms >= 20):
            _accumulate_speed_sample(
                metrics,
                prefill_tokens=p_n,
                prefill_s=(p_ms / 1000.0) if p_ms else None,
                decode_tokens=d_n if d_n and d_n > 0 else None,
                decode_s=(d_ms / 1000.0) if d_ms else None,
            )
            return True

    t_obj = part.get("time") if isinstance(part.get("time"), dict) else event.get("time")
    if isinstance(t_obj, dict):
        created = _opt_float(t_obj.get("created"))
        first_tok = _opt_float(t_obj.get("firstToken"))
        streamed = _opt_float(t_obj.get("streamed"))
        completed = _opt_float(t_obj.get("completed"))
        p_s = ((first_tok - created) / 1000.0) if (created is not None and first_tok is not None and first_tok > created) else None
        d_end = streamed if (streamed is not None and first_tok is not None and streamed > first_tok) else completed
        d_s = ((d_end - first_tok) / 1000.0) if (first_tok is not None and d_end is not None and d_end > first_tok) else None
        d_tok = (s_out or 0) + (s_reas or 0)
        if (p_s is not None and p_s >= 0.02) or (d_s is not None and d_s >= 0.02):
            _accumulate_speed_sample(
                metrics,
                prefill_tokens=s_in,
                prefill_s=p_s,
                decode_tokens=d_tok if d_tok > 0 else None,
                decode_s=d_s,
            )
            return True
    return False


def _resolve_opencode_db_path() -> Path:
    override = os.environ.get("LOCAL_AI_OPENCODE_DB", "").strip()
    if override:
        return Path(override).expanduser()
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else (Path.home() / ".local" / "share")
    return base / "opencode" / "opencode.db"


def _query_opencode_db_speed_metrics(
    opencode_session_id: str | None,
    *,
    min_created_ms: int | None = None,
    agent_filter: str | None = None,
) -> dict[str, Any] | None:
    """Query OpenCode's ``session_message`` timing fields for exact prefill/decode tok/s."""
    if not opencode_session_id:
        return None
    db_path = _resolve_opencode_db_path()
    if not db_path.is_file():
        return None

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.3)
        rows = conn.execute(
            "SELECT time_created, data FROM session_message WHERE session_id = ? ORDER BY seq ASC",
            (opencode_session_id,),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    if not rows:
        return None

    out: dict[str, Any] = {}
    for time_created, raw_data in rows:
        if min_created_ms is not None and isinstance(time_created, (int, float)) and time_created < min_created_ms:
            continue
        if not isinstance(raw_data, str) or not raw_data.startswith("{"):
            continue
        try:
            data = json.loads(raw_data)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if agent_filter and isinstance(data.get("agent"), str) and data.get("agent") != agent_filter:
            continue
        tokens = data.get("tokens")
        t_obj = data.get("time")
        if not isinstance(tokens, dict) or not isinstance(t_obj, dict):
            continue

        created = _opt_float(t_obj.get("created"))
        first_tok = _opt_float(t_obj.get("firstToken"))
        streamed = _opt_float(t_obj.get("streamed"))
        completed = _opt_float(t_obj.get("completed"))

        s_in = _opt_int(tokens.get("input", tokens.get("inputTokens")))
        s_out = _opt_int(tokens.get("output", tokens.get("outputTokens"))) or 0
        s_reas = _opt_int(tokens.get("reasoning", tokens.get("reasoningTokens"))) or 0
        d_tok = s_out + s_reas

        p_s = ((first_tok - created) / 1000.0) if (created is not None and first_tok is not None and first_tok > created) else None
        if streamed is not None and first_tok is not None and streamed > first_tok:
            d_s = (streamed - first_tok) / 1000.0
        elif completed is not None and first_tok is not None and completed > first_tok and data.get("finish") == "stop":
            d_s = (completed - first_tok) / 1000.0
        else:
            d_s = None

        _accumulate_speed_sample(
            out,
            prefill_tokens=s_in,
            prefill_s=p_s,
            decode_tokens=d_tok if d_tok > 0 else None,
            decode_s=d_s,
        )

    if out.get("prefill_tok_s") is None and out.get("decode_tok_s") is None:
        return None
    return out


def _add_opt_int(current: int | None, delta: Any) -> int | None:
    val = _opt_int(delta)
    if val is None:
        return current
    return val if current is None else current + val


def _finalize_token_metrics(metrics: dict[str, int | None]) -> dict[str, int | None]:
    if metrics["total_tokens"] is None:
        parts = [
            v
            for v in (metrics["input_tokens"], metrics["output_tokens"], metrics["reasoning_tokens"])
            if v is not None
        ]
        if parts:
            metrics["total_tokens"] = sum(parts)
    return metrics


_DENIED_STATUSES = frozenset({"denied", "rejected", "blocked", "forbidden", "unauthorized"})
_ERROR_STATUSES = frozenset({"error", "failed", "failure", "timeout", "timed_out"})
_DENIED_OUTPUT_RE = re.compile(
    r"(?:"
    r"permission\s+denied|"
    r"access\s+denied|"
    r"operation\s+not\s+permitted|"
    r"\bnot\s+permitted\b|"
    r"\bnot\s+allowed\b|"
    r"\bdenied:|"
    r"user\s+(?:rejected|denied)|"
    r"tool(?:\s+call)?\s+(?:rejected|denied)|"
    r"blocked\s+by\s+[^\n]*?\b(?:policy|permission|guard|allowlist|sandbox)\b|"
    r"not\s+in\s+the\s+read-only\s+scout\s+allowlist|"
    r"requires\s+(?:user\s+)?(?:approval|permission)|"
    r"refusing\s+to\s+(?:write|edit)\s+outside|"
    r"\b(?:eacces|eperm)\b|"
    r"read[- ]only\s+(?:mode|filesystem|file\s+system)|"
    r"\bforbidden\b"
    r")",
    re.IGNORECASE,
)
_DENIED_PREFIX_RE = re.compile(
    r"^(?:"
    r"denied\s*:|"
    r"permission\s+denied\b|"
    r"access\s+denied\b|"
    r"operation\s+not\s+permitted\b|"
    r"forbidden\b|"
    r"(?:the\s+)?user\s+(?:rejected|denied)\b|"
    r"tool(?:\s+call)?\s+(?:rejected|denied)\b|"
    r"blocked\s+by\s+[^\n]*?\b(?:policy|permission|guard|allowlist|sandbox)\b|"
    r"refusing\s+to\s+(?:write|edit)\s+outside\b|"
    r"(?:error\s*[:\-]|bash|sh|zsh|sudo|rm|cp|mv|cat|mkdir|chmod|chown|touch)\s*[:\-]\s*[^\n]*?"
    r"(?:permission\s+denied|access\s+denied|operation\s+not\s+permitted|not\s+in\s+the\s+read-only\s+scout\s+allowlist|\beacces\b|\beperm\b)"
    r")",
    re.IGNORECASE,
)
_EXIT_CODE_RE = re.compile(r"^\s*exit_code=(-?\d+)\b")


def _classify_tool_outcome(is_error: bool, status: Any, output: str) -> tuple[bool, bool]:
    """Return ``(final_is_error, is_denied)`` from status flags and sanitized tool output."""
    status_l = str(status or "").strip().lower()
    if status_l in _DENIED_STATUSES:
        return True, True
    err = bool(is_error) or (status_l in _ERROR_STATUSES)
    text = str(output or "")
    if err and _DENIED_OUTPUT_RE.search(text[:2000]):
        return True, True
    stripped = text.lstrip()
    first_line = stripped.splitlines()[0][:240] if stripped else ""
    if first_line and _DENIED_PREFIX_RE.match(first_line):
        return True, True
    exit_m = _EXIT_CODE_RE.match(text)
    if exit_m and int(exit_m.group(1)) != 0 and _DENIED_OUTPUT_RE.search(text[:2000]):
        return True, True
    return err, False


def _compute_step_context_tokens(
    input_tok: int | None,
    cached_tok: int | None,
    output_tok: int | None,
    reasoning_tok: int | None,
    total_tok: int | None,
) -> int | None:
    """Estimate current turn context size in tokens without double-counting cached prompt tokens."""
    cache = cached_tok if (cached_tok is not None and cached_tok > 0) else 0
    out = output_tok if (output_tok is not None and output_tok > 0) else 0
    reas = reasoning_tok if (reasoning_tok is not None and reasoning_tok > 0) else 0
    if input_tok is None and cache == 0:
        return total_tok if (total_tok is not None and total_tok > 0) else None
    base_in = input_tok or 0
    if cache > 0 and total_tok is not None and total_tok > 0:
        if abs((base_in + out + reas) - total_tok) <= abs((base_in + cache + out + reas) - total_tok):
            prompt_ctx = base_in
        else:
            prompt_ctx = base_in + cache
    else:
        prompt_ctx = base_in + cache
    ctx = prompt_ctx + out
    return ctx if ctx > 0 else None


def _update_context_and_check_compaction(
    metrics: dict[str, int | None],
    step_ctx: int | None,
    last_ctx: int | None,
    explicit_pending: bool,
) -> tuple[int | None, bool, dict[str, Any] | None]:
    """Update current/peak context tokens and detect heuristic context drops from compaction."""
    if step_ctx is None:
        return last_ctx, explicit_pending, None
    metrics["context_tokens"] = step_ctx
    prev_peak = metrics.get("peak_context_tokens")
    metrics["peak_context_tokens"] = step_ctx if prev_peak is None else max(prev_peak, step_ctx)

    heuristic_event: dict[str, Any] | None = None
    if explicit_pending:
        explicit_pending = False
    elif last_ctx is not None and last_ctx >= 8000 and step_ctx < int(last_ctx * 0.65) and (last_ctx - step_ctx) >= 4000:
        metrics["compactions"] = int(metrics.get("compactions") or 0) + 1
        heuristic_event = {
            "reason": "context_drop",
            "before_tokens": last_ctx,
            "after_tokens": step_ctx,
        }
    return step_ctx, explicit_pending, heuristic_event


def _extract_explicit_compaction(
    ev_type: str,
    event: dict[str, Any],
    part: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return normalized compaction payload for explicit OpenCode or Pi compaction events."""
    part_dict = part if isinstance(part, dict) else {}
    is_compaction = ev_type in ("compaction", "session.compacted", "context_compaction", "auto_compaction_end")
    if not is_compaction and part_dict:
        is_compaction = part_dict.get("type") == "compaction" or part_dict.get("compaction") is True
    if not is_compaction or bool(event.get("aborted")):
        return None

    before = _opt_int(
        event.get("tokensBefore")
        or event.get("before_tokens")
        or event.get("previous_tokens")
        or part_dict.get("tokensBefore")
        or part_dict.get("before_tokens")
    )
    after = _opt_int(
        event.get("tokensAfter")
        or event.get("after_tokens")
        or event.get("new_tokens")
        or part_dict.get("tokensAfter")
        or part_dict.get("after_tokens")
    )
    reason = str(event.get("reason") or event.get("trigger") or part_dict.get("reason") or ev_type or "compaction")
    raw_summary = event.get("summary") or part_dict.get("summary")
    summary = sanitize_output(str(raw_summary), 400) if isinstance(raw_summary, str) and raw_summary.strip() else None
    payload: dict[str, Any] = {"reason": reason}
    if before is not None:
        payload["before_tokens"] = before
    if after is not None:
        payload["after_tokens"] = after
    if summary is not None:
        payload["summary"] = summary
    return payload


def _extract_session_id_from_event(event: dict[str, Any]) -> str | None:
    for key in ("sessionID", "session_id"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    part = event.get("part")
    if isinstance(part, dict):
        for key in ("sessionID", "session_id"):
            val = part.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    props = event.get("properties")
    if isinstance(props, dict):
        for key in ("sessionID", "session_id"):
            val = props.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def extract_opencode_session_id(raw_stdout: str) -> str | None:
    """Extract the first OpenCode session ID seen in ``opencode run --format json`` stdout."""
    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            sid = _extract_session_id_from_event(event)
            if sid:
                return sid
    return None


def _parse_opencode_jsonl(raw_stdout: str) -> tuple[str, dict[str, int | None]]:
    """Parse ``opencode run --format json`` JSONL output into text + session metrics."""
    metrics = _empty_metrics()
    text_parts: list[str] = []
    parsed_events = 0
    turns = 0
    tool_calls = 0
    last_ctx: int | None = None
    explicit_compaction_pending = False

    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_events += 1
        ev_type = str(event.get("type") or "")
        part = event.get("part") if isinstance(event.get("part"), dict) else {}

        comp = _extract_explicit_compaction(ev_type, event, part)
        if comp is not None:
            metrics["compactions"] = int(metrics.get("compactions") or 0) + 1
            explicit_compaction_pending = True
            if comp.get("after_tokens") is not None:
                after_tok = int(comp["after_tokens"])
                metrics["context_tokens"] = after_tok
                last_ctx = after_tok

        if ev_type == "text":
            chunk = part.get("text") if isinstance(part.get("text"), str) else event.get("text")
            if isinstance(chunk, str) and chunk:
                text_parts.append(chunk)
        elif ev_type == "tool_use":
            tool_calls += 1
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            out_val = state.get("error") if state.get("error") else state.get("output")
            is_err, is_denied = _classify_tool_outcome(
                bool(state.get("error")),
                state.get("status"),
                str(out_val or ""),
            )
            if is_err:
                metrics["tool_errors"] = int(metrics.get("tool_errors") or 0) + 1
            if is_denied:
                metrics["tool_denied"] = int(metrics.get("tool_denied") or 0) + 1
        elif ev_type == "step_finish":
            turns += 1
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else event.get("tokens")
            if isinstance(tokens, dict):
                s_in = _opt_int(tokens.get("input", tokens.get("inputTokens")))
                s_out = _opt_int(tokens.get("output", tokens.get("outputTokens")))
                s_reas = _opt_int(tokens.get("reasoning", tokens.get("reasoningTokens")))
                cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                s_cache = _opt_int(cache.get("read", tokens.get("cacheRead")))
                s_tot = _opt_int(tokens.get("total", tokens.get("totalTokens")))
                metrics["input_tokens"] = _add_opt_int(metrics["input_tokens"], s_in)
                metrics["output_tokens"] = _add_opt_int(metrics["output_tokens"], s_out)
                metrics["reasoning_tokens"] = _add_opt_int(metrics["reasoning_tokens"], s_reas)
                metrics["cached_tokens"] = _add_opt_int(metrics["cached_tokens"], s_cache)
                metrics["total_tokens"] = _add_opt_int(metrics["total_tokens"], s_tot)
                step_ctx = _compute_step_context_tokens(s_in, s_cache, s_out, s_reas, s_tot)
                last_ctx, explicit_compaction_pending, _ = _update_context_and_check_compaction(
                    metrics, step_ctx, last_ctx, explicit_compaction_pending
                )
                _extract_explicit_opencode_speed(metrics, event, part, s_in, s_out, s_reas)

    if parsed_events == 0:
        return raw_stdout, metrics

    if turns > 0:
        metrics["turns"] = turns
    metrics["tool_calls"] = tool_calls
    _finalize_token_metrics(metrics)
    combined_text = "".join(text_parts).strip() if text_parts else raw_stdout
    return combined_text, metrics


def _parse_pi_jsonl(raw_stdout: str) -> tuple[str, dict[str, int | None]]:
    """Parse ``pi --mode json`` JSONL output into final assistant text + session metrics."""
    metrics = _empty_metrics()
    assistant_texts: list[str] = []
    parsed_events = 0
    turns = 0
    tool_calls = 0
    last_ctx: int | None = None
    explicit_compaction_pending = False

    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_events += 1
        ev_type = str(event.get("type") or "")

        comp = _extract_explicit_compaction(ev_type, event)
        if comp is not None:
            metrics["compactions"] = int(metrics.get("compactions") or 0) + 1
            explicit_compaction_pending = True
            if comp.get("after_tokens") is not None:
                after_tok = int(comp["after_tokens"])
                metrics["context_tokens"] = after_tok
                last_ctx = after_tok

        if ev_type == "tool_execution_end":
            res = event.get("result")
            if isinstance(res, (dict, list)):
                out_str = json.dumps(res)
            elif res is not None:
                out_str = str(res)
            else:
                out_str = ""
            is_err, is_denied = _classify_tool_outcome(
                bool(event.get("isError", False)),
                event.get("status"),
                out_str,
            )
            if is_err:
                metrics["tool_errors"] = int(metrics.get("tool_errors") or 0) + 1
            if is_denied:
                metrics["tool_denied"] = int(metrics.get("tool_denied") or 0) + 1
        elif ev_type == "message_end":
            msg = event.get("message") if isinstance(event.get("message"), dict) else {}
            if msg.get("role") == "assistant":
                turns += 1
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    assistant_texts.append(content)
                elif isinstance(content, list):
                    msg_parts: list[str] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype == "text" and isinstance(block.get("text"), str):
                            msg_parts.append(block["text"])
                        elif btype in ("toolCall", "tool_use", "tool-call"):
                            tool_calls += 1
                    joined = "".join(msg_parts).strip()
                    if joined:
                        assistant_texts.append(joined)

                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else event.get("usage")
                if isinstance(usage, dict):
                    s_in = _opt_int(usage.get("input", usage.get("inputTokens")))
                    s_out = _opt_int(usage.get("output", usage.get("outputTokens")))
                    s_reas = _opt_int(usage.get("reasoning", usage.get("reasoningTokens")))
                    s_cache = _opt_int(usage.get("cacheRead", usage.get("cachedTokens")))
                    s_tot = _opt_int(usage.get("totalTokens", usage.get("total")))
                    metrics["input_tokens"] = _add_opt_int(metrics["input_tokens"], s_in)
                    metrics["output_tokens"] = _add_opt_int(metrics["output_tokens"], s_out)
                    metrics["cached_tokens"] = _add_opt_int(metrics["cached_tokens"], s_cache)
                    metrics["total_tokens"] = _add_opt_int(metrics["total_tokens"], s_tot)
                    step_ctx = _compute_step_context_tokens(s_in, s_cache, s_out, s_reas, s_tot)
                    last_ctx, explicit_compaction_pending, _ = _update_context_and_check_compaction(
                        metrics, step_ctx, last_ctx, explicit_compaction_pending
                    )
        elif ev_type == "tool_execution_start":
            # Only count here if assistant content didn't already carry toolCall blocks.
            pass

    if parsed_events == 0:
        return raw_stdout, metrics

    if turns > 0:
        metrics["turns"] = turns
    metrics["tool_calls"] = tool_calls
    _finalize_token_metrics(metrics)
    final_text = assistant_texts[-1] if assistant_texts else raw_stdout
    return final_text, metrics


class _OpencodeStreamObserver:
    """Incremental line observer for ``opencode run --format json`` stdout."""

    def __init__(
        self,
        on_event: Callable[[str, dict[str, Any]], None] | None,
        *,
        on_step_progress: Callable[[int, str], None] | None = None,
        opencode_session_id_getter: Callable[[], str | None] | None = None,
        run_started_ms: int | None = None,
        agent_name: str | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_step_progress = on_step_progress
        self._opencode_session_id_getter = opencode_session_id_getter
        self._run_started_ms = run_started_ms
        self._agent_name = agent_name
        self._metrics = _empty_metrics()
        self._turns = 0
        self._tool_calls = 0
        self._last_ctx: int | None = None
        self._explicit_compaction_pending = False
        self._step_start_ts: float = time.monotonic()
        self._first_tok_ts: float | None = None
        self._last_stream_ts: float | None = None

    def get_speed_metrics(self) -> dict[str, Any]:
        return {k: self._metrics.get(k) for k in _SPEED_METRIC_KEYS if self._metrics.get(k) is not None}

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(event_type, payload)

    def _emit_metrics(self) -> None:
        snapshot = dict(self._metrics)
        if self._turns > 0:
            snapshot["turns"] = self._turns
        snapshot["tool_calls"] = self._tool_calls
        _finalize_token_metrics(snapshot)
        self._emit("metrics", snapshot)

    def __call__(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        if not line.startswith("{"):
            self._emit("text", {"text": sanitize_output(line, 4000)})
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self._emit("text", {"text": sanitize_output(line, 4000)})
            return
        if not isinstance(event, dict):
            return

        ev_type = str(event.get("type") or "")
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        ev_ts = _extract_event_ts_s(event, part)

        if ev_type in ("step_start", "tool_use") and self._turns > 0 and self._on_step_progress is not None:
            self._on_step_progress(self._turns, "next_step")

        comp = _extract_explicit_compaction(ev_type, event, part)
        if comp is not None:
            self._metrics["compactions"] = int(self._metrics.get("compactions") or 0) + 1
            self._explicit_compaction_pending = True
            if comp.get("before_tokens") is None and self._last_ctx is not None:
                comp["before_tokens"] = self._last_ctx
            if comp.get("after_tokens") is not None:
                after_tok = int(comp["after_tokens"])
                self._metrics["context_tokens"] = after_tok
                self._last_ctx = after_tok
            self._emit("compaction", comp)
            self._emit_metrics()

        if ev_type == "step_start":
            self._step_start_ts = ev_ts
            self._first_tok_ts = None
            self._last_stream_ts = None
        elif ev_type == "text":
            t_obj = part.get("time") if isinstance(part.get("time"), dict) else {}
            t_start = _ms_to_seconds(t_obj.get("start") or t_obj.get("created")) or ev_ts
            t_end = _ms_to_seconds(t_obj.get("end") or t_obj.get("completed")) or ev_ts
            if self._first_tok_ts is None:
                self._first_tok_ts = t_start
            self._last_stream_ts = t_end
            chunk = part.get("text") if isinstance(part.get("text"), str) else event.get("text")
            if isinstance(chunk, str) and chunk:
                self._emit("text", {"text": chunk})
        elif ev_type in ("reasoning", "thinking"):
            t_obj = part.get("time") if isinstance(part.get("time"), dict) else {}
            t_start = _ms_to_seconds(t_obj.get("start") or t_obj.get("created")) or ev_ts
            t_end = _ms_to_seconds(t_obj.get("end") or t_obj.get("completed")) or ev_ts
            if self._first_tok_ts is None:
                self._first_tok_ts = t_start
            self._last_stream_ts = t_end
            chunk = part.get("text") if isinstance(part.get("text"), str) else (event.get("text") or event.get("thinking"))
            if isinstance(chunk, str) and chunk:
                self._emit("thinking", {"text": chunk})
        elif ev_type == "tool_use":
            self._tool_calls += 1
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool_name = str(part.get("tool") or part.get("name") or event.get("tool") or "tool")
            call_id = part.get("callID") or part.get("id") or event.get("callID")
            tool_input = state.get("input") if "input" in state else part.get("input")
            self._emit(
                "tool_call",
                {"tool": tool_name, "call_id": call_id, "input": tool_input},
            )
            out_val = state.get("error") if state.get("error") else state.get("output")
            is_err, is_denied = _classify_tool_outcome(
                bool(state.get("error")),
                state.get("status"),
                str(out_val or ""),
            )
            if is_err:
                self._metrics["tool_errors"] = int(self._metrics.get("tool_errors") or 0) + 1
            if is_denied:
                self._metrics["tool_denied"] = int(self._metrics.get("tool_denied") or 0) + 1
            if out_val is not None or is_err or is_denied:
                self._emit(
                    "tool_result",
                    {
                        "tool": tool_name,
                        "call_id": call_id,
                        "status": state.get("status"),
                        "is_error": is_err,
                        "is_denied": is_denied,
                        "output": sanitize_output(str(out_val or ""), 4000),
                    },
                )
            if is_err or is_denied:
                self._emit_metrics()
        elif ev_type == "step_finish":
            self._turns += 1
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else event.get("tokens")
            heuristic_comp: dict[str, Any] | None = None
            if isinstance(tokens, dict):
                s_in = _opt_int(tokens.get("input", tokens.get("inputTokens")))
                s_out = _opt_int(tokens.get("output", tokens.get("outputTokens")))
                s_reas = _opt_int(tokens.get("reasoning", tokens.get("reasoningTokens")))
                cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                s_cache = _opt_int(cache.get("read", tokens.get("cacheRead")))
                s_tot = _opt_int(tokens.get("total", tokens.get("totalTokens")))
                self._metrics["input_tokens"] = _add_opt_int(self._metrics["input_tokens"], s_in)
                self._metrics["output_tokens"] = _add_opt_int(self._metrics["output_tokens"], s_out)
                self._metrics["reasoning_tokens"] = _add_opt_int(self._metrics["reasoning_tokens"], s_reas)
                self._metrics["cached_tokens"] = _add_opt_int(self._metrics["cached_tokens"], s_cache)
                self._metrics["total_tokens"] = _add_opt_int(self._metrics["total_tokens"], s_tot)
                step_ctx = _compute_step_context_tokens(s_in, s_cache, s_out, s_reas, s_tot)
                self._last_ctx, self._explicit_compaction_pending, heuristic_comp = (
                    _update_context_and_check_compaction(
                        self._metrics, step_ctx, self._last_ctx, self._explicit_compaction_pending
                    )
                )
                if not _extract_explicit_opencode_speed(self._metrics, event, part, s_in, s_out, s_reas):
                    oc_sid = self._opencode_session_id_getter() if self._opencode_session_id_getter is not None else None
                    db_speed = (
                        _query_opencode_db_speed_metrics(
                            oc_sid,
                            min_created_ms=(self._run_started_ms - 1000) if self._run_started_ms else None,
                            agent_filter=self._agent_name,
                        )
                        if oc_sid
                        else None
                    )
                    if db_speed is not None:
                        _merge_speed_metrics(self._metrics, db_speed, overwrite=True)
                    elif self._first_tok_ts is not None:
                        p_s = self._first_tok_ts - self._step_start_ts
                        d_end = self._last_stream_ts if self._last_stream_ts is not None else ev_ts
                        d_s = d_end - self._first_tok_ts
                        d_tok = (s_out or 0) + (s_reas or 0)
                        _accumulate_speed_sample(
                            self._metrics,
                            prefill_tokens=s_in,
                            prefill_s=p_s if p_s >= 0.02 else None,
                            decode_tokens=d_tok if d_tok > 0 else None,
                            decode_s=d_s if d_s >= 0.02 else None,
                        )
            self._step_start_ts = ev_ts
            self._first_tok_ts = None
            self._last_stream_ts = None
            if heuristic_comp is not None:
                self._emit("compaction", heuristic_comp)
            self._emit_metrics()
            if self._on_step_progress is not None:
                self._on_step_progress(self._turns, "step_finish")


class _PiStreamObserver:
    """Incremental line observer for ``pi --mode json`` stdout."""

    def __init__(
        self,
        on_event: Callable[[str, dict[str, Any]], None] | None,
        *,
        on_step_progress: Callable[[int, str], None] | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_step_progress = on_step_progress
        self._metrics = _empty_metrics()
        self._turns = 0
        self._tool_calls = 0
        self._emitted_delta_for_turn = False
        self._tool_names_by_id: dict[str, str] = {}
        self._seen_exec_start_ids: set[str] = set()
        self._last_ctx: int | None = None
        self._explicit_compaction_pending = False
        self._step_start_ts: float = time.monotonic()
        self._first_tok_ts: float | None = None
        self._last_stream_ts: float | None = None

    def get_speed_metrics(self) -> dict[str, Any]:
        return {k: self._metrics.get(k) for k in _SPEED_METRIC_KEYS if self._metrics.get(k) is not None}

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(event_type, payload)

    def _emit_metrics(self) -> None:
        snapshot = dict(self._metrics)
        if self._turns > 0:
            snapshot["turns"] = self._turns
        snapshot["tool_calls"] = self._tool_calls
        _finalize_token_metrics(snapshot)
        self._emit("metrics", snapshot)

    def __call__(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return

        ev_type = str(event.get("type") or "")
        ev_ts = _extract_event_ts_s(event)
        if self._turns > 0 and self._on_step_progress is not None:
            msg_hdr = event.get("message") if isinstance(event.get("message"), dict) else {}
            if ev_type in ("turn_start", "tool_execution_start") or (
                ev_type == "message_start" and msg_hdr.get("role") == "assistant"
            ):
                self._on_step_progress(self._turns, "next_step")

        comp = _extract_explicit_compaction(ev_type, event)
        if comp is not None:
            self._metrics["compactions"] = int(self._metrics.get("compactions") or 0) + 1
            self._explicit_compaction_pending = True
            if comp.get("before_tokens") is None and self._last_ctx is not None:
                comp["before_tokens"] = self._last_ctx
            if comp.get("after_tokens") is not None:
                after_tok = int(comp["after_tokens"])
                self._metrics["context_tokens"] = after_tok
                self._last_ctx = after_tok
            self._emit("compaction", comp)
            self._emit_metrics()

        if ev_type == "turn_start" or (
            ev_type == "message_start"
            and isinstance(event.get("message"), dict)
            and event["message"].get("role") == "assistant"
        ):
            self._step_start_ts = ev_ts
            self._first_tok_ts = None
            self._last_stream_ts = None
        elif ev_type == "message_update":
            ame = event.get("assistantMessageEvent") if isinstance(event.get("assistantMessageEvent"), dict) else {}
            sub_type = str(ame.get("type") or "")
            if sub_type in ("text_delta", "thinking_delta", "toolcall_start", "toolcall_delta", "toolcall_end"):
                if self._first_tok_ts is None:
                    self._first_tok_ts = ev_ts
                self._last_stream_ts = ev_ts
            if sub_type == "text_delta" and isinstance(ame.get("delta"), str) and ame["delta"]:
                self._emitted_delta_for_turn = True
                self._emit("text", {"text": ame["delta"]})
            elif sub_type == "thinking_delta" and isinstance(ame.get("delta"), str) and ame["delta"]:
                self._emit("thinking", {"text": ame["delta"]})
            elif sub_type == "toolcall_end":
                tc = ame.get("toolCall") if isinstance(ame.get("toolCall"), dict) else {}
                cid = str(tc.get("id") or "")
                tname = str(tc.get("name") or "tool")
                if cid:
                    self._tool_names_by_id[cid] = tname
                if not cid or cid not in self._seen_exec_start_ids:
                    self._emit(
                        "tool_call",
                        {"tool": tname, "call_id": cid or None, "input": tc.get("arguments")},
                    )
        elif ev_type == "tool_execution_start":
            cid = str(event.get("toolCallId") or "")
            tname = str(event.get("toolName") or self._tool_names_by_id.get(cid) or "tool")
            if cid:
                self._tool_names_by_id[cid] = tname
                self._seen_exec_start_ids.add(cid)
            self._emit(
                "tool_call",
                {"tool": tname, "call_id": cid or None, "input": event.get("args")},
            )
        elif ev_type == "tool_execution_end":
            cid = str(event.get("toolCallId") or "")
            tname = str(event.get("toolName") or self._tool_names_by_id.get(cid) or "tool")
            res = event.get("result")
            if isinstance(res, (dict, list)):
                out_str = json.dumps(res)
            elif res is not None:
                out_str = str(res)
            else:
                out_str = ""
            is_err, is_denied = _classify_tool_outcome(
                bool(event.get("isError", False)),
                event.get("status"),
                out_str,
            )
            if is_err:
                self._metrics["tool_errors"] = int(self._metrics.get("tool_errors") or 0) + 1
            if is_denied:
                self._metrics["tool_denied"] = int(self._metrics.get("tool_denied") or 0) + 1
            self._emit(
                "tool_result",
                {
                    "tool": tname,
                    "call_id": cid or None,
                    "status": event.get("status"),
                    "is_error": is_err,
                    "is_denied": is_denied,
                    "output": sanitize_output(out_str, 4000),
                },
            )
            if is_err or is_denied:
                self._emit_metrics()
        elif ev_type == "message_end":
            msg = event.get("message") if isinstance(event.get("message"), dict) else {}
            if msg.get("role") == "assistant":
                self._turns += 1
                content = msg.get("content")
                msg_text = ""
                if isinstance(content, str) and content.strip():
                    msg_text = content
                elif isinstance(content, list):
                    parts: list[str] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype == "text" and isinstance(block.get("text"), str):
                            parts.append(block["text"])
                        elif btype in ("toolCall", "tool_use", "tool-call"):
                            self._tool_calls += 1
                    msg_text = "".join(parts).strip()

                if msg_text and not self._emitted_delta_for_turn:
                    self._emit("text", {"text": msg_text})
                self._emitted_delta_for_turn = False

                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else event.get("usage")
                heuristic_comp: dict[str, Any] | None = None
                if isinstance(usage, dict):
                    s_in = _opt_int(usage.get("input", usage.get("inputTokens")))
                    s_out = _opt_int(usage.get("output", usage.get("outputTokens")))
                    s_reas = _opt_int(usage.get("reasoning", usage.get("reasoningTokens")))
                    s_cache = _opt_int(usage.get("cacheRead", usage.get("cachedTokens")))
                    s_tot = _opt_int(usage.get("totalTokens", usage.get("total")))
                    self._metrics["input_tokens"] = _add_opt_int(self._metrics["input_tokens"], s_in)
                    self._metrics["output_tokens"] = _add_opt_int(self._metrics["output_tokens"], s_out)
                    self._metrics["cached_tokens"] = _add_opt_int(self._metrics["cached_tokens"], s_cache)
                    self._metrics["total_tokens"] = _add_opt_int(self._metrics["total_tokens"], s_tot)
                    step_ctx = _compute_step_context_tokens(s_in, s_cache, s_out, s_reas, s_tot)
                    self._last_ctx, self._explicit_compaction_pending, heuristic_comp = (
                        _update_context_and_check_compaction(
                            self._metrics, step_ctx, self._last_ctx, self._explicit_compaction_pending
                        )
                    )
                    if self._first_tok_ts is not None:
                        p_s = self._first_tok_ts - self._step_start_ts
                        d_end = self._last_stream_ts if self._last_stream_ts is not None else ev_ts
                        d_s = d_end - self._first_tok_ts
                        d_tok = (s_out or 0) + (s_reas or 0)
                        if (
                            s_cache is not None
                            and s_cache > 0
                            and s_in is not None
                            and s_tot is not None
                            and abs(s_in + (s_out or 0) + (s_reas or 0) - s_tot)
                            <= abs(s_in + s_cache + (s_out or 0) + (s_reas or 0) - s_tot)
                        ):
                            prefill_n = max(0, s_in - s_cache)
                        else:
                            prefill_n = s_in
                        _accumulate_speed_sample(
                            self._metrics,
                            prefill_tokens=prefill_n if (prefill_n and prefill_n > 0) else None,
                            prefill_s=p_s if p_s >= 0.02 else None,
                            decode_tokens=d_tok if d_tok > 0 else None,
                            decode_s=d_s if d_s >= 0.02 else None,
                        )
                self._step_start_ts = ev_ts
                self._first_tok_ts = None
                self._last_stream_ts = None
                if heuristic_comp is not None:
                    self._emit("compaction", heuristic_comp)
                self._emit_metrics()
                if self._on_step_progress is not None:
                    self._on_step_progress(self._turns, "step_finish")


def build_opencode_provider_overlay(
    role: RoleConfig,
    endpoint: EndpointConfig,
    effort: str | None = None,
    provider_timeout_seconds: int = 3600,
) -> dict[str, Any]:
    model_entry: dict[str, Any] = {
        "name": f"{role.model} ({endpoint.name})",
        "tool_call": True,
        "temperature": False,
        "reasoning": role.reasoning,
        "modalities": {"input": ["text"], "output": ["text"]},
        "limit": {"context": role.context_window, "output": role.max_tokens},
    }
    if role.reasoning:
        model_entry["interleaved"] = {"field": "reasoning_content"}
        model_entry["variants"] = {
            "low": {"reasoningEffort": "low"},
            "medium": {"reasoningEffort": "medium"},
            "high": {"reasoningEffort": "high"},
            "xhigh": {"reasoningEffort": "xhigh"},
        }
        if effort:
            model_entry["options"] = {"reasoningEffort": effort}
    return {
        "small_model": role.model_spec,
        "provider": {
            role.provider: {
                "npm": "@ai-sdk/openai-compatible",
                "name": endpoint.description or endpoint.name,
                "options": {
                    "baseURL": endpoint.openai_base_url,
                    "apiKey": endpoint.resolved_api_key(),
                    "timeout": max(30, int(provider_timeout_seconds)) * 1000,
                },
                "models": {role.model: model_entry},
            }
        },
    }


def build_opencode_multi_provider_overlay(
    role_endpoint_efforts: list[tuple[RoleConfig, EndpointConfig, str | None]],
    provider_timeout_seconds: int = 3600,
) -> dict[str, Any]:
    """Merge provider/model overlays for multiple roles (e.g., planner + executor)."""
    merged: dict[str, Any] = {}
    for role, endpoint, effort in role_endpoint_efforts:
        overlay = build_opencode_provider_overlay(
            role,
            endpoint,
            effort=effort,
            provider_timeout_seconds=provider_timeout_seconds,
        )
        merged = _deep_merge_dicts(merged, overlay)
    return merged


def _deep_merge_dicts(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in overlay.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate a child process and its process group gracefully, then force-kill if needed."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


_OPENCODE_STANDALONE_SUPPORTED: bool | None = None


def _opencode_supports_standalone() -> bool:
    """Return True if installed ``opencode run`` supports ``--standalone`` (required for OPENCODE_CONFIG_CONTENT overrides)."""
    global _OPENCODE_STANDALONE_SUPPORTED
    if _OPENCODE_STANDALONE_SUPPORTED is not None:
        return _OPENCODE_STANDALONE_SUPPORTED
    try:
        proc = subprocess.run(
            ["opencode", "run", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        supported = "--standalone" in ((proc.stdout or "") + (proc.stderr or ""))
    except Exception:  # noqa: BLE001
        supported = False
    _OPENCODE_STANDALONE_SUPPORTED = supported
    return supported


def _run_managed_subprocess(
    *,
    runner_name: str,
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int | None,
    max_output_chars: int,
    parser: Callable[[str], tuple[str, dict[str, int | None]]],
    role_name: str,
    cancel_event: threading.Event | None = None,
    on_process_start: Callable[[int | None, Callable[[], None]], None] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    line_observer: Callable[[str], None] | None = None,
    line_observer_factory: Callable[[Callable[[int, str], None]], Callable[[str], None]] | None = None,
    max_steps: int | None = None,
    step_limit_grace_seconds: float = 3.0,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "exit_code": 130,
            "cancelled": True,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": "Cancelled before start.",
        }

    started = time.monotonic()
    proc: subprocess.Popen[str] | None = None
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    step_lock = threading.Lock()
    step_state: dict[str, Any] = {"hit": False, "timer": None}

    def _cancel_grace_timer() -> None:
        timer = step_state["timer"]
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass
            step_state["timer"] = None

    def _trigger_step_limit() -> None:
        with step_lock:
            if step_state["hit"]:
                return
            step_state["hit"] = True
            _cancel_grace_timer()
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc)

    def _on_step_progress(turns: int, kind: str) -> None:
        if max_steps is None or max_steps <= 0:
            return
        if turns > max_steps or (turns >= max_steps and kind == "next_step"):
            _trigger_step_limit()
            return
        if turns >= max_steps and kind == "step_finish":
            with step_lock:
                if step_state["hit"] or step_state["timer"] is not None:
                    return
                timer = threading.Timer(
                    max(0.05, float(step_limit_grace_seconds)),
                    _trigger_step_limit,
                )
                timer.daemon = True
                step_state["timer"] = timer
                timer.start()

    active_observer = (
        line_observer_factory(_on_step_progress)
        if line_observer_factory is not None
        else line_observer
    )

    def _drain_stream(
        stream: Any,
        bucket: list[str],
        cb: Callable[[str], None] | None,
    ) -> None:
        if stream is None:
            return
        try:
            for line in stream:
                bucket.append(line)
                if cb is not None:
                    try:
                        cb(line)
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def _emit_stderr(line: str) -> None:
        if on_event is None:
            return
        cleaned = sanitize_output(line, 4000)
        if cleaned:
            on_event("stderr", {"text": cleaned})

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=True,
        )
        if on_process_start is not None:
            on_process_start(proc.pid, lambda p=proc: _kill_process_group(p))

        t_out = threading.Thread(
            target=_drain_stream,
            args=(proc.stdout, stdout_lines, active_observer),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain_stream,
            args=(proc.stderr, stderr_lines, _emit_stderr if on_event is not None else None),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        if timeout_seconds is not None and timeout_seconds > 0:
            proc.wait(timeout=timeout_seconds)
        else:
            proc.wait()
        with step_lock:
            _cancel_grace_timer()
            hit_step_limit = bool(step_state["hit"])
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        raw_stdout = "".join(stdout_lines)
        raw_stderr = "".join(stderr_lines)
        duration = round(time.monotonic() - started, 2)
        parsed_text, metrics = parser(raw_stdout)
        obs_speed_fn = getattr(active_observer, "get_speed_metrics", None)
        if callable(obs_speed_fn):
            _merge_speed_metrics(metrics, obs_speed_fn(), overwrite=False)

        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "exit_code": 130,
                "cancelled": True,
                "duration_s": duration,
                "metrics": metrics,
                "output": sanitize_output(parsed_text or "Cancelled by coordinator.", max_output_chars),
            }

        if hit_step_limit:
            notice = f"Stopped after reaching max_steps limit ({max_steps}) running role '{role_name}' on {runner_name}."
            combined_out = (
                f"{notice}\n\n{sanitize_output(parsed_text, max_output_chars)}"
                if parsed_text
                else notice
            )
            return {
                "ok": False,
                "exit_code": 125,
                "step_limit_reached": True,
                "duration_s": duration,
                "metrics": metrics,
                "output": sanitize_output(combined_out, max_output_chars),
            }

        stdout = sanitize_output(parsed_text, max_output_chars)
        stderr = sanitize_output(raw_stderr, max_chars=4000)

        if proc.returncode == 0:
            body = stdout or stderr or "(no output)"
            return {"ok": True, "exit_code": 0, "duration_s": duration, "metrics": metrics, "output": body}

        combined = "\n\n".join(part for part in (stdout, f"stderr:\n{stderr}" if stderr else "") if part)
        return {
            "ok": False,
            "exit_code": proc.returncode,
            "duration_s": duration,
            "metrics": metrics,
            "output": sanitize_output(
                combined or f"{runner_name} exited with status {proc.returncode}", max_output_chars
            ),
        }
    except subprocess.TimeoutExpired:
        with step_lock:
            _cancel_grace_timer()
        duration = round(time.monotonic() - started, 2)
        if proc is not None:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        if t_out is not None:
            t_out.join(timeout=1.0)
        if t_err is not None:
            t_err.join(timeout=1.0)
        raw_stdout = "".join(stdout_lines)
        partial_text, partial_metrics = parser(raw_stdout) if raw_stdout else ("", _empty_metrics())
        obs_speed_fn = getattr(active_observer, "get_speed_metrics", None)
        if callable(obs_speed_fn):
            _merge_speed_metrics(partial_metrics, obs_speed_fn(), overwrite=False)
        notice = f"Timed out after {timeout_seconds}s running role '{role_name}' on {runner_name}."
        combined_out = (
            f"{notice}\n\n{sanitize_output(partial_text, max_output_chars)}"
            if partial_text
            else notice
        )
        return {
            "ok": False,
            "exit_code": 124,
            "duration_s": duration,
            "metrics": partial_metrics,
            "output": sanitize_output(combined_out, max_output_chars),
        }
    except Exception as exc:  # noqa: BLE001
        with step_lock:
            _cancel_grace_timer()
        duration = round(time.monotonic() - started, 2)
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc)
        return {
            "ok": False,
            "exit_code": 1,
            "duration_s": duration,
            "metrics": _empty_metrics(),
            "output": f"Failed to execute {runner_name}: {exc}",
        }
    finally:
        with step_lock:
            _cancel_grace_timer()


def run_opencode(
    role: RoleConfig,
    endpoint: EndpointConfig,
    prompt: str,
    cwd: Path,
    effort: str,
    timeout_seconds: int | None,
    max_output_chars: int = 12000,
    provider_timeout_seconds: int = 3600,
    cancel_event: threading.Event | None = None,
    on_process_start: Callable[[int | None, Callable[[], None]], None] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    opencode_extra_config: dict[str, Any] | None = None,
    raw_prompt: bool = False,
    is_orchestrator: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    if effort not in EFFORT_LEVELS:
        return {
            "ok": False,
            "exit_code": 2,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": f"Invalid reasoning_effort '{effort}'; expected one of {EFFORT_LEVELS}.",
        }
    if not shutil.which("opencode"):
        return {
            "ok": False,
            "exit_code": 127,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": "OpenCode CLI ('opencode') was not found in PATH.",
        }

    env = _build_subprocess_env(extra_env=extra_env, is_orchestrator=is_orchestrator)
    existing_cfg: dict[str, Any] = {}
    raw_existing = env.get("OPENCODE_CONFIG_CONTENT", "").strip()
    if raw_existing:
        try:
            parsed = json.loads(raw_existing)
            if isinstance(parsed, dict):
                existing_cfg = parsed
        except json.JSONDecodeError:
            pass

    overlay = build_opencode_provider_overlay(
        role,
        endpoint,
        effort=effort,
        provider_timeout_seconds=provider_timeout_seconds,
    )
    merged_cfg = _deep_merge_dicts(existing_cfg, overlay)
    if role.max_steps is not None and int(role.max_steps) > 0:
        merged_cfg = _deep_merge_dicts(
            merged_cfg,
            {"agent": {role.opencode_agent: {"steps": int(role.max_steps)}}},
        )
    if opencode_extra_config:
        merged_cfg = _deep_merge_dicts(merged_cfg, opencode_extra_config)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged_cfg, separators=(",", ":"))

    final_prompt = prompt.strip() if raw_prompt else format_worker_prompt(prompt, is_scout=role.is_scout)
    cmd = ["opencode", "run"]
    if _opencode_supports_standalone():
        cmd.append("--standalone")
    if session_id:
        cmd.extend(["--session", session_id])
    cmd.extend([
        "--agent",
        role.opencode_agent,
        "-m",
        role.model_spec,
        "--format",
        "json",
        "--",
        final_prompt,
    ])

    captured_sid: dict[str, str | None] = {"value": session_id or None}
    run_started_ms = int(time.time() * 1000)

    def _make_observer(on_step_progress: Callable[[int, str], None]) -> Callable[[str], None]:
        inner_observer = _OpencodeStreamObserver(
            on_event,
            on_step_progress=on_step_progress,
            opencode_session_id_getter=lambda: captured_sid["value"],
            run_started_ms=run_started_ms,
            agent_name=role.opencode_agent,
        )

        def _observer(raw_line: str) -> None:
            if captured_sid["value"] is None:
                stripped = raw_line.strip()
                if stripped.startswith("{"):
                    try:
                        ev = json.loads(stripped)
                    except json.JSONDecodeError:
                        ev = None
                    if isinstance(ev, dict):
                        sid = _extract_session_id_from_event(ev)
                        if sid:
                            captured_sid["value"] = sid
            inner_observer(raw_line)

        _observer.get_speed_metrics = inner_observer.get_speed_metrics  # type: ignore[attr-defined]
        return _observer

    result = _run_managed_subprocess(
        runner_name="opencode",
        cmd=cmd,
        cwd=cwd,
        env=env,
        timeout_seconds=timeout_seconds,
        max_output_chars=max_output_chars,
        parser=_parse_opencode_jsonl,
        role_name=role.name,
        cancel_event=cancel_event,
        on_process_start=on_process_start,
        on_event=on_event,
        line_observer_factory=_make_observer,
        max_steps=role.max_steps,
    )
    if captured_sid["value"]:
        db_speed = _query_opencode_db_speed_metrics(
            captured_sid["value"],
            min_created_ms=run_started_ms - 1000,
            agent_filter=role.opencode_agent,
        )
        if db_speed is not None and isinstance(result.get("metrics"), dict):
            _merge_speed_metrics(result["metrics"], db_speed, overwrite=True)
    result["opencode_session_id"] = captured_sid["value"]
    return result


def _pi_models_has_target(agent_dir: Path, provider: str, model_id: str, expected_base_url: str) -> bool:
    models_file = agent_dir / "models.json"
    if not models_file.is_file():
        return False
    try:
        data = json.loads(models_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    prov = (data.get("providers") or {}).get(provider)
    if not isinstance(prov, dict):
        return False
    if str(prov.get("baseUrl", "")).rstrip("/") != expected_base_url.rstrip("/"):
        return False
    for entry in prov.get("models") or []:
        if isinstance(entry, dict) and entry.get("id") == model_id:
            return True
    return False


def _build_ephemeral_pi_models(role: RoleConfig, endpoint: EndpointConfig) -> dict[str, Any]:
    return {
        "providers": {
            role.provider: {
                "baseUrl": endpoint.openai_base_url,
                "api": "openai-completions",
                "apiKey": endpoint.resolved_api_key(),
                "models": [
                    {
                        "id": role.model,
                        "name": f"{role.model} ({role.provider})",
                        "reasoning": role.reasoning,
                        "input": ["text"],
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        "contextWindow": role.context_window,
                        "maxTokens": role.max_tokens,
                    }
                ],
            }
        }
    }


def run_pi(
    role: RoleConfig,
    endpoint: EndpointConfig,
    prompt: str,
    cwd: Path,
    effort: str,
    timeout_seconds: int | None,
    max_output_chars: int = 12000,
    cancel_event: threading.Event | None = None,
    on_process_start: Callable[[int | None, Callable[[], None]], None] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    raw_prompt: bool = False,
    is_orchestrator: bool = False,
) -> dict[str, Any]:
    if effort not in EFFORT_LEVELS:
        return {
            "ok": False,
            "exit_code": 2,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": f"Invalid reasoning_effort '{effort}'; expected one of {EFFORT_LEVELS}.",
        }
    if not shutil.which("pi"):
        return {
            "ok": False,
            "exit_code": 127,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": "Pi CLI ('pi') was not found in PATH.",
        }

    env = _build_subprocess_env(extra_env=extra_env, is_orchestrator=is_orchestrator)
    default_agent_dir = Path(
        env.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi" / "agent"))
    ).expanduser()

    tmp_dir_obj: tempfile.TemporaryDirectory[str] | None = None
    started = time.monotonic()
    try:
        if not _pi_models_has_target(default_agent_dir, role.provider, role.model, endpoint.openai_base_url):
            tmp_dir_obj = tempfile.TemporaryDirectory(prefix="local-ai-pi-")
            tmp_agent_dir = Path(tmp_dir_obj.name)
            (tmp_agent_dir / "models.json").write_text(
                json.dumps(_build_ephemeral_pi_models(role, endpoint), indent=2),
                encoding="utf-8",
            )
            env["PI_CODING_AGENT_DIR"] = str(tmp_agent_dir)

        tools_arg = "read,grep,find,ls" if role.is_scout else "read,grep,find,ls,edit,write,bash"
        cmd = [
            "pi",
            "-p",
            "--no-session",
            "--mode",
            "json",
            "--no-mcp",
            "--no-extensions",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--offline",
            "--provider",
            role.provider,
            "--model",
            role.model,
            "--thinking",
            effort,
            "--tools",
            tools_arg,
            "--append-system-prompt",
            role.system_instructions,
        ]
        pi_scout_skill = default_pi_scout_skill_path()
        if role.is_scout and pi_scout_skill.is_file():
            cmd.extend(["--skill", str(pi_scout_skill)])
        final_prompt = prompt.strip() if raw_prompt else format_worker_prompt(prompt, is_scout=role.is_scout)
        cmd.extend(["--", final_prompt])

        return _run_managed_subprocess(
            runner_name="pi",
            cmd=cmd,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            max_output_chars=max_output_chars,
            parser=_parse_pi_jsonl,
            role_name=role.name,
            cancel_event=cancel_event,
            on_process_start=on_process_start,
            on_event=on_event,
            line_observer_factory=lambda on_step: _PiStreamObserver(on_event, on_step_progress=on_step),
            max_steps=role.max_steps,
        )
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()


def _resolve_tool_path(root: Path, raw_path: str) -> Path:
    if not raw_path or raw_path == ".":
        return root
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


def _is_within_root(root: Path, resolved: Path) -> bool:
    return resolved == root or root in resolved.parents


def validate_scout_command(command: str) -> str | None:
    stripped = command.strip()
    if not stripped:
        return "Empty command is not allowed."
    for pat in SCOUT_CMD_DENY_PATTERNS:
        if fnmatch.fnmatch(stripped, pat):
            return f"Blocked by read-only scout deny policy ({pat!r})."
    segments = [seg.strip() for seg in re.split(r"\s*(?:\|\||&&|;|\|)\s*", stripped) if seg.strip()]
    if not segments:
        return "Empty command is not allowed."
    for seg in segments:
        for pat in SCOUT_CMD_DENY_PATTERNS:
            if fnmatch.fnmatch(seg, pat):
                return f"Blocked segment {seg!r} by read-only scout deny policy ({pat!r})."
        if not any(fnmatch.fnmatch(seg, pat) for pat in SCOUT_CMD_ALLOW_PATTERNS):
            return f"Command segment {seg!r} is not in the read-only scout allowlist."
    return None


def validate_worker_command(command: str, *, is_orchestrator: bool = False) -> str | None:
    stripped = command.strip()
    if not stripped:
        return "Empty command is not allowed."
    for pat in WORKER_CMD_DENY_PATTERNS:
        if fnmatch.fnmatch(stripped, pat):
            return f"Blocked by worker safety policy ({pat!r})."
    if is_orchestrator or orchestrator_depth() >= 1:
        for pat in ORCHESTRATED_CMD_DENY_PATTERNS:
            if fnmatch.fnmatch(stripped, pat):
                return f"Blocked by orchestrator safety policy ({pat!r})."
    return None


def _build_sdk_tools(
    root: Path,
    is_scout: bool,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    is_orchestrator: bool = False,
    tool_stats: dict[str, int] | None = None,
) -> list[Any]:
    """Build thread-safe tools that resolve all paths/commands explicitly against ``root``."""

    def _emit_tool(tool_name: str, args_payload: dict[str, Any], fn: Callable[[], str]) -> str:
        if on_event is not None:
            try:
                on_event("tool_call", {"tool": tool_name, "input": args_payload})
            except Exception:  # noqa: BLE001
                pass
        res = fn()
        res_str = str(res)
        raw_err = res_str.startswith(("Error:", "Error ", "Denied:", "Search error", "Invalid regex"))
        is_err, is_denied = _classify_tool_outcome(raw_err, None, res_str)
        if tool_stats is not None:
            tool_stats["tool_calls"] = tool_stats.get("tool_calls", 0) + 1
            if is_err:
                tool_stats["tool_errors"] = tool_stats.get("tool_errors", 0) + 1
            if is_denied:
                tool_stats["tool_denied"] = tool_stats.get("tool_denied", 0) + 1
        if on_event is not None:
            try:
                on_event(
                    "tool_result",
                    {
                        "tool": tool_name,
                        "is_error": is_err,
                        "is_denied": is_denied,
                        "output": sanitize_output(res_str, 4000),
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        return res

    def read_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read UTF-8 text lines from a file resolved relative to the task working directory."""
        def _run() -> str:
            target = _resolve_tool_path(root, path)
            if not target.is_file():
                return f"Error: file not found: {target}"
            start = max(1, int(start_line))
            end = max(start, min(int(end_line), start + 399))
            try:
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception as exc:  # noqa: BLE001
                return f"Error reading {target}: {exc}"
            total = len(lines)
            chunk = [f"{idx}: {lines[idx - 1]}" for idx in range(start, min(end, total) + 1)]
            header = f"File: {target} (showing lines {start}-{min(end, total)} of {total})"
            return sanitize_output(header + "\n" + "\n".join(chunk), max_chars=24000)

        return _emit_tool("read_file", {"path": path, "start_line": start_line, "end_line": end_line}, _run)

    def list_directory(path: str = ".", max_entries: int = 200) -> str:
        """List directory entries resolved relative to the task working directory."""
        def _run() -> str:
            target = _resolve_tool_path(root, path)
            if not target.is_dir():
                return f"Error: directory not found: {target}"
            limit = max(1, min(int(max_entries), 500))
            try:
                entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name))
            except Exception as exc:  # noqa: BLE001
                return f"Error listing {target}: {exc}"
            rendered = [f"{e.name}/" if e.is_dir() else e.name for e in entries[:limit]]
            suffix = f"\n... ({len(entries) - limit} more entries)" if len(entries) > limit else ""
            return f"Directory: {target}\n" + "\n".join(rendered) + suffix

        return _emit_tool("list_directory", {"path": path, "max_entries": max_entries}, _run)

    def search_files(pattern: str, path: str = ".", glob: str = "", max_matches: int = 100) -> str:
        """Search file contents using regex, resolved relative to the task working directory."""
        def _run() -> str:
            target = _resolve_tool_path(root, path)
            if not target.exists():
                return f"Error: path not found: {target}"
            limit = max(1, min(int(max_matches), 300))
            rg_bin = shutil.which("rg")
            if rg_bin:
                cmd = [rg_bin, "--line-number", "--no-heading", "--color", "never"]
                if glob:
                    cmd.extend(["--glob", glob])
                cmd.extend(["-e", pattern, str(target)])
                proc = subprocess.run(
                    cmd,
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=_clean_subprocess_env(),
                    check=False,
                )
                if proc.returncode in (0, 1):
                    lines = proc.stdout.splitlines()
                    if not lines:
                        return f"No matches for {pattern!r} in {target}."
                    out = "\n".join(lines[:limit])
                    if len(lines) > limit:
                        out += f"\n... ({len(lines) - limit} more matches)"
                    return sanitize_output(out, max_chars=24000)
                return f"Search error (exit {proc.returncode}): {sanitize_output(proc.stderr, 2000)}"

            try:
                regex = re.compile(pattern)
            except re.error as exc:
                return f"Invalid regex {pattern!r}: {exc}"
            matches: list[str] = []
            files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
            for file_path in files:
                if ".git" in file_path.parts:
                    continue
                if glob and not fnmatch.fnmatch(file_path.name, glob):
                    continue
                try:
                    for lineno, line in enumerate(
                        file_path.read_text(encoding="utf-8", errors="replace").splitlines(),
                        start=1,
                    ):
                        if regex.search(line):
                            matches.append(f"{file_path}:{lineno}:{line}")
                            if len(matches) >= limit:
                                return sanitize_output("\n".join(matches), max_chars=24000)
                except OSError:
                    continue
            return sanitize_output("\n".join(matches), max_chars=24000) if matches else f"No matches for {pattern!r}."

        return _emit_tool("search_files", {"pattern": pattern, "path": path, "glob": glob}, _run)

    def run_readonly_command(command: str, timeout_seconds: int = 60) -> str:
        """Execute an allowlisted read-only diagnostic shell command in the task working directory."""
        def _run() -> str:
            violation = validate_scout_command(command)
            if violation:
                return f"Denied: {violation}"
            timeout = max(5, min(int(timeout_seconds), 120))
            try:
                proc = subprocess.run(
                    ["bash", "-lc", command],
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=_clean_subprocess_env(),
                    check=False,
                )
                out = "\n".join(
                    part
                    for part in (
                        sanitize_output(proc.stdout, 16000),
                        f"stderr:\n{sanitize_output(proc.stderr, 4000)}" if proc.stderr.strip() else "",
                    )
                    if part
                )
                return f"exit_code={proc.returncode}\n{out or '(no output)'}"
            except subprocess.TimeoutExpired:
                return f"Error: command timed out after {timeout}s."
            except Exception as exc:  # noqa: BLE001
                return f"Error executing command: {exc}"

        return _emit_tool("run_readonly_command", {"command": command}, _run)

    if is_scout:
        return [read_file, list_directory, search_files, run_readonly_command]

    def write_file(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 file inside the task working directory."""
        def _run() -> str:
            target = _resolve_tool_path(root, path)
            if not _is_within_root(root, target):
                return f"Denied: refusing to write outside working directory {root}: {target}"
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                return f"Wrote {len(content)} chars to {target}."
            except Exception as exc:  # noqa: BLE001
                return f"Error writing {target}: {exc}"

        return _emit_tool("write_file", {"path": path, "chars": len(content)}, _run)

    def edit_file(path: str, target_text: str, replacement_text: str) -> str:
        """Replace exact text inside a UTF-8 file within the task working directory."""
        def _run() -> str:
            target = _resolve_tool_path(root, path)
            if not _is_within_root(root, target):
                return f"Denied: refusing to edit outside working directory {root}: {target}"
            if not target.is_file():
                return f"Error: file not found: {target}"
            if not target_text:
                return "Error: target_text must not be empty."
            try:
                original = target.read_text(encoding="utf-8")
                count = original.count(target_text)
                if count == 0:
                    return f"Error: target_text not found in {target}."
                updated = original.replace(target_text, replacement_text)
                target.write_text(updated, encoding="utf-8")
                return f"Replaced {count} occurrence(s) in {target}."
            except Exception as exc:  # noqa: BLE001
                return f"Error editing {target}: {exc}"

        return _emit_tool("edit_file", {"path": path}, _run)

    def run_command(command: str, timeout_seconds: int = 120) -> str:
        """Run a build, test, or inspection shell command in the task working directory."""
        def _run() -> str:
            violation = validate_worker_command(command, is_orchestrator=is_orchestrator)
            if violation:
                return f"Denied: {violation}"
            timeout = max(5, min(int(timeout_seconds), 3600 if is_orchestrator else 300))
            try:
                proc = subprocess.run(
                    ["bash", "-lc", command],
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=_build_subprocess_env(extra_env=extra_env, is_orchestrator=is_orchestrator),
                    check=False,
                )
                out = "\n".join(
                    part
                    for part in (
                        sanitize_output(proc.stdout, 16000),
                        f"stderr:\n{sanitize_output(proc.stderr, 4000)}" if proc.stderr.strip() else "",
                    )
                    if part
                )
                return f"exit_code={proc.returncode}\n{out or '(no output)'}"
            except subprocess.TimeoutExpired:
                return f"Error: command timed out after {timeout}s."
            except Exception as exc:  # noqa: BLE001
                return f"Error executing command: {exc}"

        return _emit_tool("run_command", {"command": command}, _run)

    return [read_file, list_directory, search_files, write_file, edit_file, run_command]


def run_sdk(
    role: RoleConfig,
    endpoint: EndpointConfig,
    prompt: str,
    cwd: Path,
    effort: str,
    timeout_seconds: int | None,
    max_output_chars: int = 12000,
    cancel_event: threading.Event | None = None,
    on_process_start: Callable[[int | None, Callable[[], None]], None] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    raw_prompt: bool = False,
    is_orchestrator: bool = False,
) -> dict[str, Any]:
    if effort not in EFFORT_LEVELS:
        return {
            "ok": False,
            "exit_code": 2,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": f"Invalid reasoning_effort '{effort}'; expected one of {EFFORT_LEVELS}.",
        }
    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "exit_code": 130,
            "cancelled": True,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": "Cancelled before start.",
        }

    try:
        from google.antigravity import (
            Agent,
            AgentBehavior,
            CapabilitiesConfig,
            CompactionConfig,
            LocalOpenAIAgentConfig,
        )
        from google.antigravity.hooks import policy
        from google.antigravity.types import BudgetConfig, StepSource
    except ImportError as exc:
        return {
            "ok": False,
            "exit_code": 127,
            "duration_s": 0.0,
            "metrics": _empty_metrics(),
            "output": (
                f"google.antigravity Python SDK is not available ({exc}). "
                "Run 'local-ai-sdk-install' or add the SDK environment to PYTHONPATH."
            ),
        }

    root = cwd.resolve()
    sdk_tool_stats: dict[str, int] = {"tool_calls": 0, "tool_errors": 0, "tool_denied": 0}
    tools = _build_sdk_tools(
        root,
        is_scout=role.is_scout,
        on_event=on_event,
        extra_env=extra_env,
        is_orchestrator=is_orchestrator,
        tool_stats=sdk_tool_stats,
    )
    system_instructions = (
        f"{role.system_instructions}\n\n"
        f"Working directory: {root}\n"
        f"Reasoning effort target: {effort}\n"
        "All relative paths passed to tools resolve against the working directory above."
    )
    formatted_prompt = prompt.strip() if raw_prompt else format_worker_prompt(prompt, is_scout=role.is_scout)

    save_dir = tempfile.mkdtemp(prefix="local-ai-sdk-")
    started = time.monotonic()

    async def _execute() -> tuple[str, dict[str, int | None]]:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if on_process_start is not None and task is not None:
            on_process_start(None, lambda l=loop, t=task: l.call_soon_threadsafe(t.cancel))
        config_kwargs: dict[str, Any] = {
            "model": role.model,
            "base_url": endpoint.openai_base_url,
            "system_instructions": system_instructions,
            "capabilities": CapabilitiesConfig(
                enabled_tools=[],
                enable_subagents=False,
                agent_behavior=AgentBehavior.MINIMAL,
            ),
            "tools": tools,
            "policies": [policy.allow_all()],
            "workspaces": [str(root)],
            "save_dir": save_dir,
            "compaction_config": CompactionConfig(token_threshold=role.compaction_threshold),
            "budget_config": BudgetConfig(max_model_calls=role.max_steps),
            "env": {"NO_COLOR": "1", "CLICOLOR": "0"},
        }
        api_key = endpoint.resolved_api_key()
        if api_key and api_key != "local":
            config_kwargs["api_key"] = api_key
        config = LocalOpenAIAgentConfig(**config_kwargs)
        async with Agent(config) as sdk_agent:
            response = await sdk_agent.chat(formatted_prompt)
            text = await response.text()
            metrics = _empty_metrics()
            try:
                conv = sdk_agent.conversation
                if not text and getattr(conv, "last_response", ""):
                    text = conv.last_response
                usage = getattr(conv, "total_usage", None)
                if usage is not None:
                    metrics["input_tokens"] = getattr(usage, "prompt_token_count", None)
                    metrics["output_tokens"] = getattr(usage, "candidates_token_count", None)
                    metrics["reasoning_tokens"] = getattr(usage, "thoughts_token_count", None)
                    metrics["cached_tokens"] = getattr(usage, "cached_content_token_count", None)
                    metrics["total_tokens"] = getattr(usage, "total_token_count", None)
                    _finalize_token_metrics(metrics)
                history = getattr(conv, "history", None) or []
                model_step_indices: set[int] = set()
                model_steps_no_idx = 0
                seen_tool_ids: set[str] = set()
                anon_tool_calls = 0
                for step in history:
                    if getattr(step, "source", None) == StepSource.MODEL:
                        s_idx = getattr(step, "step_index", None)
                        if isinstance(s_idx, int):
                            model_step_indices.add(s_idx)
                        else:
                            model_steps_no_idx += 1
                    for call in getattr(step, "tool_calls", None) or []:
                        cid = getattr(call, "id", None)
                        if cid:
                            seen_tool_ids.add(str(cid))
                        else:
                            anon_tool_calls += 1
                turns = len(model_step_indices) + model_steps_no_idx
                if turns > 0:
                    metrics["turns"] = turns
                metrics["tool_calls"] = max(len(seen_tool_ids) + anon_tool_calls, sdk_tool_stats["tool_calls"])
                metrics["tool_errors"] = sdk_tool_stats["tool_errors"]
                metrics["tool_denied"] = sdk_tool_stats["tool_denied"]
            except Exception:  # noqa: BLE001
                metrics["tool_errors"] = sdk_tool_stats["tool_errors"]
                metrics["tool_denied"] = sdk_tool_stats["tool_denied"]
                pass
            if on_event is not None:
                if text:
                    on_event("text", {"text": sanitize_output(text, max_output_chars)})
                on_event("metrics", dict(metrics))
            return text, metrics

    try:
        coro = (
            asyncio.wait_for(_execute(), timeout=float(timeout_seconds))
            if (timeout_seconds is not None and timeout_seconds > 0)
            else _execute()
        )
        raw_text, metrics = asyncio.run(coro)
        duration = round(time.monotonic() - started, 2)
        output = sanitize_output(raw_text or "(no output)", max_output_chars)
        return {"ok": True, "exit_code": 0, "duration_s": duration, "metrics": metrics, "output": output}
    except asyncio.TimeoutError:
        duration = round(time.monotonic() - started, 2)
        return {
            "ok": False,
            "exit_code": 124,
            "duration_s": duration,
            "metrics": _empty_metrics(),
            "output": f"Timed out after {timeout_seconds}s running role '{role.name}' on sdk.",
        }
    except asyncio.CancelledError:
        duration = round(time.monotonic() - started, 2)
        return {
            "ok": False,
            "exit_code": 130,
            "cancelled": True,
            "duration_s": duration,
            "metrics": _empty_metrics(),
            "output": "Cancelled by coordinator.",
        }
    except Exception as exc:  # noqa: BLE001
        duration = round(time.monotonic() - started, 2)
        return {
            "ok": False,
            "exit_code": 1,
            "duration_s": duration,
            "metrics": _empty_metrics(),
            "output": sanitize_output(f"SDK runner failed for '{role.name}': {exc}", max_output_chars),
        }
    finally:
        shutil.rmtree(save_dir, ignore_errors=True)


def run_worker_backend(
    backend: str,
    role: RoleConfig,
    endpoint: EndpointConfig,
    prompt: str,
    cwd: Path,
    effort: str,
    timeout_seconds: int | None,
    max_output_chars: int = 12000,
    provider_timeout_seconds: int = 3600,
    cancel_event: threading.Event | None = None,
    on_process_start: Callable[[int | None, Callable[[], None]], None] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    opencode_extra_config: dict[str, Any] | None = None,
    raw_prompt: bool = False,
    is_orchestrator: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    if backend == "opencode":
        return run_opencode(
            role,
            endpoint,
            prompt,
            cwd,
            effort,
            timeout_seconds,
            max_output_chars,
            provider_timeout_seconds=provider_timeout_seconds,
            cancel_event=cancel_event,
            on_process_start=on_process_start,
            on_event=on_event,
            extra_env=extra_env,
            opencode_extra_config=opencode_extra_config,
            raw_prompt=raw_prompt,
            is_orchestrator=is_orchestrator,
            session_id=session_id,
        )
    if backend == "pi":
        return run_pi(
            role,
            endpoint,
            prompt,
            cwd,
            effort,
            timeout_seconds,
            max_output_chars,
            cancel_event=cancel_event,
            on_process_start=on_process_start,
            on_event=on_event,
            extra_env=extra_env,
            raw_prompt=raw_prompt,
            is_orchestrator=is_orchestrator,
        )
    if backend == "sdk":
        return run_sdk(
            role,
            endpoint,
            prompt,
            cwd,
            effort,
            timeout_seconds,
            max_output_chars,
            cancel_event=cancel_event,
            on_process_start=on_process_start,
            on_event=on_event,
            extra_env=extra_env,
            raw_prompt=raw_prompt,
            is_orchestrator=is_orchestrator,
        )
    return {
        "ok": False,
        "exit_code": 2,
        "duration_s": 0.0,
        "metrics": _empty_metrics(),
        "output": f"Unsupported backend: {backend!r}",
    }


def build_status_report(cfg: OrchestratorConfig) -> dict[str, Any]:
    roles_by_endpoint: dict[str, list[str]] = {}
    for role in cfg.roles.values():
        roles_by_endpoint.setdefault(role.endpoint, []).append(role.model)

    endpoints_report = {
        ep_name: probe_endpoint(ep, sorted(set(roles_by_endpoint.get(ep_name, []))))
        for ep_name, ep in cfg.endpoints.items()
    }
    roles_report = {
        role_name: {
            "endpoint": role.endpoint,
            "provider": role.provider,
            "model": role.model,
            "mode": role.mode,
            "max_concurrency": role.max_concurrency,
            "context_window": role.context_window,
            "max_tokens": role.max_tokens,
            "default_effort": role.default_effort,
            "opencode_agent": role.opencode_agent,
            "timeout_seconds": role.timeout_seconds or cfg.default_timeout_seconds,
            "description": role.description,
        }
        for role_name, role in cfg.roles.items()
    }
    return {
        "config_path": str(cfg.config_path),
        "config_loaded": cfg.exists and cfg.load_error is None,
        "config_error": cfg.load_error,
        "timeouts": {
            "default_timeout_seconds": cfg.default_timeout_seconds,
            "max_timeout_seconds": cfg.max_timeout_seconds,
            "prewarm_timeout_seconds": cfg.prewarm_timeout_seconds,
            "provider_timeout_seconds": cfg.provider_timeout_seconds,
        },
        "backends": backend_status_summary(cfg.default_backend),
        "endpoints": endpoints_report,
        "roles": roles_report,
    }
