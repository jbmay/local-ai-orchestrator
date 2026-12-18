#!/usr/bin/env python3
"""Heterogeneous work-stealing wave engine (EFT gate + DAG) and ``local-ai-wave`` CLI."""

from __future__ import annotations

import argparse
import concurrent.futures
import heapq
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from local_ai_config import (
    BACKENDS,
    EFFORT_LEVELS,
    TASK_WEIGHT_MULTIPLIERS,
    TASK_WEIGHTS,
    EndpointConfig,
    OrchestratorConfig,
    RoleConfig,
    __version__,
    check_role_dispatch_policy,
    effective_role_concurrency,
    load_config,
    sanitize_output,
)
from local_ai_runner import (
    prewarm_model,
    resolve_backend,
    resolve_cwd,
    run_worker_backend,
)
from local_ai_sessions import SessionStore
from local_ai_wake import ensure_endpoint_awake

_WEIGHT_RANK = {"heavy": 0, "normal": 1, "light": 2}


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


def aggregate_metrics(results: list[dict[str, Any]]) -> dict[str, int | None]:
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


class RoleSpeedEstimator:
    """Rolling 1-slot normalized speed & duration estimator per role."""

    def __init__(
        self,
        role_entries: list[dict[str, Any]],
        perf_stats: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        stats = perf_stats or {}
        self._contention: dict[str, float] = {}
        self._ewma_dur: dict[str, float | None] = {}
        self._ewma_tok_s: dict[str, float | None] = {}
        self._samples: dict[str, int] = {}
        self._max_conc: dict[str, int] = {}
        self._order: dict[str, int] = {}

        for idx, entry in enumerate(role_entries):
            role: RoleConfig = entry["role"]
            ep: EndpointConfig = entry["endpoint"]
            r_name = role.name
            r_stat = stats.get(r_name) or {}
            self._contention[r_name] = max(0.0, float(ep.contention_factor))
            raw_dur = r_stat.get("ewma_duration_s")
            raw_tok = r_stat.get("ewma_tok_s")
            self._ewma_dur[r_name] = float(raw_dur) if raw_dur is not None else None
            self._ewma_tok_s[r_name] = float(raw_tok) if raw_tok is not None else None
            self._samples[r_name] = int(r_stat.get("samples") or 0)
            self._max_conc[r_name] = int(entry["concurrency"])
            self._order[r_name] = idx

    def has_stats(self, role_name: str) -> bool:
        return self._samples.get(role_name, 0) > 0 and self._ewma_dur.get(role_name) is not None

    def estimate_duration(
        self,
        role_name: str,
        active_slots_including_this: int,
        weight: str = "normal",
    ) -> float:
        base = self._ewma_dur.get(role_name)
        base_dur = float(base) if base is not None else 120.0
        c = self._contention.get(role_name, 0.45)
        scale = 1.0 + c * max(0, int(active_slots_including_this) - 1)
        w_mult = TASK_WEIGHT_MULTIPLIERS.get(weight, 1.0)
        return max(0.05, base_dur * scale * w_mult)

    def speed_sort_key(self, role_name: str) -> tuple[int, float, float, int, int]:
        if self.has_stats(role_name):
            dur = float(self._ewma_dur[role_name] or 120.0)
            tok_s = float(self._ewma_tok_s.get(role_name) or 0.0)
            return (0, dur, -tok_s, self._max_conc.get(role_name, 1), self._order.get(role_name, 0))
        conc = self._max_conc.get(role_name, 1)
        return (1, float(conc), 0.0, conc, self._order.get(role_name, 0))

    def record(
        self,
        role_name: str,
        *,
        active_slots: int,
        duration_s: float,
        metrics: dict[str, Any] | None,
        weight: str = "normal",
    ) -> None:
        if duration_s <= 0.0:
            return
        alpha = 0.35
        c = self._contention.get(role_name, 0.45)
        scale = 1.0 + c * max(0, int(active_slots) - 1)
        w_mult = TASK_WEIGHT_MULTIPLIERS.get(weight, 1.0)
        norm_dur = max(0.05, float(duration_s) / (scale * w_mult))
        prev_dur = self._ewma_dur.get(role_name)
        self._ewma_dur[role_name] = norm_dur if prev_dur is None else (alpha * norm_dur + (1.0 - alpha) * prev_dur)
        self._samples[role_name] = self._samples.get(role_name, 0) + 1

        if isinstance(metrics, dict):
            out_tok = metrics.get("output_tokens") if isinstance(metrics.get("output_tokens"), int) else 0
            think_tok = metrics.get("reasoning_tokens") if isinstance(metrics.get("reasoning_tokens"), int) else 0
            gen_tok = out_tok + think_tok
            if gen_tok <= 0 and isinstance(metrics.get("total_tokens"), int) and metrics["total_tokens"] > 0:
                gen_tok = metrics["total_tokens"]
            if gen_tok > 0:
                norm_tok_s = (float(gen_tok) / float(duration_s)) * scale
                prev_tok = self._ewma_tok_s.get(role_name)
                self._ewma_tok_s[role_name] = (
                    norm_tok_s if prev_tok is None else (alpha * norm_tok_s + (1.0 - alpha) * prev_tok)
                )

    def summary(self, role_name: str) -> dict[str, Any]:
        dur = self._ewma_dur.get(role_name)
        tok = self._ewma_tok_s.get(role_name)
        return {
            "samples": self._samples.get(role_name, 0),
            "ewma_duration_s": round(dur, 2) if dur is not None else None,
            "ewma_tok_s": round(tok, 1) if tok is not None else None,
        }


def should_admit_slot(
    candidate_role: str,
    *,
    candidate_k: int,
    next_task: dict[str, Any],
    ready_tasks: list[dict[str, Any]],
    role_entries: dict[str, dict[str, Any]],
    active_by_role: dict[str, int],
    active_by_endpoint: dict[str, int],
    running_tasks: list[dict[str, Any]],
    estimator: RoleSpeedEstimator,
    now_mono: float,
    any_running: bool,
) -> bool:
    """Earliest-Finish-Time (EFT) admission gate for heterogeneous speed-aware stealing."""
    if not any_running:
        return True
    if not estimator.has_stats(candidate_role):
        return True

    cand_normal_dur = estimator.estimate_duration(candidate_role, candidate_k, "normal")
    faster_roles = [
        r_name
        for r_name in role_entries
        if r_name != candidate_role
        and estimator.has_stats(r_name)
        and estimator.estimate_duration(r_name, 1, "normal") < cand_normal_dur
    ]
    if not faster_roles:
        return True

    t_take = estimator.estimate_duration(candidate_role, candidate_k, str(next_task.get("weight") or "normal"))

    heap: list[tuple[float, str, int]] = []
    for f_name in faster_roles:
        f_conc = int(role_entries[f_name]["concurrency"])
        f_running = [rt for rt in running_tasks if rt["role_name"] == f_name]
        for rt in f_running:
            elapsed = max(0.0, now_mono - float(rt["started_mono"]))
            est_dur = float(rt["est_dur"])
            rem = max(0.05, 0.25 * est_dur, est_dur - elapsed)
            heapq.heappush(heap, (rem, f_name, len(f_running)))
        for _ in range(max(0, f_conc - len(f_running))):
            heapq.heappush(heap, (0.0, f_name, max(1, len(f_running) + 1)))

    if not heap:
        return True

    for task in ready_tasks:
        avail, f_name, slot_k = heapq.heappop(heap)
        step_dur = estimator.estimate_duration(f_name, slot_k, str(task.get("weight") or "normal"))
        heapq.heappush(heap, (avail + step_dur, f_name, slot_k))

    t_leave = max(item[0] for item in heap)
    return t_take < t_leave


def _validate_dag(tasks: list[dict[str, Any]]) -> str | None:
    id_set = {t["id"] for t in tasks}
    adj: dict[str, list[str]] = {t["id"]: [] for t in tasks}
    in_degree: dict[str, int] = {t["id"]: 0 for t in tasks}

    for task in tasks:
        tid = task["id"]
        for dep in task["depends_on"]:
            if dep == tid:
                return f"Task '{tid}' cannot depend on itself."
            if dep not in id_set:
                return f"Task '{tid}' depends_on unknown task id '{dep}'."
            adj[dep].append(tid)
            in_degree[tid] += 1

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for nxt in adj[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited != len(tasks):
        return "Cycle detected in task depends_on graph."
    return None


def _preflight_target(
    ep: EndpointConfig,
    model: str,
    *,
    wake: bool,
    prewarm_timeout: int,
) -> tuple[bool, str]:
    if wake and ep.wake is not None:
        wake_ok, wake_msg = ensure_endpoint_awake(ep)
        if not wake_ok:
            return False, f"Endpoint '{ep.name}' wake pre-flight failed:\n{wake_msg}"
    warm_ok, warm_msg = prewarm_model(ep, model, prewarm_timeout)
    if not warm_ok:
        return False, warm_msg
    return True, "ready"


def execute_parallel_wave(
    cfg: OrchestratorConfig,
    store: SessionStore,
    *,
    role_name: str | None = None,
    role_names: list[str] | None = None,
    tasks: list[dict[str, Any]],
    backend: str | None = None,
    max_concurrency: int | None = None,
    role_concurrency: dict[str, int] | None = None,
    wake: bool = True,
    timeout_seconds: int | None = None,
    tool_name: str = "run_parallel_workers",
) -> tuple[bool, str]:
    requested_roles: list[str] = []
    if role_names:
        for raw_r in role_names:
            if isinstance(raw_r, str) and raw_r.strip():
                requested_roles.append(raw_r.strip())
    if role_name and role_name.strip():
        requested_roles.insert(0, role_name.strip())

    # Deduplicate while preserving order
    deduped_roles: list[str] = []
    for r in requested_roles:
        if r not in deduped_roles:
            deduped_roles.append(r)

    if not deduped_roles:
        return False, "Missing required non-empty 'role' or 'roles' argument."

    if not isinstance(tasks, list) or not tasks:
        return False, "Missing required non-empty 'tasks' array."

    wave_backend, backend_err = resolve_backend(backend, default=cfg.default_backend)
    if backend_err or wave_backend is None:
        return False, backend_err or "Invalid backend."

    role_entries: list[dict[str, Any]] = []
    endpoint_models: dict[str, str] = {}
    pool_mode: str | None = None
    conc_overrides = role_concurrency or {}

    for r_name in deduped_roles:
        policy_err = check_role_dispatch_policy(r_name)
        if policy_err:
            return False, policy_err

        role, endpoint, role_err = cfg.get_role(r_name)
        if role_err or role is None or endpoint is None:
            return False, role_err or f"Invalid role '{r_name}'."

        if pool_mode is None:
            pool_mode = role.mode
        elif role.mode != pool_mode:
            return (
                False,
                f"Cannot mix role modes in a single wave pool ('{deduped_roles[0]}' is '{pool_mode}', "
                f"'{role.name}' is '{role.mode}'). Run read-only scout waves separately from edit waves.",
            )

        if endpoint.mutually_exclusive_models:
            prev_model = endpoint_models.get(endpoint.name)
            if prev_model is not None and prev_model != role.model:
                return (
                    False,
                    f"Anti-thrashing policy: cannot mix models '{prev_model}' and '{role.model}' on "
                    f"mutually_exclusive endpoint '{endpoint.name}' in one wave.",
                )
            endpoint_models[endpoint.name] = role.model

        allowed_conc = effective_role_concurrency(role)
        if r_name in conc_overrides:
            req = int(conc_overrides[r_name])
        elif len(deduped_roles) == 1 and max_concurrency is not None:
            req = int(max_concurrency)
        else:
            req = allowed_conc
        eff_conc = max(1, min(req, allowed_conc))

        role_entries.append({"role": role, "endpoint": endpoint, "concurrency": eff_conc})

    validated: list[dict[str, Any]] = []
    seen_task_ids: set[str] = set()
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            return False, f"Task at index {idx} must be an object."
        task_id = str(task.get("id") or f"task-{idx + 1}").strip()
        if not task_id:
            return False, f"Task at index {idx} has an empty 'id'."
        if task_id in seen_task_ids:
            return False, f"Duplicate task id '{task_id}' in tasks array."
        seen_task_ids.add(task_id)

        prompt = task.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return False, f"Task '{task_id}' is missing a non-empty 'prompt'."
        cwd, cwd_err = resolve_cwd(task.get("cwd"))
        if cwd_err or cwd is None:
            return False, f"Task '{task_id}': {cwd_err}"

        raw_effort = task.get("reasoning_effort")
        if raw_effort is not None:
            effort_val: str | None = str(raw_effort).strip().lower()
            if effort_val not in EFFORT_LEVELS:
                return False, f"Task '{task_id}': invalid reasoning_effort '{effort_val}'."
        else:
            effort_val = None

        task_backend, task_backend_err = resolve_backend(
            task.get("backend"),
            default=cfg.default_backend,
            fallback=wave_backend,
        )
        if task_backend_err or task_backend is None:
            return False, f"Task '{task_id}': {task_backend_err}"

        weight = str(task.get("weight") or "normal").strip().lower()
        if weight not in TASK_WEIGHTS:
            return False, f"Task '{task_id}': invalid weight '{weight}'; expected one of {TASK_WEIGHTS}."

        raw_deps = task.get("depends_on")
        if raw_deps is None:
            deps: list[str] = []
        elif isinstance(raw_deps, list):
            deps = [str(d).strip() for d in raw_deps if str(d).strip()]
        else:
            return False, f"Task '{task_id}': 'depends_on' must be an array of task IDs."

        validated.append(
            {
                "idx": idx,
                "id": task_id,
                "prompt": prompt,
                "cwd": cwd,
                "effort": effort_val,
                "backend": task_backend,
                "weight": weight,
                "depends_on": deps,
            }
        )

    dag_err = _validate_dag(validated)
    if dag_err:
        return False, dag_err

    wave_started = time.monotonic()
    wave_id = f"wave-{os.getpid()}-{secrets.token_hex(3)}"

    # Parallel pre-flight across all unique (endpoint, model) targets
    unique_targets: dict[tuple[str, str], EndpointConfig] = {}
    for entry in role_entries:
        ep: EndpointConfig = entry["endpoint"]
        r: RoleConfig = entry["role"]
        unique_targets[(ep.name, r.model)] = ep

    prewarm_timeout = min(cfg.prewarm_timeout_seconds, cfg.max_timeout_seconds)
    target_ok: dict[tuple[str, str], bool] = {}
    target_errs: dict[tuple[str, str], str] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(unique_targets))) as pre_pool:
        fut_map = {
            pre_pool.submit(_preflight_target, ep, model, wake=wake, prewarm_timeout=prewarm_timeout): (ep_name, model)
            for (ep_name, model), ep in unique_targets.items()
        }
        for fut in concurrent.futures.as_completed(fut_map):
            key = fut_map[fut]
            try:
                ok_pf, msg_pf = fut.result()
            except Exception as exc:  # noqa: BLE001
                ok_pf, msg_pf = False, str(exc)
            target_ok[key] = ok_pf
            if not ok_pf:
                target_errs[key] = msg_pf

    healthy_entries = [
        e for e in role_entries if target_ok.get((e["endpoint"].name, e["role"].model), False)
    ]
    if not healthy_entries:
        err_summary = "\n".join(target_errs.values())
        return False, err_summary or "All configured wave endpoints failed pre-flight."

    warnings: list[str] = []
    for (ep_name, model), err_msg in sorted(target_errs.items()):
        warnings.append(f"Warning: skipping unavailable target {ep_name}/{model}: {err_msg}")

    contention_by_role = {e["role"].name: e["endpoint"].contention_factor for e in healthy_entries}
    perf_stats = store.get_role_perf_stats(
        [e["role"].name for e in healthy_entries],
        contention_by_role=contention_by_role,
    )
    estimator = RoleSpeedEstimator(healthy_entries, perf_stats)

    role_map = {e["role"].name: e for e in healthy_entries}
    active_by_role: dict[str, int] = {r_name: 0 for r_name in role_map}
    active_by_endpoint: dict[str, int] = {}
    for e in healthy_entries:
        active_by_endpoint.setdefault(e["endpoint"].name, 0)

    total_slots = sum(int(e["concurrency"]) for e in healthy_entries)
    if len(deduped_roles) > 1 and max_concurrency is not None:
        total_slots = max(1, min(int(max_concurrency), total_slots))
    per_task_limit = max(2000, cfg.max_output_chars // max(1, len(validated)))

    completed_ids: set[str] = set()
    failed_ids: set[str] = set()
    skipped_ids: set[str] = set()
    results_by_idx: dict[int, dict[str, Any]] = {}
    pending = list(validated)

    def _run_dispatched(
        item: dict[str, Any],
        assigned_role: RoleConfig,
        assigned_ep: EndpointConfig,
        sid: str,
        handle: Any,
        effort: str,
        resolved_timeout: int,
    ) -> dict[str, Any]:
        store.update_phase(sid, "running")
        task_started = time.monotonic()
        try:
            res = run_worker_backend(
                backend=item["backend"],
                role=assigned_role,
                endpoint=assigned_ep,
                prompt=item["prompt"],
                cwd=item["cwd"],
                effort=effort,
                timeout_seconds=resolved_timeout,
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
            "idx": item["idx"],
            "id": item["id"],
            "session_id": sid,
            "role": assigned_role.name,
            "endpoint": assigned_ep.name,
            "backend": item["backend"],
            "effort": effort,
            "weight": item["weight"],
            "cwd": str(item["cwd"]),
            **res,
            "output": sanitize_output(str(res["output"]), max_chars=per_task_limit),
        }

    in_flight: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}
    role_task_counts: dict[str, int] = {r_name: 0 for r_name in role_map}

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, total_slots)) as pool:
            while pending or in_flight:
                # 1. Transitively skip tasks whose prerequisites failed or were skipped
                blocked_set = failed_ids | skipped_ids
                progressed_skip = True
                while progressed_skip:
                    progressed_skip = False
                    still_pending: list[dict[str, Any]] = []
                    for item in pending:
                        bad_deps = [d for d in item["depends_on"] if d in blocked_set]
                        if bad_deps:
                            skipped_ids.add(item["id"])
                            blocked_set.add(item["id"])
                            progressed_skip = True
                            results_by_idx[item["idx"]] = {
                                "idx": item["idx"],
                                "id": item["id"],
                                "session_id": "skipped",
                                "role": "skipped",
                                "endpoint": "none",
                                "backend": item["backend"],
                                "effort": item["effort"] or "n/a",
                                "weight": item["weight"],
                                "cwd": str(item["cwd"]),
                                "ok": False,
                                "exit_code": 1,
                                "duration_s": 0.0,
                                "metrics": None,
                                "output": f"Skipped because prerequisite task(s) {', '.join(bad_deps)} did not succeed.",
                            }
                        else:
                            still_pending.append(item)
                    pending = still_pending

                # 2. Partition ready vs waiting tasks
                ready = [item for item in pending if all(d in completed_ids for d in item["depends_on"])]
                ready.sort(key=lambda t: (_WEIGHT_RANK.get(t["weight"], 1), t["idx"]))

                # 3. Dispatch ready tasks to fastest idle eligible slots passing EFT gate
                while ready and len(in_flight) < total_slots:
                    idle_roles = [
                        r_name
                        for r_name, entry in role_map.items()
                        if active_by_role[r_name] < int(entry["concurrency"])
                    ]
                    if not idle_roles:
                        break
                    idle_roles.sort(key=estimator.speed_sort_key)

                    dispatched_any = False
                    now_mono = time.monotonic()
                    running_meta = list(in_flight.values())
                    next_task = ready[0]

                    for r_name in idle_roles:
                        entry = role_map[r_name]
                        r_obj: RoleConfig = entry["role"]
                        ep_obj: EndpointConfig = entry["endpoint"]
                        cand_k = active_by_endpoint[ep_obj.name] + 1
                        if not should_admit_slot(
                            r_name,
                            candidate_k=cand_k,
                            next_task=next_task,
                            ready_tasks=ready,
                            role_entries=role_map,
                            active_by_role=active_by_role,
                            active_by_endpoint=active_by_endpoint,
                            running_tasks=running_meta,
                            estimator=estimator,
                            now_mono=now_mono,
                            any_running=bool(in_flight),
                        ):
                            continue

                        task = ready.pop(0)
                        pending.remove(task)
                        active_by_role[r_name] += 1
                        active_by_endpoint[ep_obj.name] += 1
                        slot_count = active_by_endpoint[ep_obj.name]
                        effort = task["effort"] or r_obj.default_effort
                        default_t = r_obj.timeout_seconds or cfg.default_timeout_seconds
                        resolved_t = max(
                            30,
                            min(int(timeout_seconds) if timeout_seconds is not None else default_t, cfg.max_timeout_seconds),
                        )
                        sid, handle = store.register(
                            tool=tool_name,
                            role=r_obj,
                            endpoint=ep_obj,
                            backend=task["backend"],
                            cwd=task["cwd"],
                            prompt=task["prompt"],
                            effort=effort,
                            task_id=task["id"],
                            phase="starting",
                            wave_id=wave_id,
                            active_slots=slot_count,
                        )
                        est_dur = estimator.estimate_duration(r_name, slot_count, task["weight"])
                        fut = pool.submit(
                            _run_dispatched,
                            task,
                            r_obj,
                            ep_obj,
                            sid,
                            handle,
                            effort,
                            resolved_t,
                        )
                        in_flight[fut] = {
                            "item": task,
                            "role_name": r_name,
                            "endpoint_name": ep_obj.name,
                            "active_slots": slot_count,
                            "started_mono": time.monotonic(),
                            "est_dur": est_dur,
                            "session_id": sid,
                        }
                        dispatched_any = True
                        break

                    if not dispatched_any:
                        break

                if not in_flight:
                    if not pending:
                        break
                    # Defensive guard if an unreachable dependency somehow slipped through
                    break

                wait_timeout = 5.0 if (ready and in_flight) else None
                done_futs, _ = concurrent.futures.wait(
                    in_flight.keys(),
                    timeout=wait_timeout,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done_futs:
                    meta = in_flight.pop(fut)
                    r_name = meta["role_name"]
                    ep_name = meta["endpoint_name"]
                    active_by_role[r_name] = max(0, active_by_role[r_name] - 1)
                    active_by_endpoint[ep_name] = max(0, active_by_endpoint[ep_name] - 1)
                    role_task_counts[r_name] = role_task_counts.get(r_name, 0) + 1

                    res = fut.result()
                    results_by_idx[res["idx"]] = res
                    task_id = res["id"]
                    if res["ok"]:
                        completed_ids.add(task_id)
                        estimator.record(
                            r_name,
                            active_slots=int(meta["active_slots"]),
                            duration_s=float(res.get("duration_s") or 0.0),
                            metrics=res.get("metrics"),
                            weight=str(meta["item"].get("weight") or "normal"),
                        )
                    else:
                        failed_ids.add(task_id)
    finally:
        # Cancel any still-running tasks if interrupted or aborted unexpectedly
        for meta in list(in_flight.values()):
            store.cancel(meta["session_id"], cascade=False)

    results = [results_by_idx[i] for i in range(len(validated)) if i in results_by_idx]
    wave_duration = round(time.monotonic() - wave_started, 2)
    succeeded = sum(1 for item in results if item["ok"])
    wave_metrics = format_metrics_summary(aggregate_metrics(results))
    wave_metrics_suffix = f", {wave_metrics}" if wave_metrics else ""

    if len(healthy_entries) == 1:
        only_entry = healthy_entries[0]
        only_role: RoleConfig = only_entry["role"]
        only_ep: EndpointConfig = only_entry["endpoint"]
        workers = min(len(validated), int(only_entry["concurrency"]))
        header = (
            f"Parallel wave completed: {succeeded}/{len(results)} succeeded "
            f"(role={only_role.name}, backend={wave_backend}, endpoint={only_ep.name}, "
            f"model={only_role.model_spec}, max_concurrency={workers}, duration={wave_duration}s{wave_metrics_suffix})."
        )
    else:
        role_parts = []
        for e in healthy_entries:
            rn = e["role"].name
            perf = estimator.summary(rn)
            tok_part = f"@{perf['ewma_tok_s']}tok/s" if perf.get("ewma_tok_s") else ""
            role_parts.append(f"{rn}(x{e['concurrency']}, tasks={role_task_counts.get(rn, 0)}{tok_part})")
        header = (
            f"Heterogeneous parallel wave completed: {succeeded}/{len(results)} succeeded "
            f"(roles=[{', '.join(role_parts)}], backend={wave_backend}, duration={wave_duration}s{wave_metrics_suffix})."
        )

    sections = [*warnings, header]
    for item in results:
        status_label = "ok" if item["ok"] else ("skipped" if item["session_id"] == "skipped" else f"failed(exit={item['exit_code']})")
        task_metrics = format_metrics_summary(item.get("metrics"))
        task_metrics_suffix = f", {task_metrics}" if task_metrics else ""
        sections.append(
            f"### {item['id']} [role={item['role']}, session={item['session_id']}, backend={item['backend']}, {status_label}, "
            f"effort={item['effort']}, duration={item['duration_s']}s{task_metrics_suffix}, cwd={item['cwd']}]\n\n{item['output']}"
        )

    return succeeded > 0, "\n\n".join(sections)


def _parse_cli_role_specs(raw_specs: list[str]) -> tuple[list[str], dict[str, int]] | tuple[None, str]:
    roles: list[str] = []
    overrides: dict[str, int] = {}
    for raw in raw_specs:
        for part in str(raw).split(","):
            tok = part.strip()
            if not tok:
                continue
            if ":" in tok:
                r_part, s_part = tok.split(":", 1)
                r_name = r_part.strip()
                try:
                    slots = int(s_part.strip())
                except ValueError:
                    return None, f"Invalid slot count in role spec '{tok}'; expected integer."
                if not r_name or slots < 1:
                    return None, f"Invalid role spec '{tok}'; expected 'role' or 'role:N' with N >= 1."
                roles.append(r_name)
                overrides[r_name] = slots
            else:
                roles.append(tok)
    if not roles:
        return None, "At least one role is required."
    return roles, overrides


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-ai-wave",
        description="Execute a parallel batch of disjoint tasks across one or more configured roles.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--tasks-file", default="-", help="JSON tasks file path, or '-' to read JSON from stdin.")
    parser.add_argument("--max-concurrency", type=int, default=None, help="Optional concurrency cap.")
    parser.add_argument("--backend", choices=BACKENDS, default=None, help="Execution backend override.")
    parser.add_argument("--timeout", type=int, default=None, help="Per-task execution timeout in seconds.")
    parser.add_argument("--no-wake", action="store_true", help="Skip endpoint wake pre-flight.")
    parser.add_argument(
        "--roles",
        action="append",
        default=None,
        help="Comma-separated role specs (role or role:slots); may be repeated.",
    )
    parser.add_argument(
        "role",
        nargs="?",
        default=None,
        help="Configured role name (or comma-separated role[:slots] specs) from config.json.",
    )

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if cfg.load_error:
        print(cfg.load_error, file=sys.stderr)
        return 2

    raw_specs: list[str] = []
    if args.role:
        raw_specs.append(args.role)
    if args.roles:
        raw_specs.extend(args.roles)
    if not raw_specs:
        parser.error("Provide positional role (or --roles).")

    parsed_roles, parsed_second = _parse_cli_role_specs(raw_specs)
    if parsed_roles is None:
        print(parsed_second, file=sys.stderr)
        return 2
    assert isinstance(parsed_second, dict)

    try:
        if args.tasks_file == "-":
            if sys.stdin.isatty():
                parser.error("Provide --tasks-file PATH or pipe JSON tasks via stdin.")
            raw_text = sys.stdin.read()
        else:
            raw_text = Path(args.tasks_file).expanduser().read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to read tasks JSON: {exc}", file=sys.stderr)
        return 2

    if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list):
        tasks = parsed["tasks"]
    elif isinstance(parsed, list):
        tasks = parsed
    else:
        print("Tasks JSON must be a non-empty array or {'tasks': [...]} object.", file=sys.stderr)
        return 2

    if not tasks:
        print("Tasks array must not be empty.", file=sys.stderr)
        return 2

    store = SessionStore(
        cfg.state_db,
        max_finished_rows=cfg.dashboard.max_finished_rows,
        host_id=cfg.dashboard.host_id,
        max_event_bytes=cfg.dashboard.max_session_event_bytes,
        dashboard=cfg.dashboard,
    )
    try:
        ok, report_text = execute_parallel_wave(
            cfg,
            store,
            role_names=parsed_roles,
            tasks=tasks,
            backend=args.backend,
            max_concurrency=args.max_concurrency,
            role_concurrency=parsed_second or None,
            wake=not args.no_wake,
            timeout_seconds=args.timeout,
            tool_name="cli_wave",
        )
    except KeyboardInterrupt:
        print("Parallel wave interrupted by user (SIGINT).", file=sys.stderr)
        return 130
    finally:
        store.close()

    print(report_text)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
