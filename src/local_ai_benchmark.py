#!/usr/bin/env python3
"""Out-of-band role benchmarking to measure tok/s and seed scheduler EWMA baselines."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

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
)
from local_ai_runner import prewarm_model, resolve_backend, run_worker_backend
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake

BENCHMARK_MODES = ("api", "worker")

_API_BENCH_PROMPT = (
    "Write a concise Python 3.10+ helper module (no external imports) with functions to parse "
    "and compare semantic version strings (major.minor.patch), handle pre-release tags, and "
    "return structured comparison results with brief docstrings."
)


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


def _run_api_probe(
    endpoint: EndpointConfig,
    role: RoleConfig,
    *,
    max_tokens: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", **endpoint.auth_headers()}
    body = {
        "model": role.model,
        "messages": [{"role": "user", "content": _API_BENCH_PROMPT}],
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    t0 = time.monotonic()
    ok, status, payload, err = http_request_json(
        f"{endpoint.openai_base_url}/chat/completions",
        timeout=float(timeout_seconds),
        method="POST",
        headers=headers,
        body=body,
    )
    dur_s = max(0.01, time.monotonic() - t0)
    if not ok:
        return {"ok": False, "duration_s": round(dur_s, 3), "error": err or f"HTTP {status}"}
    if not isinstance(payload, dict) or not payload.get("choices"):
        return {
            "ok": False,
            "duration_s": round(dur_s, 3),
            "error": "Completion endpoint did not return 'choices'.",
        }
    gen_tok, prompt_tok = _extract_completion_usage(payload)
    return {
        "ok": True,
        "duration_s": dur_s,
        "generated_tokens": max(1, gen_tok),
        "prompt_tokens": prompt_tok,
        "tok_s": float(max(1, gen_tok)) / dur_s,
    }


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
) -> str:
    sid, _ = store.register(
        tool="benchmark_roles",
        role=role,
        endpoint=endpoint,
        backend="api",
        cwd=Path.cwd(),
        prompt=f"[benchmark_roles:api] {role.name} k={slots_k} ({sample_count} sample(s), max_tokens={max_tokens})",
        effort=role.default_effort,
        phase="running",
        parent_session_id=parent_session_id,
        project=project,
        active_slots=slots_k,
    )
    agg_tok_s = round(per_slot_tok_s * slots_k, 1)
    store.finish(
        sid,
        ok=True,
        exit_code=0,
        duration_s=seeded_duration_s,
        output=(
            f"API benchmark for role '{role.name}' (k={slots_k}): {per_slot_tok_s:.1f} tok/s per slot "
            f"({agg_tok_s} tok/s agg; seeded baseline_task_tokens={baseline_task_tokens}, D({slots_k})={seeded_duration_s}s)."
        ),
        metrics={
            "turns": sample_count,
            "tool_calls": 0,
            "input_tokens": prompt_tok_avg,
            "output_tokens": baseline_task_tokens,
            "total_tokens": prompt_tok_avg + baseline_task_tokens,
            "benchmark_mode": "api",
            "benchmark_slots": slots_k,
            "benchmark_raw_duration_s": round(mean_raw_dur_s, 3),
            "benchmark_raw_output_tokens": mean_raw_out_tok,
            "benchmark_tok_s": round(per_slot_tok_s, 1),
            "benchmark_per_slot_tok_s": round(per_slot_tok_s, 1),
            "benchmark_aggregate_tok_s": agg_tok_s,
        },
        active_slots=slots_k,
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

    if wake and not already_woken and endpoint.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(endpoint)
        if not wake_ok:
            return {**base_res, "ok": False, "error": f"Wake failed: {wake_msg}"}

    warm_ok, warm_msg = prewarm_model(
        endpoint,
        role.model,
        min(cfg.prewarm_timeout_seconds, timeout_seconds),
    )
    if not warm_ok:
        return {**base_res, "ok": False, "error": warm_msg}

    if mode == "api":
        probe_runs: list[dict[str, Any]] = []
        for _ in range(samples):
            probe = _run_api_probe(
                endpoint,
                role,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            )
            if not probe["ok"]:
                return {**base_res, "ok": False, "error": probe.get("error") or "API probe failed"}
            probe_runs.append(probe)

        raw_dur_sum = sum(float(p["duration_s"]) for p in probe_runs)
        raw_tok_sum = sum(int(p["generated_tokens"]) for p in probe_runs)
        prompt_tok_avg = int(round(sum(int(p["prompt_tokens"]) for p in probe_runs) / len(probe_runs)))
        mean_raw_dur_s = raw_dur_sum / len(probe_runs)
        mean_raw_out_tok = int(round(raw_tok_sum / len(probe_runs)))
        measured_tok_s = float(raw_tok_sum) / max(0.05, raw_dur_sum)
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
            )

        slot_curve: list[dict[str, Any]] = [
            {
                "slots": 1,
                "mean_raw_duration_s": round(mean_raw_dur_s, 3),
                "per_slot_tok_s": round(measured_tok_s, 1),
                "aggregate_tok_s": round(measured_tok_s, 1),
                "seeded_duration_s": seeded_duration_s,
                "observed_contention_factor": 0.0,
                "session_id": session_id,
            }
        ]

        conc_info: dict[str, Any] | None = None
        obs_contention: float | None = None
        role_conc = effective_role_concurrency(role)
        if test_concurrency and role_conc > 1:
            max_k = min(role_conc, 4)
            for k in range(2, max_k + 1):
                conc_runs: list[dict[str, Any]] = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=k) as cpool:
                    futs = [
                        cpool.submit(
                            _run_api_probe,
                            endpoint,
                            role,
                            max_tokens=max_tokens,
                            timeout_seconds=timeout_seconds,
                        )
                        for _ in range(k)
                    ]
                    for fut in concurrent.futures.as_completed(futs):
                        conc_runs.append(fut.result())
                if not (all(c["ok"] for c in conc_runs) and len(conc_runs) == k):
                    break
                mean_dur_k = sum(float(c["duration_s"]) for c in conc_runs) / k
                mean_out_k = int(round(sum(int(c["generated_tokens"]) for c in conc_runs) / k))
                prompt_k = int(round(sum(int(c["prompt_tokens"]) for c in conc_runs) / k))
                per_slot_tok_s_k = sum(float(c["tok_s"]) for c in conc_runs) / k
                agg_tok_s_k = per_slot_tok_s_k * k
                seeded_k_s = max(0.6, round(float(baseline_task_tokens) / max(0.1, per_slot_tok_s_k), 2))
                obs_contention = max(
                    0.0,
                    round(((mean_dur_k / max(0.01, mean_raw_dur_s)) - 1.0) / (k - 1), 3),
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
                    )
                conc_info = {
                    "slots": k,
                    "mean_duration_s": round(mean_dur_k, 3),
                    "per_slot_tok_s": round(per_slot_tok_s_k, 1),
                    "aggregate_tok_s": round(agg_tok_s_k, 1),
                    "seeded_duration_s": seeded_k_s,
                }
                slot_curve.append(
                    {
                        "slots": k,
                        "mean_raw_duration_s": round(mean_dur_k, 3),
                        "per_slot_tok_s": round(per_slot_tok_s_k, 1),
                        "aggregate_tok_s": round(agg_tok_s_k, 1),
                        "seeded_duration_s": seeded_k_s,
                        "observed_contention_factor": obs_contention,
                        "session_id": conc_sid,
                    }
                )

        return {
            **base_res,
            "ok": True,
            "samples": samples,
            "raw_mean_duration_s": round(mean_raw_dur_s, 3),
            "raw_mean_output_tokens": mean_raw_out_tok,
            "measured_tok_s": round(measured_tok_s, 1),
            "seeded_duration_s": seeded_duration_s,
            "observed_contention_factor": obs_contention,
            "concurrency_probe": conc_info,
            "slot_curve": slot_curve,
            "seeded": bool(seed_store),
            "session_id": session_id,
            "elapsed_s": round(time.monotonic() - started_mono, 2),
        }

    # mode == "worker"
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
                cancel_event=handle.cancel_event if handle is not None else None,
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

        raw_dur = float(res.get("duration_s") or 0.0)
        recorded_dur = max(0.6, round(raw_dur, 2))
        metrics = res.get("metrics")
        if sid is not None:
            store.finish(
                sid,
                ok=bool(res["ok"]),
                exit_code=int(res["exit_code"]),
                duration_s=recorded_dur,
                output=str(res["output"]),
                metrics=metrics if isinstance(metrics, dict) else None,
            )

        gen_tok = 0
        if isinstance(metrics, dict):
            out_t = metrics.get("output_tokens") if isinstance(metrics.get("output_tokens"), int) else 0
            think_t = metrics.get("reasoning_tokens") if isinstance(metrics.get("reasoning_tokens"), int) else 0
            gen_tok = out_t + think_t
            if gen_tok <= 0 and isinstance(metrics.get("total_tokens"), int):
                gen_tok = metrics["total_tokens"]
        tok_s = round(float(gen_tok) / raw_dur, 1) if gen_tok > 0 and raw_dur > 0 else None

        return {
            **base_res,
            "ok": bool(res["ok"]),
            "backend": worker_backend,
            "samples": 1,
            "raw_mean_duration_s": round(raw_dur, 3),
            "measured_tok_s": tok_s,
            "seeded_duration_s": recorded_dur if res["ok"] else None,
            "seeded": bool(seed_store and res["ok"]),
            "session_id": sid,
            "error": None if res["ok"] else str(res.get("output") or "Worker benchmark failed."),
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
    report: dict[str, Any] = {
        "ok": succeeded > 0,
        "mode": mode_clean,
        "seeded": bool(seed_store),
        "baseline_task_tokens": baseline_toks if mode_clean == "api" else None,
        "duration_s": round(time.monotonic() - bench_started, 2),
        "succeeded": succeeded,
        "total": len(results),
        "results": results,
        "updated_role_perf": updated_perf,
    }
    return succeeded > 0, report


def format_benchmark_summary(report: dict[str, Any]) -> str:
    if not isinstance(report, dict) or not report.get("results"):
        return json.dumps(report, indent=2)
    lines = [
        f"Benchmark ({report.get('mode')}) finished: {report.get('succeeded')}/{report.get('total')} "
        f"role(s) ok in {report.get('duration_s')}s (seeded={report.get('seeded')})."
    ]
    for r in report.get("results", []):
        if r.get("ok"):
            tok_part = f"{r['measured_tok_s']} tok/s" if r.get("measured_tok_s") is not None else "n/a tok/s"
            dur_part = f"seeded D(1)={r['seeded_duration_s']}s" if r.get("seeded_duration_s") is not None else ""
            curve = r.get("slot_curve") or []
            curve_part = ""
            if len(curve) > 1:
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
                f"  - {r['role']} [{r['endpoint']}/{r['model']}]: {tok_part} | {dur_part}{curve_part}{conc_part}"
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
