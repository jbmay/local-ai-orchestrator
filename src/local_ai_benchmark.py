#!/usr/bin/env python3
"""Out-of-band role benchmarking to measure tok/s and seed scheduler EWMA baselines."""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import random
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from local_ai_config import (
    BACKENDS,
    EndpointConfig,
    OrchestratorConfig,
    RoleConfig,
    __version__,
    allowed_roles_from_env,
    check_role_dispatch_policy,
    effective_role_concurrency,
    http_request_json,
    load_config,
    sanitize_output,
)
from local_ai_runner import prewarm_model, resolve_backend, run_worker_backend
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake

BENCHMARK_MODES = ("api", "worker")
MAX_BENCHMARK_CONTEXT_TOKENS = 2_097_152

_API_BENCH_PROMPT = (
    "Write a concise Python 3.10+ helper module (no external imports) with functions to parse "
    "and compare semantic version strings (major.minor.patch), handle pre-release tags, and "
    "return structured comparison results with brief docstrings."
)


def _format_ctx_label(ctx_tokens: int) -> str:
    if ctx_tokens <= 0:
        return "short"
    if ctx_tokens >= 1048576 and ctx_tokens % 1048576 == 0:
        return f"{ctx_tokens // 1048576}M"
    if ctx_tokens >= 1024 and (ctx_tokens & (ctx_tokens - 1)) == 0:
        return f"{ctx_tokens // 1024}k"
    if ctx_tokens >= 1_000_000:
        return f"{ctx_tokens / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if ctx_tokens >= 1000:
        return f"{ctx_tokens / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(ctx_tokens)


def _parse_context_token_str(raw: str) -> int:
    s = str(raw or "").strip().lower()
    if not s:
        raise ValueError("Empty context size token.")
    mult = 1
    if s.endswith("k"):
        mult = 1024
        s = s[:-1].strip()
    elif s.endswith("m"):
        mult = 1048576
        s = s[:-1].strip()
    val = float(s) if "." in s else int(s)
    if val < 0:
        raise ValueError(f"Negative context size {raw!r}.")
    return int(round(val * mult))


def _normalize_context_sizes(raw: list[int] | None) -> list[int]:
    if not raw:
        return [0]
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        try:
            val = max(0, min(int(item), MAX_BENCHMARK_CONTEXT_TOKENS))
        except (TypeError, ValueError):
            continue
        if val not in out:
            out.append(val)
    return out or [0]


def _build_context_prompt(
    target_tokens: int,
    *,
    nonce: str | None = None,
    cache_bust: bool = True,
) -> str:
    if target_tokens <= 0:
        if cache_bust and nonce:
            return f"# bench-nonce={nonce}\n{_API_BENCH_PROMPT}"
        return _API_BENCH_PROMPT

    target_chars = max(256, int(target_tokens * 3.3))
    header = (
        f"# Synthetic benchmark codebase snapshot "
        f"(nonce={nonce or 'fixed'}, target_tokens={target_tokens})\n"
    )
    footer = f"\n# Task\n{_API_BENCH_PROMPT}"
    budget = max(0, target_chars - len(header) - len(footer))
    if budget <= 0:
        return header + footer

    rng = random.Random(nonce or "local-ai-bench")
    verbs = ("validate", "compute", "normalize", "reconcile", "parse", "format", "resolve", "aggregate")
    nouns = ("record", "payload", "metric", "ledger", "window", "token", "budget", "schedule")
    chunks: list[str] = [header]
    cur_len = 0
    idx = 0
    while cur_len < budget:
        v = verbs[idx % len(verbs)]
        n = nouns[(idx + rng.randint(0, len(nouns) - 1)) % len(nouns)]
        salt = rng.randint(1000, 999999)
        factor = round(rng.uniform(0.15, 3.75), 3)
        block = (
            f"class {n.title()}Handler{idx}_{salt}:\n"
            f"    \"\"\"Handle {v} operations for {n} entries with factor={factor}.\"\"\"\n\n"
            f"    def __init__(self, limit: int = {rng.randint(16, 4096)}, weight: float = {factor}) -> None:\n"
            f"        self.limit = limit\n"
            f"        self.weight = weight\n"
            f"        self.tag = \"{v}_{n}_{salt}\"\n\n"
            f"    def {v}_{n}(self, values: list[int]) -> dict[str, float]:\n"
            f"        total = sum(v for v in values if v >= {rng.randint(0, 10)})\n"
            f"        scaled = round(float(total) * self.weight, 4)\n"
            f"        return {{\"total\": float(total), \"scaled\": scaled, \"cap\": float(self.limit)}}\n\n"
        )
        chunks.append(block)
        cur_len += len(block)
        idx += 1

    body = "".join(chunks)[: len(header) + budget]
    return body + footer


def _mean_opt(values: list[float | None]) -> float | None:
    present = [float(v) for v in values if v is not None]
    if not present:
        return None
    return sum(present) / len(present)


def _extract_completion_usage(resp_payload: Any) -> tuple[int, int]:
    """Return ``(generated_tokens, prompt_tokens)`` from an OpenAI chat completion response."""
    if not isinstance(resp_payload, dict):
        return 0, 0
    usage = resp_payload.get("usage")
    gen_tok = 0
    prompt_tok = 0
    if isinstance(usage, dict):
        comp_tok = usage.get("completion_tokens")
        if isinstance(comp_tok, int) and comp_tok > 0:
            gen_tok += comp_tok
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            rt = details.get("reasoning_tokens")
            if isinstance(rt, int) and rt > 0 and gen_tok == 0:
                gen_tok += rt
        pt = usage.get("prompt_tokens")
        if isinstance(pt, int) and pt >= 0:
            prompt_tok = pt

    if gen_tok <= 0:
        choices = resp_payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message")
            if isinstance(msg, dict):
                content = str(msg.get("content") or "")
                reasoning = str(msg.get("reasoning_content") or "")
                approx = (len(content) + len(reasoning)) // 4
                gen_tok = max(1, approx)
    return gen_tok, prompt_tok


