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
from datetime import datetime, timezone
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
    derive_project_name,
    effective_role_concurrency,
    load_config,
    parent_session_id_from_env,
    root_session_id_from_env,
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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _task_prompt_preview(prompt: str, max_chars: int = 160) -> str:
    compact = " ".join(str(prompt or "").strip().split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


def _resolve_slot_point(
    k: int,
    *,
    base_dur: float,
    base_tok_s: float | None,
    contention_factor: float,
    by_slots_numeric: dict[int, dict[str, Any]],
) -> tuple[float, float | None, bool, int, float]:
    """Return ``(normal_dur_s, est_tok_s, measured, samples, scale_vs_k1)`` for concurrency ``k``."""
    slot_k = max(1, int(k))
    c = max(0.0, float(contention_factor))

    k1_entry = by_slots_numeric.get(1)
    ref1_dur = float(k1_entry["ewma_duration_s"]) if (k1_entry and k1_entry.get("ewma_duration_s") is not None) else base_dur

    if slot_k in by_slots_numeric and by_slots_numeric[slot_k].get("ewma_duration_s") is not None:
        entry = by_slots_numeric[slot_k]
        dur = max(0.05, float(entry["ewma_duration_s"]))
        tok_raw = entry.get("ewma_tok_s")
        tok_val = float(tok_raw) if tok_raw is not None else None
        samples = int(entry.get("samples") or 0)
        scale = dur / max(0.05, ref1_dur)
        return dur, tok_val, True, samples, scale

    valid_keys = [
        kx for kx, kv in by_slots_numeric.items()
        if isinstance(kv, dict) and kv.get("ewma_duration_s") is not None
    ]
    if valid_keys:
        lo_keys = [kx for kx in valid_keys if kx < slot_k]
        hi_keys = [kx for kx in valid_keys if kx > slot_k]
        if lo_keys and hi_keys:
            k_lo = max(lo_keys)
            k_hi = min(hi_keys)
            frac = float(slot_k - k_lo) / float(k_hi - k_lo)
            dur_lo = float(by_slots_numeric[k_lo]["ewma_duration_s"])
            dur_hi = float(by_slots_numeric[k_hi]["ewma_duration_s"])
            dur = max(0.05, dur_lo + frac * (dur_hi - dur_lo))
            t_lo = by_slots_numeric[k_lo].get("ewma_tok_s")
            t_hi = by_slots_numeric[k_hi].get("ewma_tok_s")
            tok_val = (float(t_lo) + frac * (float(t_hi) - float(t_lo))) if (t_lo is not None and t_hi is not None) else None
            return dur, tok_val, False, 0, dur / max(0.05, ref1_dur)

        k_ref = max(lo_keys) if lo_keys else min(hi_keys)
        ref = by_slots_numeric[k_ref]
        ref_scale = max(0.05, 1.0 + c * max(0, k_ref - 1))
        cur_scale = 1.0 + c * (slot_k - 1)
        ratio = cur_scale / ref_scale
        dur = max(0.05, float(ref["ewma_duration_s"]) * ratio)
        ref_tok = ref.get("ewma_tok_s")
        tok_val = (float(ref_tok) / ratio) if ref_tok is not None else None
        return dur, tok_val, False, 0, dur / max(0.05, ref1_dur)

    scale = 1.0 + c * (slot_k - 1)
    dur = max(0.05, base_dur * scale)
    tok_val = (float(base_tok_s) / scale) if base_tok_s is not None else None
    return dur, tok_val, False, 0, scale


def _coerce_by_slots(by_slots: dict[str, dict[str, Any]] | None) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    if not isinstance(by_slots, dict):
        return out
    for raw_k, raw_v in by_slots.items():
        if not isinstance(raw_v, dict):
            continue
        try:
            k_int = int(raw_k)
        except (TypeError, ValueError):
            continue
        if k_int >= 1:
            out[k_int] = dict(raw_v)
    return out


def project_role_slot_durations(
    ewma_duration_s: float | None,
    ewma_tok_s: float | None,
    contention_factor: float,
    max_concurrency: int,
    *,
    by_slots: dict[str, dict[str, Any]] | None = None,
    cap_slots: int = 8,
) -> list[dict[str, Any]]:
    """Project per-slot task durations D(k), tok/s, and aggregate tok/s across concurrency 1..k."""
    base_dur = float(ewma_duration_s) if ewma_duration_s is not None else 120.0
    by_slots_num = _coerce_by_slots(by_slots)
    slot_cap = max(1, min(int(max_concurrency), cap_slots))
    projected: list[dict[str, Any]] = []
    for k in range(1, slot_cap + 1):
        normal_s, tok_val, measured, samples, scale = _resolve_slot_point(
            k,
            base_dur=base_dur,
            base_tok_s=ewma_tok_s,
            contention_factor=contention_factor,
            by_slots_numeric=by_slots_num,
        )
        projected.append(
            {
                "slots": k,
                "scale": round(scale, 3),
                "normal_s": round(normal_s, 1),
                "heavy_s": round(max(0.05, normal_s * TASK_WEIGHT_MULTIPLIERS["heavy"]), 1),
                "light_s": round(max(0.05, normal_s * TASK_WEIGHT_MULTIPLIERS["light"]), 1),
                "est_tok_s": round(tok_val, 1) if tok_val is not None else None,
                "aggregate_tok_s": round(tok_val * k, 1) if tok_val is not None else None,
                "measured": measured,
                "samples": samples,
            }
        )
    return projected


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
    """Rolling per-concurrency speed & duration estimator per role."""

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
        self._by_slots: dict[str, dict[int, dict[str, Any]]] = {}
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
            self._by_slots[r_name] = _coerce_by_slots(r_stat.get("by_slots"))
            self._max_conc[r_name] = int(entry["concurrency"])
            self._order[r_name] = idx

    def has_stats(self, role_name: str) -> bool:
        return (self._samples.get(role_name, 0) > 0 and self._ewma_dur.get(role_name) is not None) or bool(
            self._by_slots.get(role_name)
        )

    def estimate_duration(
        self,
        role_name: str,
        active_slots_including_this: int,
        weight: str = "normal",
    ) -> float:
        base = self._ewma_dur.get(role_name)
        base_dur = float(base) if base is not None else 120.0
        normal_dur, _, _, _, _ = _resolve_slot_point(
            active_slots_including_this,
            base_dur=base_dur,
            base_tok_s=self._ewma_tok_s.get(role_name),
            contention_factor=self._contention.get(role_name, 0.45),
            by_slots_numeric=self._by_slots.get(role_name, {}),
        )
        w_mult = TASK_WEIGHT_MULTIPLIERS.get(weight, 1.0)
        return max(0.05, normal_dur * w_mult)

    def estimate_tok_s(self, role_name: str, active_slots_including_this: int) -> float | None:
        base = self._ewma_dur.get(role_name)
        base_dur = float(base) if base is not None else 120.0
        _, tok_val, _, _, _ = _resolve_slot_point(
            active_slots_including_this,
            base_dur=base_dur,
            base_tok_s=self._ewma_tok_s.get(role_name),
            contention_factor=self._contention.get(role_name, 0.45),
            by_slots_numeric=self._by_slots.get(role_name, {}),
        )
        return tok_val

    def speed_sort_key(self, role_name: str) -> tuple[int, float, float, int, int]:
        if self.has_stats(role_name):
            dur = self.estimate_duration(role_name, 1, "normal")
            tok_s = float(self.estimate_tok_s(role_name, 1) or self._ewma_tok_s.get(role_name) or 0.0)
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
        k = max(1, int(active_slots))
        c = self._contention.get(role_name, 0.45)
        scale = 1.0 + c * (k - 1)
        w_mult = TASK_WEIGHT_MULTIPLIERS.get(weight, 1.0)
        slot_dur = max(0.05, float(duration_s) / w_mult)

        gen_tok = 0
        if isinstance(metrics, dict):
            out_tok = metrics.get("output_tokens") if isinstance(metrics.get("output_tokens"), int) else 0
            think_tok = metrics.get("reasoning_tokens") if isinstance(metrics.get("reasoning_tokens"), int) else 0
            gen_tok = out_tok + think_tok
            if gen_tok <= 0 and isinstance(metrics.get("total_tokens"), int) and metrics["total_tokens"] > 0:
                gen_tok = metrics["total_tokens"]

        slot_map = self._by_slots.setdefault(role_name, {})
        prev_slot = slot_map.get(k) or {"samples": 0, "ewma_duration_s": None, "ewma_tok_s": None}
        prev_sdur = prev_slot.get("ewma_duration_s")
        new_sdur = slot_dur if prev_sdur is None else (alpha * slot_dur + (1.0 - alpha) * float(prev_sdur))
        prev_stok = prev_slot.get("ewma_tok_s")
        if gen_tok > 0:
            raw_tok_s = float(gen_tok) / float(duration_s)
            new_stok: float | None = (
                raw_tok_s if prev_stok is None else (alpha * raw_tok_s + (1.0 - alpha) * float(prev_stok))
            )
        else:
            new_stok = prev_stok
        slot_map[k] = {
            "samples": int(prev_slot.get("samples") or 0) + 1,
            "ewma_duration_s": round(new_sdur, 2),
            "ewma_tok_s": round(new_stok, 1) if new_stok is not None else None,
        }

        self._samples[role_name] = self._samples.get(role_name, 0) + 1
        if k == 1 or 1 not in slot_map:
            norm_dur = max(0.05, float(duration_s) / (scale * w_mult)) if k > 1 else slot_dur
            prev_dur = self._ewma_dur.get(role_name)
            self._ewma_dur[role_name] = norm_dur if prev_dur is None else (alpha * norm_dur + (1.0 - alpha) * prev_dur)
            if gen_tok > 0:
                norm_tok_s = (float(gen_tok) / float(duration_s)) * (scale if k > 1 else 1.0)
                prev_tok = self._ewma_tok_s.get(role_name)
                self._ewma_tok_s[role_name] = (
                    norm_tok_s if prev_tok is None else (alpha * norm_tok_s + (1.0 - alpha) * prev_tok)
                )
        else:
            k1 = slot_map[1]
            self._ewma_dur[role_name] = float(k1["ewma_duration_s"])
            if k1.get("ewma_tok_s") is not None:
                self._ewma_tok_s[role_name] = float(k1["ewma_tok_s"])

    def by_slots_summary(self, role_name: str) -> dict[str, dict[str, Any]]:
        slot_map = self._by_slots.get(role_name, {})
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(slot_map):
            entry = slot_map[k]
            dur = entry.get("ewma_duration_s")
            tok = entry.get("ewma_tok_s")
            out[str(k)] = {
                "samples": int(entry.get("samples") or 0),
                "ewma_duration_s": round(float(dur), 2) if dur is not None else None,
                "ewma_tok_s": round(float(tok), 1) if tok is not None else None,
            }
        return out

    def summary(self, role_name: str) -> dict[str, Any]:
        dur = self._ewma_dur.get(role_name)
        tok = self._ewma_tok_s.get(role_name)
        return {
            "samples": self._samples.get(role_name, 0),
            "ewma_duration_s": round(dur, 2) if dur is not None else None,
            "ewma_tok_s": round(tok, 1) if tok is not None else None,
            "by_slots": self.by_slots_summary(role_name),
        }


def _simulate_makespan(
    slots: list[list[Any]],
    tasks: list[dict[str, Any]],
    estimator: RoleSpeedEstimator,
) -> float:
    """Greedily assign remaining tasks across simulated active slots and return pool finish time."""
    sim = [list(s) for s in slots]
    for task in tasks:
        t_weight = str(task.get("weight") or "normal")
        best_idx = 0
        best_finish = float("inf")
        for idx, (avail, r_name, ep_k) in enumerate(sim):
            cand_finish = float(avail) + estimator.estimate_duration(str(r_name), int(ep_k), t_weight)
            if cand_finish < best_finish:
                best_finish = cand_finish
                best_idx = idx
        sim[best_idx][0] = best_finish
    return max((float(s[0]) for s in sim), default=0.0)


def evaluate_slot_admission(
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
) -> tuple[bool, dict[str, Any]]:
    """Full-pool makespan EFT admission gate returning ``(admitted, decision_metadata)``."""
    ep_name = role_entries[candidate_role]["endpoint"].name
    weight = str(next_task.get("weight") or "normal")
    base_decision: dict[str, Any] = {
        "role": candidate_role,
        "endpoint": ep_name,
        "candidate_k": int(candidate_k),
        "next_task_id": str(next_task.get("id") or ""),
        "next_task_weight": weight,
        "ready_count": len(ready_tasks),
        "faster_roles": [],
        "t_take_s": None,
        "t_leave_s": None,
        "slot_est_s": None,
        "sibling_slowdown_ratio": 1.0,
    }

    has_cand_stats = estimator.has_stats(candidate_role)
    cand_slot_dur = estimator.estimate_duration(candidate_role, candidate_k, weight) if has_cand_stats else None
    if cand_slot_dur is not None:
        base_decision["slot_est_s"] = round(cand_slot_dur, 2)
        base_decision["t_take_s"] = round(cand_slot_dur, 2)

    if not any_running:
        return True, {**base_decision, "admitted": True, "reason": "deadlock_guard"}
    if not has_cand_stats or cand_slot_dur is None:
        return True, {**base_decision, "admitted": True, "reason": "cold_start"}

    cand_normal_dur = estimator.estimate_duration(candidate_role, candidate_k, "normal")
    faster_roles = [
        r_name
        for r_name in role_entries
        if r_name != candidate_role
        and estimator.has_stats(r_name)
        and estimator.estimate_duration(r_name, 1, "normal") < cand_normal_dur
    ]
    base_decision["faster_roles"] = list(faster_roles)

    # Option B: Hold candidate endpoint at current concurrency (let running + idle faster slots drain ready_tasks)
    hold_slots: list[list[Any]] = []
    admit_slots: list[list[Any]] = []
    max_slowdown = 1.0

    for rt in running_tasks:
        rt_role = str(rt["role_name"])
        rt_ep = role_entries[rt_role]["endpoint"].name if rt_role in role_entries else str(rt.get("endpoint_name") or "")
        cur_ep_k = max(1, int(active_by_endpoint.get(rt_ep, 1)))
        elapsed = max(0.0, now_mono - float(rt["started_mono"]))
        est_dur = float(rt["est_dur"])
        rem = max(0.05, 0.25 * est_dur, est_dur - elapsed)
        hold_slots.append([rem, rt_role, cur_ep_k])

        if rt_ep == ep_name:
            cur_base = estimator.estimate_duration(rt_role, cur_ep_k, "normal")
            new_base = estimator.estimate_duration(rt_role, candidate_k, "normal")
            slow_ratio = max(1.0, new_base / max(0.05, cur_base))
            max_slowdown = max(max_slowdown, slow_ratio)
            admit_slots.append([rem * slow_ratio, rt_role, int(candidate_k)])
        else:
            admit_slots.append([rem, rt_role, cur_ep_k])

    for f_name in faster_roles:
        f_conc = int(role_entries[f_name]["concurrency"])
        f_active = active_by_role.get(f_name, 0)
        f_ep = role_entries[f_name]["endpoint"].name
        f_ep_k = max(1, active_by_endpoint.get(f_ep, 0) + 1)
        for _ in range(max(0, f_conc - f_active)):
            hold_slots.append([0.0, f_name, f_ep_k])
            admit_slots.append([0.0, f_name, f_ep_k])

    if not hold_slots:
        return True, {**base_decision, "admitted": True, "reason": "no_faster_slots"}

    # Option A also opens candidate_k for next_task now, draining remaining ready_tasks[1:]
    admit_slots.append([cand_slot_dur, candidate_role, int(candidate_k)])

    makespan_hold = _simulate_makespan(hold_slots, ready_tasks, estimator)
    makespan_admit = _simulate_makespan(admit_slots, ready_tasks[1:], estimator)

    admitted = makespan_admit < makespan_hold
    reason = "admitted_eft" if admitted else "backed_off_eft"
    return admitted, {
        **base_decision,
        "admitted": admitted,
        "reason": reason,
        "t_take_s": round(makespan_admit, 2),
        "t_leave_s": round(makespan_hold, 2),
        "slot_est_s": round(cand_slot_dur, 2),
        "sibling_slowdown_ratio": round(max_slowdown, 3),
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
    admitted, _ = evaluate_slot_admission(
        candidate_role,
        candidate_k=candidate_k,
        next_task=next_task,
        ready_tasks=ready_tasks,
        role_entries=role_entries,
        active_by_role=active_by_role,
        active_by_endpoint=active_by_endpoint,
        running_tasks=running_tasks,
        estimator=estimator,
        now_mono=now_mono,
        any_running=any_running,
    )
    return admitted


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
    project: str | None = None,
    parent_session_id: str | None = None,
    root_session_id: str | None = None,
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
    wave_started_iso = _utc_now_iso()
    wave_id = f"wave-{os.getpid()}-{secrets.token_hex(3)}"
    wave_project = derive_project_name(validated[0]["cwd"], explicit_project=project)
    wave_parent = parent_session_id if parent_session_id is not None else parent_session_id_from_env()
    wave_root = (
        root_session_id
        if root_session_id is not None
        else (wave_parent if parent_session_id is not None else (root_session_id_from_env() or wave_parent))
    )

    completed_ids: set[str] = set()
    failed_ids: set[str] = set()
    skipped_ids: set[str] = set()
    active_by_role: dict[str, int] = {e["role"].name: 0 for e in role_entries}
    active_by_endpoint: dict[str, int] = {}
    for e in role_entries:
        active_by_endpoint.setdefault(e["endpoint"].name, 0)
    role_task_counts: dict[str, int] = {e["role"].name: 0 for e in role_entries}
    in_flight: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}
    warnings: list[str] = []

    def _emit_queue(
        q_status: str,
        *,
        entries: list[dict[str, Any]],
        ready_items: list[dict[str, Any]],
        waiting_items: list[dict[str, Any]],
        eft_decisions: list[dict[str, Any]],
        est: RoleSpeedEstimator | None,
        total_slot_cap: int,
        finished_at: str | None = None,
    ) -> None:
        ordered_entries = (
            sorted(entries, key=lambda e: est.speed_sort_key(e["role"].name))
            if est is not None
            else entries
        )
        role_rows: list[dict[str, Any]] = []
        for e in ordered_entries:
            r_obj: RoleConfig = e["role"]
            ep_obj: EndpointConfig = e["endpoint"]
            rn = r_obj.name
            perf = est.summary(rn) if est is not None else {"samples": 0, "ewma_duration_s": None, "ewma_tok_s": None, "by_slots": {}}
            role_rows.append(
                {
                    "role": rn,
                    "endpoint": ep_obj.name,
                    "model": r_obj.model_spec,
                    "mode": r_obj.mode,
                    "max_concurrency": int(e["concurrency"]),
                    "active_slots": active_by_role.get(rn, 0),
                    "endpoint_active_slots": active_by_endpoint.get(ep_obj.name, 0),
                    "contention_factor": float(ep_obj.contention_factor),
                    "tasks_completed": role_task_counts.get(rn, 0),
                    "samples": perf["samples"],
                    "ewma_duration_s": perf["ewma_duration_s"],
                    "ewma_tok_s": perf["ewma_tok_s"],
                    "by_slots": perf.get("by_slots") or {},
                    "has_stats": est.has_stats(rn) if est is not None else False,
                    "projected_slot_durations": project_role_slot_durations(
                        perf["ewma_duration_s"],
                        perf["ewma_tok_s"],
                        ep_obj.contention_factor,
                        int(e["concurrency"]),
                        by_slots=perf.get("by_slots"),
                    ),
                }
            )

        in_flight_rows = [
            {
                "id": m["item"]["id"],
                "session_id": m["session_id"],
                "role": m["role_name"],
                "endpoint": m["endpoint_name"],
                "weight": m["item"]["weight"],
                "active_slots": m["active_slots"],
                "est_dur_s": round(float(m["est_dur"]), 1),
                "started_at": m["started_at"],
                "prompt_preview": _task_prompt_preview(m["item"]["prompt"]),
            }
            for m in sorted(in_flight.values(), key=lambda x: float(x["started_mono"]))
        ]
        ready_rows = [
            {
                "id": t["id"],
                "weight": t["weight"],
                "depends_on": list(t["depends_on"]),
                "prompt_preview": _task_prompt_preview(t["prompt"]),
            }
            for t in ready_items
        ]
        waiting_rows = [
            {
                "id": t["id"],
                "weight": t["weight"],
                "depends_on": list(t["depends_on"]),
                "unmet_deps": [d for d in t["depends_on"] if d not in completed_ids],
                "prompt_preview": _task_prompt_preview(t["prompt"]),
            }
            for t in waiting_items
        ]
        payload = {
            "backend": wave_backend,
            "project": wave_project,
            "parent_session_id": wave_parent,
            "root_session_id": wave_root,
            "total_slots": total_slot_cap,
            "counts": {
                "total": len(validated),
                "in_flight": len(in_flight_rows),
                "ready": len(ready_rows),
                "waiting_deps": len(waiting_rows),
                "completed": len(completed_ids),
                "failed": len(failed_ids),
                "skipped": len(skipped_ids),
            },
            "roles": role_rows,
            "in_flight": in_flight_rows,
            "ready": ready_rows,
            "waiting_deps": waiting_rows,
            "eft_decisions": list(eft_decisions),
            "warnings": list(warnings),
        }
        try:
            store.upsert_wave_queue(
                wave_id,
                status=q_status,
                payload=payload,
                started_at=wave_started_iso,
                finished_at=finished_at,
                project=wave_project,
                parent_session_id=wave_parent,
                root_session_id=wave_root,
            )
        except Exception:  # noqa: BLE001
            pass

    initial_ready = [t for t in validated if not t["depends_on"]]
    initial_ready.sort(key=lambda t: (_WEIGHT_RANK.get(t["weight"], 1), t["idx"]))
    initial_waiting = [t for t in validated if t["depends_on"]]
    _emit_queue(
        "preflight",
        entries=role_entries,
        ready_items=initial_ready,
        waiting_items=initial_waiting,
        eft_decisions=[],
        est=None,
        total_slot_cap=sum(int(e["concurrency"]) for e in role_entries),
    )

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

    for (ep_name, model), err_msg in sorted(target_errs.items()):
        warnings.append(f"Warning: skipping unavailable target {ep_name}/{model}: {err_msg}")

    healthy_entries = [
        e for e in role_entries if target_ok.get((e["endpoint"].name, e["role"].model), False)
    ]
    if not healthy_entries:
        _emit_queue(
            "finished",
            entries=role_entries,
            ready_items=[],
            waiting_items=[],
            eft_decisions=[],
            est=None,
            total_slot_cap=0,
            finished_at=_utc_now_iso(),
        )
        err_summary = "\n".join(target_errs.values())
        return False, err_summary or "All configured wave endpoints failed pre-flight."

    contention_by_role = {e["role"].name: e["endpoint"].contention_factor for e in healthy_entries}
    perf_stats = store.get_role_perf_stats(
        [e["role"].name for e in healthy_entries],
        contention_by_role=contention_by_role,
    )
    estimator = RoleSpeedEstimator(healthy_entries, perf_stats)

    role_map = {e["role"].name: e for e in healthy_entries}
    active_by_role = {r_name: 0 for r_name in role_map}
    active_by_endpoint = {}
    for e in healthy_entries:
        active_by_endpoint.setdefault(e["endpoint"].name, 0)

    total_slots = sum(int(e["concurrency"]) for e in healthy_entries)
    if len(deduped_roles) > 1 and max_concurrency is not None:
        total_slots = max(1, min(int(max_concurrency), total_slots))
    per_task_limit = max(2000, cfg.max_output_chars // max(1, len(validated)))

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

    role_task_counts = {r_name: 0 for r_name in role_map}
    queue_finished = False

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
                cycle_decisions: dict[str, dict[str, Any]] = {}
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
                        admitted, decision = evaluate_slot_admission(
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
                        )
                        cycle_decisions[r_name] = decision
                        if not admitted:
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
                            parent_session_id=wave_parent,
                            root_session_id=wave_root,
                            project=derive_project_name(task["cwd"], explicit_project=project),
                            active_slots=slot_count,
                        )
                        for sibling_meta in in_flight.values():
                            if sibling_meta["endpoint_name"] == ep_obj.name:
                                sibling_meta["peak_slots"] = max(int(sibling_meta["peak_slots"]), slot_count)
                                sibling_meta["est_dur"] = estimator.estimate_duration(
                                    sibling_meta["role_name"],
                                    slot_count,
                                    sibling_meta["item"]["weight"],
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
                            "peak_slots": slot_count,
                            "started_mono": time.monotonic(),
                            "started_at": _utc_now_iso(),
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

                ready_set = {t["id"] for t in ready}
                waiting_items = [t for t in pending if t["id"] not in ready_set]
                ordered_decisions = [
                    cycle_decisions[rn]
                    for rn in sorted(cycle_decisions.keys(), key=estimator.speed_sort_key)
                ]
                _emit_queue(
                    "running",
                    entries=healthy_entries,
                    ready_items=ready,
                    waiting_items=waiting_items,
                    eft_decisions=ordered_decisions,
                    est=estimator,
                    total_slot_cap=total_slots,
                )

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
                    peak_slots = max(int(meta["active_slots"]), int(meta.get("peak_slots") or 1))
                    if peak_slots > int(meta["active_slots"]):
                        store.update_active_slots(meta["session_id"], peak_slots)
                    if res["ok"]:
                        completed_ids.add(task_id)
                        estimator.record(
                            r_name,
                            active_slots=peak_slots,
                            duration_s=float(res.get("duration_s") or 0.0),
                            metrics=res.get("metrics"),
                            weight=str(meta["item"].get("weight") or "normal"),
                        )
                    else:
                        failed_ids.add(task_id)

        _emit_queue(
            "finished",
            entries=healthy_entries,
            ready_items=[],
            waiting_items=[],
            eft_decisions=[],
            est=estimator,
            total_slot_cap=total_slots,
            finished_at=_utc_now_iso(),
        )
        queue_finished = True
    finally:
        # Cancel any still-running tasks if interrupted or aborted unexpectedly
        for meta in list(in_flight.values()):
            store.cancel(meta["session_id"], cascade=False)
        if not queue_finished:
            _emit_queue(
                "finished",
                entries=healthy_entries,
                ready_items=[],
                waiting_items=[],
                eft_decisions=[],
                est=estimator,
                total_slot_cap=total_slots,
                finished_at=_utc_now_iso(),
            )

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
    parser.add_argument("--parent-session-id", default=None, help="Optional parent caller/orchestrator session ID.")
    parser.add_argument("--project", default=None, help="Optional project tag for dashboard filtering.")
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
            project=args.project.strip() if isinstance(args.project, str) and args.project.strip() else None,
            parent_session_id=(
                args.parent_session_id.strip()
                if isinstance(args.parent_session_id, str) and args.parent_session_id.strip()
                else None
            ),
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
