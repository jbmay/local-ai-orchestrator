#!/usr/bin/env python3
"""Analyze endpoint concurrency overlap, role throughput, and wave stats from sessions.db."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
from typing import Any


def _default_db_path() -> Path:
    override = os.environ.get("LOCAL_AI_STATE_DB", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "local-ai-orchestrator" / "sessions.db"


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _total_len(intervals: list[tuple[float, float]]) -> float:
    return sum(max(0.0, e - s) for s, e in intervals)


def analyze(
    db_path: Path,
    *,
    cwd_prefix: str | None = None,
    since_minutes: int | None = None,
) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        clauses = ["tool != 'orchestrate'"]
        params: list[Any] = []
        if cwd_prefix:
            resolved = str(Path(cwd_prefix).expanduser().resolve())
            clauses.append("(cwd = ? OR cwd LIKE ?)")
            params.extend([resolved, resolved.rstrip("/") + "/%"])
        if since_minutes is not None and since_minutes > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=since_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses.append("started_at >= ?")
            params.append(cutoff)

        rows = conn.execute(
            f"""
            SELECT session_id, wave_id, role, mode, endpoint, model, status,
                   started_at, finished_at, duration_s, metrics_json, active_slots
            FROM sessions
            WHERE {' AND '.join(clauses)}
            ORDER BY started_at ASC, rowid ASC
            """,
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    intervals_by_ep: dict[str, list[tuple[float, float]]] = {}
    role_rows: dict[str, list[dict[str, Any]]] = {}
    wave_rows: dict[str, list[dict[str, Any]]] = {}
    all_starts: list[float] = []
    all_ends: list[float] = []

    for r in rows:
        st = _parse_ts(r["started_at"])
        if st is None:
            continue
        s_epoch = st.timestamp()
        dur = float(r["duration_s"]) if r["duration_s"] is not None else None
        ft = _parse_ts(r["finished_at"])
        if dur is not None and dur > 0:
            e_epoch = s_epoch + dur
        elif ft is not None:
            e_epoch = max(s_epoch + 0.1, ft.timestamp())
        else:
            e_epoch = datetime.now(timezone.utc).timestamp()

        all_starts.append(s_epoch)
        all_ends.append(e_epoch)

        ep = str(r["endpoint"])
        intervals_by_ep.setdefault(ep, []).append((s_epoch, e_epoch))

        metrics = None
        if r["metrics_json"]:
            try:
                metrics = json.loads(r["metrics_json"])
            except json.JSONDecodeError:
                metrics = None

        rec = {
            "session_id": r["session_id"],
            "wave_id": r["wave_id"],
            "role": r["role"],
            "endpoint": ep,
            "status": r["status"],
            "start": s_epoch,
            "end": e_epoch,
            "duration_s": dur if dur is not None else round(e_epoch - s_epoch, 2),
            "metrics": metrics,
        }
        role_rows.setdefault(str(r["role"]), []).append(rec)
        if r["wave_id"]:
            wave_rows.setdefault(str(r["wave_id"]), []).append(rec)

    if not all_starts:
        return {"db_path": str(db_path), "worker_count": 0, "span_s": 0.0, "endpoints": {}, "roles": {}, "waves": []}

    span_start = min(all_starts)
    span_end = max(all_ends)
    total_span = max(0.01, span_end - span_start)

    # Sweep-line over merged per-endpoint intervals to measure exact simultaneous endpoint overlap
    sweep_events: list[tuple[float, int, str]] = []
    merged_ep: dict[str, list[tuple[float, float]]] = {}
    for ep, ivs in intervals_by_ep.items():
        m = _merge_intervals(ivs)
        merged_ep[ep] = m
        for s, e in m:
            sweep_events.append((s, 1, ep))
            sweep_events.append((e, -1, ep))
    sweep_events.sort(key=lambda x: (x[0], x[1]))

    active_eps: set[str] = set()
    prev_t = span_start
    multi_overlap_s = 0.0
    any_busy_s = 0.0
    solo_s: dict[str, float] = {ep: 0.0 for ep in merged_ep}

    for t, delta, ep in sweep_events:
        if t > prev_t:
            dt = t - prev_t
            if len(active_eps) >= 1:
                any_busy_s += dt
            if len(active_eps) >= 2:
                multi_overlap_s += dt
            if len(active_eps) == 1:
                only = next(iter(active_eps))
                solo_s[only] = solo_s.get(only, 0.0) + dt
        if delta > 0:
            active_eps.add(ep)
        else:
            active_eps.discard(ep)
        prev_t = t

    endpoints_summary = {}
    for ep, ivs in sorted(merged_ep.items()):
        busy = _total_len(ivs)
        endpoints_summary[ep] = {
            "busy_s": round(busy, 2),
            "busy_pct": round(100.0 * busy / total_span, 1),
            "solo_s": round(solo_s.get(ep, 0.0), 2),
            "solo_pct": round(100.0 * solo_s.get(ep, 0.0) / total_span, 1),
        }

    roles_summary = {}
    for r_name, items in sorted(role_rows.items()):
        durs = [float(i["duration_s"]) for i in items if i["duration_s"] is not None]
        ok_count = sum(1 for i in items if i["status"] == "completed")
        out_tok = 0
        tot_tok = 0
        tok_dur = 0.0
        for i in items:
            m = i.get("metrics") or {}
            ot = (m.get("output_tokens") or 0) + (m.get("reasoning_tokens") or 0)
            tt = m.get("total_tokens") or 0
            out_tok += ot
            tot_tok += tt
            if ot > 0 and i["duration_s"] > 0:
                tok_dur += float(i["duration_s"])
        roles_summary[r_name] = {
            "tasks": len(items),
            "succeeded": ok_count,
            "avg_duration_s": round(statistics.mean(durs), 2) if durs else 0.0,
            "median_duration_s": round(statistics.median(durs), 2) if durs else 0.0,
            "output_tokens": out_tok,
            "total_tokens": tot_tok,
            "avg_out_tok_s": round(out_tok / tok_dur, 1) if tok_dur > 0 else None,
        }

    waves_summary = []
    for wid, items in wave_rows.items():
        ws = min(i["start"] for i in items)
        we = max(i["end"] for i in items)
        eps_used = sorted({i["endpoint"] for i in items})
        waves_summary.append(
            {
                "wave_id": wid,
                "tasks": len(items),
                "succeeded": sum(1 for i in items if i["status"] == "completed"),
                "duration_s": round(we - ws, 2),
                "endpoints": eps_used,
            }
        )

    return {
        "db_path": str(db_path),
        "worker_count": len(rows),
        "span_s": round(total_span, 2),
        "multi_endpoint_overlap_s": round(multi_overlap_s, 2),
        "multi_endpoint_overlap_pct": round(100.0 * multi_overlap_s / total_span, 1),
        "idle_s": round(max(0.0, total_span - any_busy_s), 2),
        "idle_pct": round(100.0 * max(0.0, total_span - any_busy_s) / total_span, 1),
        "endpoints": endpoints_summary,
        "roles": roles_summary,
        "waves": waves_summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="analyze_benchmark.py",
        description="Summarize endpoint overlap, role throughput, and wave efficiency from sessions.db.",
    )
    parser.add_argument("--db", type=Path, default=_default_db_path(), help="Path to sessions.db.")
    parser.add_argument("--cwd", default=None, help="Filter sessions to working directory prefix.")
    parser.add_argument("--since-minutes", type=int, default=None, help="Only include sessions started within N minutes.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown summary.")
    args = parser.parse_args(argv)

    try:
        report = analyze(args.db, cwd_prefix=args.cwd, since_minutes=args.since_minutes)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    if report["worker_count"] == 0:
        print(f"No matching worker sessions found in {report['db_path']}.")
        return 0

    print(f"### Benchmark Telemetry ({report['worker_count']} worker runs, span={report['span_s']}s)")
    print()
    print("| Metric | Duration | % of Span |")
    print("| :--- | ---: | ---: |")
    print(f"| >=2 endpoints busy simultaneously | {report['multi_endpoint_overlap_s']}s | {report['multi_endpoint_overlap_pct']}% |")
    for ep_name, ep_info in report["endpoints"].items():
        print(f"| `{ep_name}` total busy (solo) | {ep_info['busy_s']}s ({ep_info['solo_s']}s) | {ep_info['busy_pct']}% ({ep_info['solo_pct']}%) |")
    print(f"| Idle / coordinator gaps | {report['idle_s']}s | {report['idle_pct']}% |")
    print()
    print("| Role | Tasks (OK) | Avg / Med Dur | Out Tokens | Avg Out tok/s |")
    print("| :--- | ---: | ---: | ---: | ---: |")
    for r_name, r_info in report["roles"].items():
        tok_s = f"{r_info['avg_out_tok_s']}" if r_info["avg_out_tok_s"] is not None else "n/a"
        print(
            f"| `{r_name}` | {r_info['tasks']} ({r_info['succeeded']}) | "
            f"{r_info['avg_duration_s']}s / {r_info['median_duration_s']}s | {r_info['output_tokens']} | {tok_s} |"
        )
    if report["waves"]:
        print()
        print("| Wave ID | Tasks (OK) | Duration | Endpoints |")
        print("| :--- | ---: | ---: | :--- |")
        for w in report["waves"]:
            print(f"| `{w['wave_id']}` | {w['tasks']} ({w['succeeded']}) | {w['duration_s']}s | {', '.join(w['endpoints'])} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