def _http_stream_chat_completion(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "duration_s": 0.0, "error": "Cancelled by user"}

    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port
    path_with_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout)
    elif parsed.scheme == "http":
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    else:
        return {"ok": False, "duration_s": 0.0, "error": f"Unsupported URL scheme: {parsed.scheme!r}"}

    done_ev = threading.Event()

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not done_ev.is_set():
            if cancel_event.wait(timeout=0.05):
                if done_ev.is_set():
                    return
                try:
                    sock = getattr(conn, "sock", None)
                    if sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        try:
                            sock.close()
                        except OSError:
                            pass
                    conn.close()
                except OSError:
                    pass
                done_ev.wait(timeout=0.05)

    watcher: threading.Thread | None = None
    if cancel_event is not None:
        watcher = threading.Thread(target=_watch_cancel, daemon=True)
        watcher.start()

    encoded = json.dumps(body).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    t0 = time.monotonic()
    t_first_token: float | None = None
    t_end: float | None = None
    last_usage: dict[str, Any] | None = None
    last_timings: dict[str, Any] | None = None
    content_chars = 0
    reasoning_chars = 0
    delta_chunks = 0
    saw_choice = False

    try:
        conn.request("POST", path_with_query, body=encoded, headers=req_headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            err_raw = resp.read().decode("utf-8", errors="replace")
            t_end = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "cancelled": True, "duration_s": round(max(0.01, t_end - t0), 3), "error": "Cancelled by user"}
            return {
                "ok": False,
                "status": resp.status,
                "duration_s": round(max(0.01, t_end - t0), 3),
                "error": f"HTTP {resp.status}: {sanitize_output(err_raw, 500)}",
            }

        ctype = (resp.getheader("Content-Type") or "").lower()
        if "text/event-stream" in ctype:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return {"ok": False, "cancelled": True, "duration_s": round(max(0.01, time.monotonic() - t0), 3), "error": "Cancelled by user"}
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("timings"), dict):
                    last_timings = chunk["timings"]
                if isinstance(chunk.get("usage"), dict):
                    last_usage = chunk["usage"]
                choices = chunk.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    saw_choice = True
                    delta = choices[0].get("delta")
                    if not isinstance(delta, dict):
                        delta = choices[0].get("message")
                    if isinstance(delta, dict):
                        c_txt = delta.get("content")
                        r_txt = delta.get("reasoning_content")
                        has_c = isinstance(c_txt, str) and len(c_txt) > 0
                        has_r = isinstance(r_txt, str) and len(r_txt) > 0
                        if has_c or has_r:
                            if t_first_token is None:
                                t_first_token = time.monotonic()
                            if has_c:
                                content_chars += len(c_txt)
                            if has_r:
                                reasoning_chars += len(r_txt)
                            delta_chunks += 1
            t_end = time.monotonic()
            gen_tok = 0
            prompt_tok = 0
            if isinstance(last_usage, dict):
                gen_tok, prompt_tok = _extract_completion_usage({"usage": last_usage})
        else:
            raw = resp.read().decode("utf-8", errors="replace")
            t_end = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "cancelled": True, "duration_s": round(max(0.01, t_end - t0), 3), "error": "Cancelled by user"}
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                return {"ok": False, "duration_s": round(max(0.01, t_end - t0), 3), "error": "Completion endpoint returned non-JSON body."}
            if not isinstance(payload, dict) or not payload.get("choices"):
                return {"ok": False, "duration_s": round(max(0.01, t_end - t0), 3), "error": "Completion endpoint did not return 'choices'."}
            saw_choice = True
            if isinstance(payload.get("timings"), dict):
                last_timings = payload["timings"]
            if isinstance(payload.get("usage"), dict):
                last_usage = payload["usage"]
            gen_tok, prompt_tok = _extract_completion_usage(payload)

        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "cancelled": True, "duration_s": round(max(0.01, time.monotonic() - t0), 3), "error": "Cancelled by user"}

        if isinstance(last_timings, dict):
            if prompt_tok <= 0 and isinstance(last_timings.get("prompt_n"), int) and last_timings["prompt_n"] > 0:
                prompt_tok = last_timings["prompt_n"]
            if gen_tok <= 0 and isinstance(last_timings.get("predicted_n"), int) and last_timings["predicted_n"] > 0:
                gen_tok = last_timings["predicted_n"]
        if gen_tok <= 0 and (content_chars + reasoning_chars) > 0:
            gen_tok = max(1, (content_chars + reasoning_chars) // 4, delta_chunks)
        if not saw_choice and gen_tok <= 0:
            return {"ok": False, "duration_s": round(max(0.01, t_end - t0), 3), "error": "Completion stream yielded no choices."}
        gen_tok = max(1, gen_tok)

        total_s = max(0.01, t_end - t0)
        ttft_s: float | None = None
        prefill_s: float | None = None
        decode_s: float = total_s
        prefill_tok_s: float | None = None
        decode_tok_s: float = float(gen_tok) / total_s

        p_ms = last_timings.get("prompt_ms") if isinstance(last_timings, dict) else None
        g_ms = last_timings.get("predicted_ms") if isinstance(last_timings, dict) else None
        if isinstance(p_ms, (int, float)) and isinstance(g_ms, (int, float)) and p_ms > 0 and g_ms > 0:
            prefill_s = float(p_ms) / 1000.0
            decode_s = float(g_ms) / 1000.0
            ttft_s = max(0.001, t_first_token - t0) if t_first_token is not None else prefill_s
            p_rate = last_timings.get("prompt_per_second") if isinstance(last_timings, dict) else None
            g_rate = last_timings.get("predicted_per_second") if isinstance(last_timings, dict) else None
            prefill_tok_s = float(p_rate) if isinstance(p_rate, (int, float)) and p_rate > 0 else (float(prompt_tok) / prefill_s if prompt_tok > 0 else None)
            decode_tok_s = float(g_rate) if isinstance(g_rate, (int, float)) and g_rate > 0 else (float(gen_tok) / decode_s)
        elif t_first_token is not None:
            ttft_s = max(0.001, t_first_token - t0)
            prefill_s = ttft_s
            decode_s = max(0.001, t_end - t_first_token)
            prefill_tok_s = (float(prompt_tok) / prefill_s) if prompt_tok > 0 else None
            decode_tok_s = float(gen_tok) / decode_s

        return {
            "ok": True,
            "duration_s": total_s,
            "ttft_s": ttft_s,
            "prefill_s": prefill_s,
            "decode_s": decode_s,
            "prompt_tokens": prompt_tok,
            "generated_tokens": gen_tok,
            "prefill_tok_s": prefill_tok_s,
            "decode_tok_s": decode_tok_s,
            "tok_s": decode_tok_s,
        }
    except Exception as exc:  # noqa: BLE001
        dur = round(max(0.01, time.monotonic() - t0), 3)
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "cancelled": True, "duration_s": dur, "error": "Cancelled by user"}
        return {"ok": False, "duration_s": dur, "error": str(exc)}
    finally:
        done_ev.set()
        try:
            conn.close()
        except OSError:
            pass
        if watcher is not None:
            watcher.join(timeout=0.5)


def _run_api_probe(
    endpoint: EndpointConfig,
    role: RoleConfig,
    *,
    max_tokens: int,
    timeout_seconds: int,
    context_tokens: int = 0,
    cache_bust: bool = True,
    nonce: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "duration_s": 0.0, "error": "Cancelled by user"}
    prompt_text = _build_context_prompt(
        context_tokens,
        nonce=nonce or secrets.token_hex(6),
        cache_bust=cache_bust,
    )
    headers = endpoint.auth_headers()
    body = {
        "model": role.model,
        "messages": [{"role": "user", "content": prompt_text}],
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    url = f"{endpoint.openai_base_url}/chat/completions"
    res = _http_stream_chat_completion(
        url,
        headers=headers,
        body=body,
        timeout=float(timeout_seconds),
        cancel_event=cancel_event,
    )
    if not res.get("ok") and not res.get("cancelled") and res.get("status") == 400:
        fallback_body = {
            "model": role.model,
            "messages": [{"role": "user", "content": prompt_text}],
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": False,
        }
        t0 = time.monotonic()
        ok, status, payload, err = http_request_json(
            url,
            timeout=float(timeout_seconds),
            method="POST",
            headers={"Content-Type": "application/json", **headers},
            body=fallback_body,
            cancel_event=cancel_event,
        )
        dur_s = max(0.01, time.monotonic() - t0)
        if not ok:
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "cancelled": True, "duration_s": round(dur_s, 3), "error": "Cancelled by user"}
            return {"ok": False, "duration_s": round(dur_s, 3), "error": err or f"HTTP {status}"}
        if not isinstance(payload, dict) or not payload.get("choices"):
            return {"ok": False, "duration_s": round(dur_s, 3), "error": "Completion endpoint did not return 'choices'."}
        gen_tok, prompt_tok = _extract_completion_usage(payload)
        dec_rate = float(max(1, gen_tok)) / dur_s
        res = {
            "ok": True,
            "duration_s": dur_s,
            "ttft_s": None,
            "prefill_s": None,
            "decode_s": dur_s,
            "generated_tokens": max(1, gen_tok),
            "prompt_tokens": prompt_tok,
            "prefill_tok_s": None,
            "decode_tok_s": dec_rate,
            "tok_s": dec_rate,
        }
    if res.get("ok") and (not res.get("prompt_tokens")) and context_tokens > 0:
        res["prompt_tokens"] = max(1, len(prompt_text) // 4)
        if res.get("prefill_s"):
            res["prefill_tok_s"] = float(res["prompt_tokens"]) / float(res["prefill_s"])
    if res.get("ok"):
        res["target_context_tokens"] = context_tokens
    return res


def _seed_api_benchmark_row(
    store: SessionStore,
    role: RoleConfig,
    endpoint: EndpointConfig,
    *,
    slots_k: int,
    sample_count: int,
    max_tokens: int,
    baseline_task_tokens: int,
    prompt_tok_avg: int,
    mean_raw_dur_s: float,
    mean_raw_out_tok: int,
    per_slot_tok_s: float,
    seeded_duration_s: float,
    project: str,
    parent_session_id: str | None,
    context_tokens: int = 0,
    prefill_tok_s: float | None = None,
    prefill_s: float | None = None,
    decode_s: float | None = None,
    ttft_s: float | None = None,
) -> str:
    ctx_tag = f" ctx={_format_ctx_label(context_tokens)}" if context_tokens > 0 else ""
    sid, _ = store.register(
        tool="benchmark_roles",
        role=role,
        endpoint=endpoint,
        backend="api",
        cwd=Path.cwd(),
        prompt=f"[benchmark_roles:api] {role.name} k={slots_k}{ctx_tag} ({sample_count} sample(s), max_tokens={max_tokens})",
        effort=role.default_effort,
        phase="running",
        parent_session_id=parent_session_id,
        project=project,
        active_slots=slots_k,
    )
    agg_tok_s = round(per_slot_tok_s * slots_k, 1)
    pref_str = f", prefill={prefill_tok_s:.1f} tok/s" if prefill_tok_s is not None else ""
    ttft_str = f", ttft={ttft_s:.2f}s" if ttft_s is not None else ""
    metrics_payload: dict[str, Any] = {
        "turns": sample_count,
        "tool_calls": 0,
        "input_tokens": prompt_tok_avg,
        "output_tokens": baseline_task_tokens,
        "total_tokens": prompt_tok_avg + baseline_task_tokens,
        "context_tokens": prompt_tok_avg,
        "peak_context_tokens": prompt_tok_avg,
        "benchmark_mode": "api",
        "benchmark_slots": slots_k,
        "benchmark_context_tokens": context_tokens,
        "benchmark_raw_duration_s": round(mean_raw_dur_s, 3),
        "benchmark_raw_output_tokens": mean_raw_out_tok,
        "benchmark_tok_s": round(per_slot_tok_s, 1),
        "benchmark_per_slot_tok_s": round(per_slot_tok_s, 1),
        "benchmark_aggregate_tok_s": agg_tok_s,
        "decode_tok_s": round(per_slot_tok_s, 1),
        "decode_tokens": mean_raw_out_tok,
        "prefill_tokens": prompt_tok_avg,
    }
    if decode_s is not None:
        metrics_payload["decode_s"] = round(decode_s, 3)
    if prefill_tok_s is not None:
        metrics_payload["prefill_tok_s"] = round(prefill_tok_s, 1)
    if prefill_s is not None:
        metrics_payload["prefill_s"] = round(prefill_s, 3)
    if ttft_s is not None:
        metrics_payload["benchmark_ttft_s"] = round(ttft_s, 3)

    store.finish(
        sid,
        ok=True,
        exit_code=0,
        duration_s=seeded_duration_s,
        output=(
            f"API benchmark for role '{role.name}' (k={slots_k}{ctx_tag}): decode={per_slot_tok_s:.1f} tok/s per slot "
            f"({agg_tok_s} tok/s agg{pref_str}{ttft_str}; prompt_tokens={prompt_tok_avg}, "
            f"seeded baseline_task_tokens={baseline_task_tokens}, D({slots_k})={seeded_duration_s}s)."
        ),
        metrics=metrics_payload,
        active_slots=slots_k,
    )
    store.record_role_benchmark(
        role=role.name,
        endpoint=endpoint.name,
        model=role.model,
        active_slots=slots_k,
        context_tokens=context_tokens,
        prompt_tokens=prompt_tok_avg,
        duration_s=seeded_duration_s,
        decode_tok_s=per_slot_tok_s,
        aggregate_tok_s=per_slot_tok_s * slots_k,
        prefill_tok_s=prefill_tok_s,
        ttft_s=ttft_s,
        raw_duration_s=mean_raw_dur_s,
        raw_output_tokens=mean_raw_out_tok,
        baseline_task_tokens=baseline_task_tokens,
    )
    return sid


def _benchmark_single_role(
    cfg: OrchestratorConfig,
    store: SessionStore,
    role: RoleConfig,
    endpoint: EndpointConfig,
    *,
    mode: str,
    samples: int,
    max_tokens: int,
    baseline_task_tokens: int,
    test_concurrency: bool,
    worker_backend: str,
    wake: bool,
    seed_store: bool,
    timeout_seconds: int,
    project: str,
    parent_session_id: str | None,
    already_woken: bool,
    cancel_event: threading.Event | None = None,
    context_sizes: list[int] | None = None,
    cache_bust: bool = True,
    on_step_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    started_mono = time.monotonic()
    base_res: dict[str, Any] = {
        "role": role.name,
        "endpoint": endpoint.name,
        "model": role.model,
        "mode": mode,
        "max_concurrency": effective_role_concurrency(role),
        "configured_contention_factor": float(endpoint.contention_factor),
        "observed_contention_factor": None,
        "seeded": False,
    }

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _cancelled_result() -> dict[str, Any]:
        return {
            **base_res,
            "ok": False,
            "cancelled": True,
            "error": "Cancelled by user",
            "elapsed_s": round(time.monotonic() - started_mono, 2),
        }

    if _is_cancelled():
        return _cancelled_result()

    if wake and not already_woken and endpoint.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
        if _is_cancelled():
            return _cancelled_result()
        if not wake_ok:
            return {**base_res, "ok": False, "error": f"Wake failed: {wake_msg}"}

    if _is_cancelled():
        return _cancelled_result()

    warm_ok, warm_msg = prewarm_model(
        endpoint,
        role.model,
        min(cfg.prewarm_timeout_seconds, timeout_seconds),
        cancel_event=cancel_event,
    )
    if _is_cancelled():
        return _cancelled_result()
    if not warm_ok:
        return {**base_res, "ok": False, "error": warm_msg}

    if mode == "api":
        ctx_list = _normalize_context_sizes(context_sizes)
        role_conc = effective_role_concurrency(role)
        max_k = min(role_conc, 4) if (test_concurrency and role_conc > 1) else 1
        context_curve: list[dict[str, Any]] = []
        primary_summary: dict[str, Any] | None = None
        cancelled_mid_sweep = False
        last_error: str | None = None

        for ctx_tok in ctx_list:
            if _is_cancelled():
                cancelled_mid_sweep = True
                break
            ctx_label = _format_ctx_label(ctx_tok)
            if (
                role.context_window is not None
                and ctx_tok > 0
                and ctx_tok > role.context_window
            ):
                skipped_pt = {
                    "role": role.name,
                    "endpoint": endpoint.name,
                    "model": role.model,
                    "target_context_tokens": ctx_tok,
                    "context_label": ctx_label,
                    "slots": 1,
                    "skipped": True,
                    "skip_reason": f"Exceeds role context_window ({role.context_window})",
                }
                context_curve.append(skipped_pt)
                if on_step_progress is not None:
                    on_step_progress({"event": "point", "point": skipped_pt, "steps_done": max_k})
                continue

            effective_ctx_tok = ctx_tok
            if ctx_tok > 0 and role.context_window is not None:
                safe_cap = max(512, role.context_window - max_tokens - max(1024, int(role.context_window * 0.05)))
                effective_ctx_tok = min(ctx_tok, safe_cap)

            if on_step_progress is not None:
                on_step_progress({"event": "start", "role": role.name, "context_tokens": ctx_tok, "slots": 1})

            probe_runs: list[dict[str, Any]] = []
            for s_idx in range(samples):
                if _is_cancelled():
                    cancelled_mid_sweep = True
                    break
                probe = _run_api_probe(
                    endpoint,
                    role,
                    max_tokens=max_tokens,
                    timeout_seconds=timeout_seconds,
                    context_tokens=effective_ctx_tok,
                    cache_bust=cache_bust,
                    nonce=f"{role.name}-{ctx_tok}-k1-s{s_idx}-{secrets.token_hex(4)}",
                    cancel_event=cancel_event,
                )
                if probe.get("cancelled") or _is_cancelled():
                    cancelled_mid_sweep = True
                    break
                if not probe["ok"]:
                    last_error = probe.get("error") or "API probe failed"
                    probe_runs = []
                    break
                probe_runs.append(probe)

            if cancelled_mid_sweep:
                break
            if not probe_runs:
                err_pt = {
                    "role": role.name,
                    "endpoint": endpoint.name,
                    "model": role.model,
                    "target_context_tokens": ctx_tok,
                    "context_label": ctx_label,
                    "slots": 1,
                    "skipped": False,
                    "ok": False,
                    "error": last_error or "API probe failed",
                }
                context_curve.append(err_pt)
                if on_step_progress is not None:
                    on_step_progress({"event": "point", "point": err_pt, "steps_done": max_k})
                continue

            raw_dur_sum = sum(float(p["duration_s"]) for p in probe_runs)
            raw_tok_sum = sum(int(p["generated_tokens"]) for p in probe_runs)
            prompt_tok_avg = int(round(sum(int(p["prompt_tokens"]) for p in probe_runs) / len(probe_runs)))
            mean_raw_dur_s = raw_dur_sum / len(probe_runs)
            mean_raw_out_tok = int(round(raw_tok_sum / len(probe_runs)))
            mean_decode_s = _mean_opt([p.get("decode_s") for p in probe_runs]) or mean_raw_dur_s
            mean_prefill_s = _mean_opt([p.get("prefill_s") for p in probe_runs])
            mean_ttft_s = _mean_opt([p.get("ttft_s") for p in probe_runs])
            mean_prefill_tok_s = _mean_opt([p.get("prefill_tok_s") for p in probe_runs])
            dec_dur_sum = sum(float(p.get("decode_s") or p["duration_s"]) for p in probe_runs)
            measured_tok_s = float(raw_tok_sum) / max(0.01, dec_dur_sum)
            seeded_duration_s = max(0.6, round(float(baseline_task_tokens) / max(0.1, measured_tok_s), 2))

            session_id: str | None = None
            if seed_store:
                session_id = _seed_api_benchmark_row(
                    store,
                    role,
                    endpoint,
                    slots_k=1,
                    sample_count=samples,
                    max_tokens=max_tokens,
                    baseline_task_tokens=baseline_task_tokens,
                    prompt_tok_avg=prompt_tok_avg,
                    mean_raw_dur_s=mean_raw_dur_s,
                    mean_raw_out_tok=mean_raw_out_tok,
                    per_slot_tok_s=measured_tok_s,
                    seeded_duration_s=seeded_duration_s,
                    project=project,
                    parent_session_id=parent_session_id,
                    context_tokens=ctx_tok,
                    prefill_tok_s=mean_prefill_tok_s,
                    prefill_s=mean_prefill_s,
                    decode_s=mean_decode_s,
                    ttft_s=mean_ttft_s,
                )

            ctx_slot_curve: list[dict[str, Any]] = [
                {
                    "role": role.name,
                    "endpoint": endpoint.name,
                    "model": role.model,
                    "ok": True,
                    "skipped": False,
                    "target_context_tokens": ctx_tok,
                    "context_label": ctx_label,
                    "prompt_tokens": prompt_tok_avg,
                    "slots": 1,
                    "mean_raw_duration_s": round(mean_raw_dur_s, 3),
                    "decode_s": round(mean_decode_s, 3),
                    "prefill_s": round(mean_prefill_s, 3) if mean_prefill_s is not None else None,
                    "ttft_s": round(mean_ttft_s, 3) if mean_ttft_s is not None else None,
                    "prefill_tok_s": round(mean_prefill_tok_s, 1) if mean_prefill_tok_s is not None else None,
                    "per_slot_tok_s": round(measured_tok_s, 1),
                    "aggregate_tok_s": round(measured_tok_s, 1),
                    "seeded_duration_s": seeded_duration_s,
                    "observed_contention_factor": 0.0,
                    "session_id": session_id,
                }
            ]
            context_curve.append(ctx_slot_curve[0])
            if on_step_progress is not None:
                on_step_progress({"event": "point", "point": ctx_slot_curve[0], "steps_done": 1})

            ctx_conc_info: dict[str, Any] | None = None
            ctx_obs_contention: float | None = None
            if test_concurrency and max_k > 1:
                for k in range(2, max_k + 1):
                    if _is_cancelled():
                        cancelled_mid_sweep = True
                        break
                    if on_step_progress is not None:
                        on_step_progress({"event": "start", "role": role.name, "context_tokens": ctx_tok, "slots": k})
                    conc_runs: list[dict[str, Any]] = []
                    with concurrent.futures.ThreadPoolExecutor(max_workers=k) as cpool:
                        futs = [
                            cpool.submit(
                                _run_api_probe,
                                endpoint,
                                role,
                                max_tokens=max_tokens,
                                timeout_seconds=timeout_seconds,
                                context_tokens=effective_ctx_tok,
                                cache_bust=cache_bust,
                                nonce=f"{role.name}-{ctx_tok}-k{k}-s{slot_idx}-{secrets.token_hex(4)}",
                                cancel_event=cancel_event,
                            )
                            for slot_idx in range(k)
                        ]
                        for fut in concurrent.futures.as_completed(futs):
                            conc_runs.append(fut.result())
                    if _is_cancelled() or any(c.get("cancelled") for c in conc_runs):
                        cancelled_mid_sweep = True
                        break
                    if not (all(c["ok"] for c in conc_runs) and len(conc_runs) == k):
                        break
                    mean_dur_k = sum(float(c["duration_s"]) for c in conc_runs) / k
                    mean_dec_s_k = sum(float(c.get("decode_s") or c["duration_s"]) for c in conc_runs) / k
                    mean_pref_s_k = _mean_opt([c.get("prefill_s") for c in conc_runs])
                    mean_ttft_k = _mean_opt([c.get("ttft_s") for c in conc_runs])
                    mean_pref_rate_k = _mean_opt([c.get("prefill_tok_s") for c in conc_runs])
                    mean_out_k = int(round(sum(int(c["generated_tokens"]) for c in conc_runs) / k))
                    prompt_k = int(round(sum(int(c["prompt_tokens"]) for c in conc_runs) / k))
                    per_slot_tok_s_k = sum(float(c["tok_s"]) for c in conc_runs) / k
                    agg_tok_s_k = per_slot_tok_s_k * k
                    seeded_k_s = max(0.6, round(float(baseline_task_tokens) / max(0.1, per_slot_tok_s_k), 2))
                    ctx_obs_contention = max(
                        0.0,
                        round(((mean_dec_s_k / max(0.01, mean_decode_s)) - 1.0) / (k - 1), 3),
                    )
                    conc_sid: str | None = None
                    if seed_store:
                        conc_sid = _seed_api_benchmark_row(
                            store,
                            role,
                            endpoint,
                            slots_k=k,
                            sample_count=k,
                            max_tokens=max_tokens,
                            baseline_task_tokens=baseline_task_tokens,
                            prompt_tok_avg=prompt_k,
                            mean_raw_dur_s=mean_dur_k,
                            mean_raw_out_tok=mean_out_k,
                            per_slot_tok_s=per_slot_tok_s_k,
                            seeded_duration_s=seeded_k_s,
                            project=project,
                            parent_session_id=parent_session_id,
                            context_tokens=ctx_tok,
                            prefill_tok_s=mean_pref_rate_k,
                            prefill_s=mean_pref_s_k,
                            decode_s=mean_dec_s_k,
                            ttft_s=mean_ttft_k,
                        )
                    ctx_conc_info = {
                        "slots": k,
                        "mean_duration_s": round(mean_dur_k, 3),
                        "per_slot_tok_s": round(per_slot_tok_s_k, 1),
                        "aggregate_tok_s": round(agg_tok_s_k, 1),
                        "prefill_tok_s": round(mean_pref_rate_k, 1) if mean_pref_rate_k is not None else None,
                        "ttft_s": round(mean_ttft_k, 3) if mean_ttft_k is not None else None,
                        "seeded_duration_s": seeded_k_s,
                    }
                    k_pt = {
                        "role": role.name,
                        "endpoint": endpoint.name,
                        "model": role.model,
                        "ok": True,
                        "skipped": False,
                        "target_context_tokens": ctx_tok,
                        "context_label": ctx_label,
                        "prompt_tokens": prompt_k,
                        "slots": k,
                        "mean_raw_duration_s": round(mean_dur_k, 3),
                        "decode_s": round(mean_dec_s_k, 3),
                        "prefill_s": round(mean_pref_s_k, 3) if mean_pref_s_k is not None else None,
                        "ttft_s": round(mean_ttft_k, 3) if mean_ttft_k is not None else None,
                        "prefill_tok_s": round(mean_pref_rate_k, 1) if mean_pref_rate_k is not None else None,
                        "per_slot_tok_s": round(per_slot_tok_s_k, 1),
                        "aggregate_tok_s": round(agg_tok_s_k, 1),
                        "seeded_duration_s": seeded_k_s,
                        "observed_contention_factor": ctx_obs_contention,
                        "session_id": conc_sid,
                    }
                    ctx_slot_curve.append(k_pt)
                    context_curve.append(k_pt)
                    if on_step_progress is not None:
                        on_step_progress({"event": "point", "point": k_pt, "steps_done": 1})

            if primary_summary is None:
                primary_summary = {
                    "raw_mean_duration_s": round(mean_raw_dur_s, 3),
                    "raw_mean_output_tokens": mean_raw_out_tok,
                    "measured_tok_s": round(measured_tok_s, 1),
                    "measured_prefill_tok_s": round(mean_prefill_tok_s, 1) if mean_prefill_tok_s is not None else None,
                    "measured_ttft_s": round(mean_ttft_s, 3) if mean_ttft_s is not None else None,
                    "seeded_duration_s": seeded_duration_s,
                    "observed_contention_factor": ctx_obs_contention,
                    "concurrency_probe": ctx_conc_info,
                    "slot_curve": ctx_slot_curve,
                    "session_id": session_id,
                }

        if cancelled_mid_sweep and primary_summary is None:
            return _cancelled_result()

        if primary_summary is None:
            all_skipped = bool(context_curve) and all(pt.get("skipped") for pt in context_curve)
            err_msg = (
                "All requested context sizes exceed role context_window."
                if all_skipped
                else (last_error or "API benchmark failed across all context sizes.")
            )
            return {
                **base_res,
                "ok": False,
                "context_sizes": ctx_list,
                "context_curve": context_curve,
                "error": err_msg,
                "elapsed_s": round(time.monotonic() - started_mono, 2),
            }

        res_out: dict[str, Any] = {
            **base_res,
            **primary_summary,
            "ok": True,
            "samples": samples,
            "context_sizes": ctx_list,
            "context_curve": context_curve,
            "seeded": bool(seed_store),
            "elapsed_s": round(time.monotonic() - started_mono, 2),
        }
        if cancelled_mid_sweep:
            res_out["cancelled"] = True
        return res_out

    # mode == "worker"
    if _is_cancelled():
        return _cancelled_result()

    with tempfile.TemporaryDirectory(prefix="local-ai-bench-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        sample_file = tmp_path / "sample.py"
        sample_file.write_text(
            "def add_items(items):\n"
            "    total = 0\n"
            "    for x in items:\n"
            "        total += x\n"
            "    return total\n",
            encoding="utf-8",
        )
        prompt = (
            "Read sample.py in the current directory and respond concisely with what add_items "
            "returns and two brief edge cases to watch for. Do not modify any files."
        )
        sid: str | None = None
        handle = None
        if seed_store:
            sid, handle = store.register(
                tool="benchmark_roles",
                role=role,
                endpoint=endpoint,
                backend=worker_backend,
                cwd=tmp_path,
                prompt=f"[benchmark_roles:{worker_backend}] {role.name}",
                effort=role.default_effort,
                phase="running",
                parent_session_id=parent_session_id,
                project=project,
                active_slots=1,
            )

        done_w = threading.Event()
        fwd_thread: threading.Thread | None = None
        if sid is not None and cancel_event is not None:
            def _forward_cancel(target_sid: str = sid) -> None:
                while not done_w.is_set():
                    if cancel_event.wait(timeout=0.05):
                        if not done_w.is_set():
                            store.cancel(target_sid)
                        return

            fwd_thread = threading.Thread(target=_forward_cancel, daemon=True)
            fwd_thread.start()

        try:
            res = run_worker_backend(
                backend=worker_backend,
                role=role,
                endpoint=endpoint,
                prompt=prompt,
                cwd=tmp_path,
                effort=role.default_effort,
                timeout_seconds=timeout_seconds,
                max_output_chars=cfg.max_output_chars,
                provider_timeout_seconds=cfg.provider_timeout_seconds,
                cancel_event=handle.cancel_event if handle is not None else cancel_event,
                on_process_start=(
                    (lambda pid, cb, s=sid: store.attach_process(s, pid, cb))
                    if sid is not None
                    else None
                ),
            )
        except Exception as exc:  # noqa: BLE001
            res = {
                "ok": False,
                "exit_code": 1,
                "duration_s": round(time.monotonic() - started_mono, 2),
                "metrics": None,
                "output": f"Worker benchmark failed unexpectedly: {exc}",
            }
        finally:
            done_w.set()
            if fwd_thread is not None:
                fwd_thread.join(timeout=0.5)

        raw_dur = float(res.get("duration_s") or 0.0)
        recorded_dur = max(0.6, round(raw_dur, 2))
        metrics = res.get("metrics")
        was_cancelled = bool(res.get("cancelled") or _is_cancelled())
        worker_ok = bool(res["ok"] and not was_cancelled)
        if sid is not None:
            store.finish(
                sid,
                ok=worker_ok,
                exit_code=int(res["exit_code"]),
                duration_s=recorded_dur,
                output=str(res["output"]),
                metrics=metrics if isinstance(metrics, dict) else None,
                cancelled=was_cancelled,
            )

        gen_tok = 0
        prompt_tok_w = 0
        if isinstance(metrics, dict):
            out_t = metrics.get("output_tokens") if isinstance(metrics.get("output_tokens"), int) else 0
            think_t = metrics.get("reasoning_tokens") if isinstance(metrics.get("reasoning_tokens"), int) else 0
            gen_tok = out_t + think_t
            if gen_tok <= 0 and isinstance(metrics.get("total_tokens"), int):
                gen_tok = metrics["total_tokens"]
            if isinstance(metrics.get("input_tokens"), int):
                prompt_tok_w = int(metrics["input_tokens"])
        tok_s = round(float(gen_tok) / raw_dur, 1) if gen_tok > 0 and raw_dur > 0 else None
        if seed_store and worker_ok and tok_s is not None and tok_s > 0:
            store.record_role_benchmark(
                role=role.name,
                endpoint=endpoint.name,
                model=role.model,
                active_slots=1,
                context_tokens=0,
                prompt_tokens=prompt_tok_w,
                duration_s=recorded_dur,
                decode_tok_s=tok_s,
                aggregate_tok_s=tok_s,
                prefill_tok_s=metrics.get("prefill_tok_s") if isinstance(metrics, dict) else None,
                raw_duration_s=raw_dur,
                raw_output_tokens=gen_tok,
            )

        return {
            **base_res,
            "ok": worker_ok,
            "cancelled": was_cancelled,
            "backend": worker_backend,
            "samples": 1,
            "raw_mean_duration_s": round(raw_dur, 3),
            "measured_tok_s": tok_s,
            "seeded_duration_s": recorded_dur if worker_ok else None,
            "seeded": bool(seed_store and worker_ok),
            "session_id": sid,
            "error": (
                "Cancelled by user"
                if was_cancelled
                else (None if worker_ok else str(res.get("output") or "Worker benchmark failed."))
            ),
            "elapsed_s": round(time.monotonic() - started_mono, 2),
        }


def run_role_benchmark(
    cfg: OrchestratorConfig,
    store: SessionStore,
    *,
    role_names: list[str] | None = None,
    mode: str = "api",
    samples: int = 1,
    max_tokens: int = 384,
    baseline_task_tokens: int = 4000,
    test_concurrency: bool = True,
    backend: str | None = None,
    wake: bool = True,
    seed_store: bool = True,
    timeout_seconds: int = 180,
    project: str = "benchmark",
    parent_session_id: str | None = None,
    cancel_event: threading.Event | None = None,
    context_sizes: list[int] | None = None,
    cache_bust: bool = True,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Benchmark configured roles out-of-band and optionally seed SQLite EWMA stats."""
    mode_clean = str(mode or "api").strip().lower()
    if mode_clean not in BENCHMARK_MODES:
        return False, {"ok": False, "error": f"Invalid benchmark mode '{mode_clean}'; expected one of {BENCHMARK_MODES}."}

    sample_count = max(1, min(int(samples), 5))
    tok_cap = max(64, min(int(max_tokens), 2048))
    baseline_toks = max(500, min(int(baseline_task_tokens), 20000))
    req_timeout = max(30, min(int(timeout_seconds), cfg.max_timeout_seconds))

    resolved_backend, backend_err = resolve_backend(backend, default=cfg.default_backend)
    if mode_clean == "worker" and (backend_err or resolved_backend is None):
        return False, {"ok": False, "error": backend_err or "Invalid backend."}

    if role_names:
        candidates: list[str] = []
        for raw_r in role_names:
            if isinstance(raw_r, str) and raw_r.strip() and raw_r.strip() not in candidates:
                candidates.append(raw_r.strip())
    else:
        allowed = allowed_roles_from_env()
        candidates = [r for r in sorted(cfg.roles) if allowed is None or r in allowed]

    if not candidates:
        return False, {"ok": False, "error": "No configured roles available to benchmark."}

    resolved: list[tuple[int, RoleConfig, EndpointConfig]] = []
    for idx, r_name in enumerate(candidates):
        policy_err = check_role_dispatch_policy(r_name)
        if policy_err:
            return False, {"ok": False, "error": policy_err}
        role, endpoint, role_err = cfg.get_role(r_name)
        if role_err or role is None or endpoint is None:
            return False, {"ok": False, "error": role_err or f"Unknown role '{r_name}'."}
        resolved.append((idx, role, endpoint))

    ctx_list = _normalize_context_sizes(context_sizes) if mode_clean == "api" else [0]
    total_steps = 0
    for _, role_obj, _ in resolved:
        if mode_clean == "api":
            r_conc = effective_role_concurrency(role_obj)
            k_steps = min(r_conc, 4) if (test_concurrency and r_conc > 1) else 1
            total_steps += len(ctx_list) * k_steps
        else:
            total_steps += 1

    prog_lock = threading.Lock()
    prog_state: dict[str, Any] = {
        "completed_steps": 0,
        "total_steps": total_steps,
        "current_role": None,
        "current_context_tokens": None,
        "current_slots": None,
        "points": [],
    }

    def _emit_progress(update: dict[str, Any] | None = None) -> None:
        if on_progress is None:
            return
        with prog_lock:
            if update:
                ev = update.get("event")
                if ev == "start":
                    prog_state["current_role"] = update.get("role")
                    prog_state["current_context_tokens"] = update.get("context_tokens")
                    prog_state["current_slots"] = update.get("slots")
                elif ev == "point":
                    prog_state["completed_steps"] = min(
                        total_steps,
                        int(prog_state["completed_steps"]) + int(update.get("steps_done") or 1),
                    )
                    pt = update.get("point")
                    if isinstance(pt, dict):
                        prog_state["points"].append(pt)
            snap = {
                "completed_steps": prog_state["completed_steps"],
                "total_steps": prog_state["total_steps"],
                "current_role": prog_state["current_role"],
                "current_context_tokens": prog_state["current_context_tokens"],
                "current_slots": prog_state["current_slots"],
                "points": list(prog_state["points"]),
            }
        on_progress(snap)

    _emit_progress()

    # Group by endpoint so distinct endpoints run concurrently while same-endpoint roles stay sequential.
    by_endpoint: dict[str, list[tuple[int, RoleConfig, EndpointConfig]]] = {}
    for item in resolved:
        by_endpoint.setdefault(item[2].name, []).append(item)

    bench_started = time.monotonic()

    def _run_endpoint_group(group: list[tuple[int, RoleConfig, EndpointConfig]]) -> list[tuple[int, dict[str, Any]]]:
        ordered = sorted(group, key=lambda x: (x[1].model, x[0]))
        out: list[tuple[int, dict[str, Any]]] = []
        woke = False
        for idx, role_obj, ep_obj in ordered:
            if cancel_event is not None and cancel_event.is_set():
                out.append(
                    (
                        idx,
                        {
                            "role": role_obj.name,
                            "endpoint": ep_obj.name,
                            "model": role_obj.model,
                            "mode": mode_clean,
                            "ok": False,
                            "cancelled": True,
                            "seeded": False,
                            "error": "Cancelled by user",
                        },
                    )
                )
                continue
            res = _benchmark_single_role(
                cfg,
                store,
                role_obj,
                ep_obj,
                mode=mode_clean,
                samples=sample_count,
                max_tokens=tok_cap,
                baseline_task_tokens=baseline_toks,
                test_concurrency=bool(test_concurrency),
                worker_backend=resolved_backend or cfg.default_backend,
                wake=wake,
                seed_store=seed_store,
                timeout_seconds=req_timeout,
                project=project,
                parent_session_id=parent_session_id,
                already_woken=woke,
                cancel_event=cancel_event,
                context_sizes=ctx_list,
                cache_bust=bool(cache_bust),
                on_step_progress=_emit_progress if on_progress is not None else None,
            )
            woke = True
            out.append((idx, res))
        return out

    indexed_results: dict[int, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(by_endpoint))) as pool:
        futs = [pool.submit(_run_endpoint_group, grp) for grp in by_endpoint.values()]
        for fut in concurrent.futures.as_completed(futs):
            for idx, item_res in fut.result():
                indexed_results[idx] = item_res

    results = [indexed_results[i] for i in range(len(resolved))]
    contention_by_role = {role.name: ep.contention_factor for _, role, ep in resolved}
    updated_perf = store.get_role_perf_stats(
        [role.name for _, role, _ in resolved],
        contention_by_role=contention_by_role,
    )

    succeeded = sum(1 for r in results if r.get("ok"))
    was_cancelled = bool(
        (cancel_event is not None and cancel_event.is_set())
        or any(r.get("cancelled") for r in results)
    )
    overall_ok = bool(succeeded > 0 and not was_cancelled)
    report: dict[str, Any] = {
        "ok": overall_ok,
        "cancelled": was_cancelled,
        "mode": mode_clean,
        "context_sizes": ctx_list,
        "seeded": bool(seed_store),
        "baseline_task_tokens": baseline_toks if mode_clean == "api" else None,
        "duration_s": round(time.monotonic() - bench_started, 2),
        "succeeded": succeeded,
        "total": len(results),
        "results": results,
        "updated_role_perf": updated_perf,
    }
    return overall_ok, report


def format_benchmark_summary(report: dict[str, Any]) -> str:
    if not isinstance(report, dict) or not report.get("results"):
        return json.dumps(report, indent=2)
    state_word = "cancelled" if report.get("cancelled") else "finished"
    lines = [
        f"Benchmark ({report.get('mode')}) {state_word}: {report.get('succeeded')}/{report.get('total')} "
        f"role(s) ok in {report.get('duration_s')}s (seeded={report.get('seeded')})."
    ]
    for r in report.get("results", []):
        if r.get("ok"):
            tok_part = f"{r['measured_tok_s']} tok/s" if r.get("measured_tok_s") is not None else "n/a tok/s"
            pref_part = (
                f", prefill={r['measured_prefill_tok_s']} tok/s"
                if r.get("measured_prefill_tok_s") is not None
                else ""
            )
            dur_part = f"seeded D(1)={r['seeded_duration_s']}s" if r.get("seeded_duration_s") is not None else ""
            ctx_curve = r.get("context_curve") or []
            curve = r.get("slot_curve") or []
            curve_part = ""
            if len(ctx_curve) > 1 or any(pt.get("target_context_tokens", 0) > 0 for pt in ctx_curve):
                pts = []
                for pt in ctx_curve:
                    if pt.get("skipped"):
                        pts.append(f"{pt.get('context_label')}: skipped")
                    elif not pt.get("ok", True):
                        pts.append(f"{pt.get('context_label')}: failed")
                    else:
                        pf = f" pf={pt['prefill_tok_s']}t/s" if pt.get("prefill_tok_s") is not None else ""
                        tt = f" ttft={pt['ttft_s']}s" if pt.get("ttft_s") is not None else ""
                        pts.append(
                            f"{pt.get('context_label')} {pt['slots']}x: dec={pt['per_slot_tok_s']}t/s{pf}{tt}"
                        )
                curve_part = " | matrix=[" + ", ".join(pts) + "]"
            elif len(curve) > 1:
                pts = [
                    f"{pt['slots']}x: {pt['per_slot_tok_s']}t/s ({pt['aggregate_tok_s']} agg, D={pt['seeded_duration_s']}s)"
                    for pt in curve
                ]
                curve_part = " | curve=[" + ", ".join(pts) + "]"
            conc_part = ""
            if r.get("observed_contention_factor") is not None:
                conc_part = (
                    f" | contention obs={r['observed_contention_factor']} "
                    f"(cfg={r['configured_contention_factor']})"
                )
            lines.append(
                f"  - {r['role']} [{r['endpoint']}/{r['model']}]: {tok_part}{pref_part} | {dur_part}{curve_part}{conc_part}"
            )
        elif r.get("cancelled"):
            lines.append(
                f"  - {r['role']} [{r['endpoint']}/{r['model']}]: CANCELLED ({r.get('error') or 'Cancelled by user'})"
            )
        else:
            lines.append(f"  - {r['role']} [{r['endpoint']}/{r['model']}]: FAILED ({r.get('error')})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-ai-benchmark",
        description="Benchmark configured local AI roles and seed SQLite EWMA baselines for EFT scheduling.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument(
        "--roles",
        action="append",
        default=[],
        help="Comma-separated or repeated role name(s) to benchmark (defaults to all configured roles).",
    )
    parser.add_argument(
        "--mode",
        choices=BENCHMARK_MODES,
        default="api",
        help="Benchmark mode: 'api' (fast /v1/chat/completions tok/s probe) or 'worker' (real agent harness run).",
    )
    parser.add_argument("--samples", type=int, default=1, help="Number of sequential samples per role (api mode, 1..5).")
    parser.add_argument("--max-tokens", type=int, default=384, help="Max completion tokens per API probe (64..2048).")
    parser.add_argument(
        "--baseline-task-tokens",
        type=int,
        default=4000,
        help="Representative task token size used to scale measured tok/s into D(1) (default: 4000).",
    )
    parser.add_argument(
        "--test-concurrency",
        dest="test_concurrency",
        action="store_true",
        default=True,
        help="Sweep k=1..max_concurrency concurrent probes on multi-slot roles (default: enabled).",
    )
    parser.add_argument(
        "--no-concurrency",
        dest="test_concurrency",
        action="store_false",
        help="Skip multi-slot concurrency sweep and benchmark k=1 only.",
    )
    parser.add_argument("--backend", choices=BACKENDS, default=None, help="Backend for --mode worker.")
    parser.add_argument("--no-wake", action="store_true", help="Do not run endpoint wake hooks.")
    parser.add_argument("--no-seed", action="store_true", help="Measure without seeding SQLite sessions/EWMA stats.")
    parser.add_argument("--timeout", type=int, default=180, help="Per-probe timeout in seconds.")
    parser.add_argument(
        "--context-sizes",
        action="append",
        default=[],
        help="Comma-separated or repeated target prompt token sizes to sweep (e.g. --context-sizes 0,8192,32768).",
    )
    parser.add_argument(
        "--no-cache-bust",
        action="store_true",
        help="Disable per-probe nonce prefixing (allows KV prefix cache reuse across probes).",
    )
    parser.add_argument("--json", action="store_true", help="Emit full JSON output.")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if cfg.load_error:
        print(cfg.load_error, file=sys.stderr)
        return 2

    role_list: list[str] = []
    for raw in args.roles:
        for part in str(raw).split(","):
            tok = part.strip()
            if tok and tok not in role_list:
                role_list.append(tok)

    ctx_list: list[int] = []
    for raw in args.context_sizes:
        for part in str(raw).split(","):
            tok = part.strip()
            if not tok:
                continue
            try:
                ctx_list.append(_parse_context_token_str(tok))
            except ValueError:
                print(
                    f"Invalid --context-sizes value {tok!r}; expected integers or values with k/M suffix.",
                    file=sys.stderr,
                )
                return 2

    store = SessionStore(
        cfg.state_db,
        max_finished_rows=cfg.dashboard.max_finished_rows,
        host_id=cfg.dashboard.host_id,
        max_event_bytes=cfg.dashboard.max_session_event_bytes,
        dashboard=cfg.dashboard,
    )
    try:
        ok, report = run_role_benchmark(
            cfg,
            store,
            role_names=role_list or None,
            mode=args.mode,
            samples=args.samples,
            max_tokens=args.max_tokens,
            baseline_task_tokens=args.baseline_task_tokens,
            test_concurrency=bool(args.test_concurrency),
            backend=args.backend,
            wake=not args.no_wake,
            seed_store=not args.no_seed,
            timeout_seconds=args.timeout,
            context_sizes=ctx_list or None,
            cache_bust=not args.no_cache_bust,
        )
    finally:
        store.close()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_benchmark_summary(report))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
