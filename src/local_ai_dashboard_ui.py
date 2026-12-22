"""Self-contained HTML/CSS/JS frontend for the local-ai-orchestrator live dashboard."""

from __future__ import annotations

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Local AI Orchestrator — Dashboard</title>
<style>
  :root {
    --bg: #0d1117;
    --bg-elev: #161b22;
    --bg-card: #1c222b;
    --bg-hover: #222936;
    --border: #2d3542;
    --text: #e6edf3;
    --text-muted: #8b949e;
    --accent: #58a6ff;
    --green: #3fb950;
    --amber: #d29922;
    --red: #f85149;
    --purple: #bc8cff;
    --cyan: #39c5cf;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 14px; line-height: 1.45; }
  a { color: var(--accent); }
  button, input, select { font-family: inherit; font-size: 13px; color: var(--text); background: var(--bg-elev); border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; }
  button { cursor: pointer; background: var(--bg-card); transition: background 0.15s, border-color 0.15s; }
  button:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--accent); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.danger { border-color: rgba(248, 81, 73, 0.5); color: #ff7b72; }
  button.danger:hover:not(:disabled) { background: rgba(248, 81, 73, 0.15); border-color: var(--red); }
  button.primary { border-color: rgba(88, 166, 255, 0.55); color: var(--accent); }
  .badge { display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; border: 1px solid var(--border); background: var(--bg-elev); white-space: nowrap; }
  .badge.ok { color: var(--green); border-color: rgba(63,185,80,0.4); background: rgba(63,185,80,0.1); }
  .badge.run { color: var(--accent); border-color: rgba(88,166,255,0.45); background: rgba(88,166,255,0.12); }
  .badge.warn { color: var(--amber); border-color: rgba(210,153,34,0.45); background: rgba(210,153,34,0.12); }
  .badge.err { color: var(--red); border-color: rgba(248,81,73,0.45); background: rgba(248,81,73,0.12); }
  .badge.pe { color: var(--cyan); border-color: rgba(57,197,207,0.45); background: rgba(57,197,207,0.14); }
  .badge.muted { color: var(--text-muted); }
  .dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; background: currentColor; }
  .pulse { animation: pulse 1.6s infinite; }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }

  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 20px; border-bottom: 1px solid var(--border); background: var(--bg-elev); position: sticky; top: 0; z-index: 20; }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 600; letter-spacing: -0.01em; }
  .header-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .mono { font-family: var(--mono); }
  .muted { color: var(--text-muted); }

  .layout { display: grid; grid-template-columns: 1fr; gap: 16px; padding: 16px 20px; max-width: 1700px; margin: 0 auto; }
  .layout.with-inspector { grid-template-columns: minmax(420px, 1.05fr) minmax(420px, 0.95fr); align-items: start; }
  @media (max-width: 1100px) { .layout.with-inspector { grid-template-columns: 1fr; } }

  section.panel { background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .panel-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 11px 14px; border-bottom: 1px solid var(--border); }
  .panel-title { font-weight: 600; font-size: 14px; display: flex; align-items: center; gap: 8px; }
  .panel-body { padding: 12px 14px; }

  .endpoints-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 10px; }
  .ep-card { background: var(--bg-card); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; }
  .ep-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
  .ep-name { font-weight: 600; font-size: 14px; }
  .ep-url { font-family: var(--mono); font-size: 11px; color: var(--text-muted); word-break: break-all; }
  .ep-models { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 2px; }
  .model-pill { font-family: var(--mono); font-size: 11px; padding: 2px 7px; border-radius: 5px; background: rgba(63,185,80,0.12); border: 1px solid rgba(63,185,80,0.35); color: var(--green); }
  .ep-meta { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 12px; color: var(--text-muted); }

  .roles-table-wrap { overflow-x: auto; }
  .roles-table { width: 100%; border-collapse: collapse; font-size: 12px; }
  .roles-table th { text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--text-muted); padding: 6px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  .roles-table td { padding: 8px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  .roles-table tr:last-child td { border-bottom: none; }
  .slot-chips { display: flex; flex-wrap: wrap; gap: 4px; }
  .slot-chip { font-family: var(--mono); font-size: 11px; padding: 2px 7px; border-radius: 5px; border: 1px solid var(--border); background: rgba(255,255,255,0.025); white-space: nowrap; }
  .slot-chip.measured { border-color: rgba(63, 185, 80, 0.35); background: rgba(63, 185, 80, 0.08); }
  .slot-chip.estimated { border-style: dashed; color: var(--text-muted); }
  .slot-chip.active { border-color: var(--accent); border-style: solid; background: rgba(88, 166, 255, 0.14); color: var(--accent); }
  .bench-config { border: 1px solid var(--border); border-radius: 8px; background: var(--bg-card); padding: 12px; margin-bottom: 12px; display: flex; flex-direction: column; gap: 10px; }
  .bench-presets { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .bench-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 8px; }
  .bench-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
  .bench-field label { font-size: 11px; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .bench-checks { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; font-size: 12px; }
  .bench-checks label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }
  .bench-modal-overlay { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.72); display: flex; align-items: center; justify-content: center; padding: 20px; z-index: 45; overscroll-behavior: contain; }
  .bench-modal { background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; width: min(1140px, 95vw); max-height: 88vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 18px 48px rgba(0, 0, 0, 0.55); overscroll-behavior: contain; }
  .bench-modal-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); background: var(--bg-card); flex-shrink: 0; }
  .bench-modal-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 10px 16px; border-bottom: 1px solid var(--border); background: var(--bg-elev); flex-shrink: 0; }
  .bench-modal-body { flex: 1 1 auto; min-height: 0; overflow: auto; overscroll-behavior: contain; padding: 0 12px 12px; }
  .bench-modal-body .roles-table thead th { position: sticky; top: 0; background: var(--bg-elev); z-index: 2; }

  .queue-card { border: 1px solid var(--border); border-radius: 8px; background: var(--bg-card); overflow: hidden; margin-bottom: 10px; }
  .queue-card:last-child { margin-bottom: 0; }
  .queue-card.running { border-color: rgba(88, 166, 255, 0.45); }
  .queue-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 12px; background: rgba(255,255,255,0.02); border-bottom: 1px solid var(--border); cursor: pointer; }
  .queue-head:hover { background: var(--bg-hover); }
  .queue-body { padding: 10px 12px; display: flex; flex-direction: column; gap: 10px; }
  .queue-roles-strip { display: flex; flex-wrap: wrap; gap: 6px; }
  .queue-role-pill { font-size: 11.5px; padding: 4px 8px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg); display: inline-flex; gap: 7px; align-items: center; }
  .eft-strip { display: flex; flex-direction: column; gap: 5px; }
  .eft-item { font-size: 12px; padding: 6px 10px; border-radius: 6px; border: 1px solid var(--border); background: rgba(255,255,255,0.02); display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; align-items: center; }
  .eft-item.backoff { border-color: rgba(210, 153, 34, 0.45); background: rgba(210, 153, 34, 0.08); color: #f0c674; }
  .eft-item.admitted { border-color: rgba(63, 185, 80, 0.30); background: rgba(63, 185, 80, 0.05); }
  .queue-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px; }
  .queue-bucket { border: 1px solid var(--border); border-radius: 6px; background: var(--bg); padding: 8px 10px; display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .queue-bucket-title { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); display: flex; justify-content: space-between; align-items: center; }
  .queue-batch-group { display: flex; flex-direction: column; gap: 5px; padding: 6px; border: 1px solid rgba(255,255,255,0.06); border-radius: 6px; background: rgba(255,255,255,0.015); }
  .queue-batch-head { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 11px; color: var(--text-muted); font-family: var(--mono); padding-bottom: 3px; border-bottom: 1px solid rgba(255,255,255,0.05); }
  .queue-orch-link { color: var(--purple); cursor: pointer; text-decoration: underline dotted; font-family: var(--mono); font-size: 12px; font-weight: 600; }
  .queue-orch-link:hover { color: #d2a8ff; }
  .task-chip { border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; background: rgba(255,255,255,0.02); display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
  .task-chip.clickable { cursor: pointer; }
  .task-chip.clickable:hover { border-color: var(--accent); background: var(--bg-hover); }
  .weight-badge { font-size: 10px; font-weight: 600; padding: 1px 6px; border-radius: 999px; border: 1px solid var(--border); text-transform: uppercase; }
  .weight-badge.heavy { color: var(--purple); border-color: rgba(188, 140, 255, 0.4); background: rgba(188, 140, 255, 0.12); }
  .weight-badge.normal { color: var(--accent); border-color: rgba(88, 166, 255, 0.35); background: rgba(88, 166, 255, 0.10); }
  .weight-badge.light { color: var(--text-muted); border-color: rgba(139, 148, 158, 0.35); background: rgba(139, 148, 158, 0.08); }
  .prog-bar { width: 100%; height: 4px; border-radius: 999px; background: rgba(255,255,255,0.08); overflow: hidden; }
  .prog-fill { height: 100%; background: var(--accent); transition: width 0.4s linear; }

  .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .filters input[type="search"] { min-width: 180px; }
  .scope-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; padding: 10px 14px; background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; }
  .scope-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .scope-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); }
  .stack { display: flex; flex-direction: column; gap: 12px; }
  .group-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-muted); margin-bottom: 6px; display: flex; align-items: center; gap: 8px; }

  .wave-box { border: 1px solid var(--border); border-radius: 8px; background: rgba(255,255,255,0.015); overflow: hidden; margin-bottom: 8px; }
  .wave-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: var(--bg-card); border-bottom: 1px solid var(--border); cursor: pointer; }
  .wave-head:hover { background: var(--bg-hover); }
  .wave-tasks { display: flex; flex-direction: column; }
  .orch-box { border: 1px solid rgba(188, 140, 255, 0.35); border-radius: 8px; background: rgba(188, 140, 255, 0.03); overflow: hidden; margin-bottom: 9px; }
  .orch-parent { border-bottom: 1px solid var(--border); }
  .orch-parent > .sess-row { border: none; border-radius: 0; margin-bottom: 0; }
  .orch-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 5px 12px; background: rgba(188, 140, 255, 0.08); border-top: 1px solid var(--border); font-size: 12px; color: var(--purple); cursor: pointer; }
  .orch-bar:hover { background: rgba(188, 140, 255, 0.14); }
  .orch-children { padding: 8px 10px 4px 18px; border-left: 2px solid rgba(188, 140, 255, 0.35); margin-left: 10px; }
  .agent-box { border: 1px solid rgba(57, 197, 207, 0.35); border-radius: 9px; background: rgba(57, 197, 207, 0.03); overflow: hidden; margin-bottom: 10px; }
  .agent-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: rgba(57, 197, 207, 0.09); border-bottom: 1px solid rgba(57, 197, 207, 0.25); font-size: 12px; cursor: pointer; }
  .agent-head:hover { background: rgba(57, 197, 207, 0.15); }
  .agent-children { padding: 8px 10px 4px 16px; border-left: 2px solid rgba(57, 197, 207, 0.35); margin-left: 10px; }

  .sess-row { display: flex; flex-direction: column; gap: 5px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-card); cursor: pointer; margin-bottom: 7px; transition: border-color 0.12s, background 0.12s; }
  .wave-tasks .sess-row { border: none; border-bottom: 1px solid var(--border); border-radius: 0; margin-bottom: 0; background: transparent; padding-left: 20px; }
  .wave-tasks .sess-row:last-child { border-bottom: none; }
  .sess-row:hover { background: var(--bg-hover); }
  .sess-row.selected { border-color: var(--accent); background: rgba(88, 166, 255, 0.08); }
  .sess-row.plan-execute { border-color: rgba(57, 197, 207, 0.42); background: rgba(57, 197, 207, 0.025); }
  .pe-agents-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 6px; margin-top: 2px; }
  .pe-agent-pill { padding: 5px 8px; border-radius: 6px; border: 1px solid var(--border); background: rgba(255,255,255,0.02); font-size: 11.5px; display: flex; flex-direction: column; gap: 2px; }
  .pe-agent-pill.active { border-color: var(--cyan); background: rgba(57, 197, 207, 0.08); }
  .pe-insp-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 8px; }
  .speed-chip { display: inline-flex; align-items: center; gap: 6px; padding: 1px 7px; border-radius: 5px; border: 1px solid rgba(63, 185, 80, 0.30); background: rgba(63, 185, 80, 0.07); color: #7ee787; font-family: var(--mono); font-size: 11px; white-space: nowrap; }
  .ev-handoff { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 5px 10px; border-radius: 6px; border: 1px solid rgba(57, 197, 207, 0.35); background: rgba(57, 197, 207, 0.08); color: var(--cyan); font-family: var(--mono); font-size: 11.5px; }
  .sess-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }
  .sess-id { font-family: var(--mono); font-size: 12px; font-weight: 600; }
  .sess-sub { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--text-muted); align-items: center; }
  .sess-prompt { font-size: 12px; color: #c9d1d9; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }

  .inspector-panel { position: sticky; top: 68px; height: calc(100vh - 86px); max-height: calc(100vh - 86px); display: flex; flex-direction: column; overscroll-behavior: contain; }
  .inspector-meta { flex-shrink: 0; padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--bg-card); font-size: 12px; display: flex; flex-direction: column; gap: 6px; max-height: 34vh; overflow-y: auto; overscroll-behavior: contain; }
  .inspector-controls { flex-shrink: 0; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 8px 14px; border-bottom: 1px solid var(--border); background: var(--bg-elev); }
  .transcript { padding: 12px 14px; overflow-y: auto; flex: 1 1 auto; min-height: 0; overscroll-behavior: contain; display: flex; flex-direction: column; gap: 8px; }
  .transcript > * { flex: 0 0 auto; }

  .ev-text { white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 12.5px; background: rgba(255,255,255,0.02); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; margin: 0; }
  .ev-stderr { white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 12px; background: rgba(248,81,73,0.08); border: 1px solid rgba(248,81,73,0.35); color: #ffa198; border-radius: 6px; padding: 7px 10px; margin: 0; }
  .ev-phase { font-size: 11px; color: var(--text-muted); font-family: var(--mono); padding: 2px 0; }
  details.ev-block { flex: 0 0 auto; border: 1px solid var(--border); border-radius: 6px; background: var(--bg-card); overflow: hidden; }
  details.ev-block > summary { cursor: pointer; padding: 6px 10px; font-size: 12px; font-family: var(--mono); color: var(--text-muted); list-style: none; display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  details.ev-block > summary::-webkit-details-marker { display: none; }
  details.ev-block > summary::before { content: "▸"; flex: 0 0 auto; font-size: 11px; opacity: 0.8; }
  details.ev-block[open] > summary::before { content: "▾"; }
  details.ev-block.thinking > summary { color: var(--purple); }
  details.ev-block.tool-call { border-color: rgba(88, 166, 255, 0.42); background: rgba(88, 166, 255, 0.04); }
  details.ev-block.tool-call > summary { color: var(--accent); background: rgba(88, 166, 255, 0.07); }
  details.ev-block.tool-result { border-color: rgba(63, 185, 80, 0.36); background: rgba(63, 185, 80, 0.03); }
  details.ev-block.tool-result > summary { color: var(--green); background: rgba(63, 185, 80, 0.06); }
  details.ev-block.tool-result.is-error { border-color: rgba(248, 81, 73, 0.58); background: rgba(248, 81, 73, 0.07); }
  details.ev-block.tool-result.is-error > summary { color: var(--red); background: rgba(248, 81, 73, 0.12); }
  details.ev-block.tool-result.is-denied { border-color: rgba(210, 153, 34, 0.70); background: rgba(210, 153, 34, 0.09); }
  details.ev-block.tool-result.is-denied > summary { color: var(--yellow); background: rgba(210, 153, 34, 0.15); }
  .ev-sum-left { min-width: 0; display: flex; align-items: center; gap: 7px; overflow: hidden; flex: 1 1 auto; }
  .ev-sum-right { flex: 0 0 auto; font-size: 11px; color: var(--text-muted); }
  .ev-tool-tag { flex: 0 0 auto; font-size: 10px; font-weight: 700; padding: 1px 6px; border-radius: 4px; letter-spacing: 0.03em; border: 1px solid currentColor; }
  .ev-tool-tag.call { color: var(--accent); background: rgba(88, 166, 255, 0.12); }
  .ev-tool-tag.ok { color: var(--green); background: rgba(63, 185, 80, 0.12); }
  .ev-tool-tag.err { color: var(--red); background: rgba(248, 81, 73, 0.14); }
  .ev-tool-tag.denied { color: var(--yellow); background: rgba(210, 153, 34, 0.16); }
  .ev-tool-name { flex: 0 0 auto; font-weight: 600; }
  .ev-tool-preview { color: var(--text-muted); font-weight: 400; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1 1 auto; min-width: 0; }
  .ev-compaction { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 10px; border-radius: 6px; border: 1px dashed rgba(188, 140, 255, 0.65); background: rgba(188, 140, 255, 0.10); color: var(--purple); font-family: var(--mono); font-size: 12px; }
  .ctx-meter { display: inline-flex; align-items: center; gap: 6px; }
  .ctx-bar-wrap { display: inline-block; width: 72px; height: 6px; border-radius: 999px; background: rgba(255,255,255,0.10); overflow: hidden; vertical-align: middle; }
  .ctx-bar-fill { display: block; height: 100%; border-radius: 999px; background: var(--green); }
  .ctx-bar-fill.warn { background: var(--yellow); }
  .ctx-bar-fill.err { background: var(--red); }
  details.ev-block > pre { margin: 0; padding: 8px 10px; border-top: 1px solid var(--border); white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 12px; max-height: 360px; overflow-y: auto; }

  .empty { padding: 18px; text-align: center; color: var(--text-muted); font-size: 13px; }
  .auth-overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.75); display: flex; align-items: center; justify-content: center; z-index: 50; }
  .auth-box { background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; padding: 20px; width: min(380px, 92vw); display: flex; flex-direction: column; gap: 10px; }
  .hidden { display: none !important; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>Local AI Orchestrator</h1>
    <span id="mode-badge" class="badge muted">loading...</span>
    <span id="conn-badge" class="badge muted">connecting</span>
  </div>
  <div class="header-right">
    <span id="summary-counts" class="muted mono" style="font-size:12px;"></span>
    <button id="refresh-btn" class="primary" title="Force re-probe endpoints">Refresh</button>
  </div>
</header>

<div id="auth-overlay" class="auth-overlay hidden">
  <form id="auth-form" class="auth-box">
    <h3 style="margin:0;">Dashboard Token Required</h3>
    <div class="muted" style="font-size:12px;">Enter the UI bearer token configured on this hub.</div>
    <input id="auth-input" type="password" placeholder="Bearer token" autocomplete="off" required>
    <div id="auth-err" class="muted" style="color:var(--red);font-size:12px;"></div>
    <button type="submit" class="primary">Unlock</button>
  </form>
</div>

<div id="bench-results-modal" class="bench-modal-overlay hidden" role="dialog" aria-modal="true" aria-labelledby="bench-modal-title">
  <div class="bench-modal">
    <div class="bench-modal-head">
      <div class="panel-title">
        <span id="bench-modal-title">Benchmark Results Matrix</span>
        <span id="bench-modal-meta" class="badge muted"></span>
      </div>
      <button id="bench-modal-close" type="button">Close</button>
    </div>
    <div class="bench-modal-filters">
      <select id="bench-res-role"><option value="">All roles</option></select>
      <select id="bench-res-ctx"><option value="">All contexts</option></select>
      <select id="bench-res-slots"><option value="">All slots</option></select>
      <input id="bench-res-search" type="search" placeholder="Search role / model..." style="min-width:170px;">
      <span id="bench-res-count" class="muted mono" style="font-size:11.5px;margin-left:auto;"></span>
    </div>
    <div id="bench-results-wrap" class="bench-modal-body"></div>
  </div>
</div>

<main id="main-layout" class="layout">
  <div class="stack">
    <section class="scope-bar">
      <div style="display:flex;align-items:center;gap:8px;">
        <span class="scope-label">Scope Filter</span>
        <span id="scope-summary" class="muted" style="font-size:12px;">All projects &amp; sessions</span>
      </div>
      <div class="scope-controls">
        <select id="f-project"><option value="">All projects</option></select>
        <select id="f-parent"><option value="">All parent sessions</option></select>
        <button id="f-clear-scope" class="hidden" type="button">Clear Scope</button>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">Endpoints &amp; Loaded Models <span id="ep-count" class="badge muted">0</span></div>
      </div>
      <div class="panel-body">
        <div id="endpoints-grid" class="endpoints-grid"><div class="empty">Loading endpoints...</div></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">Worker Profiles &amp; EFT Estimates <span id="roles-count" class="badge muted">0</span></div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <span class="muted mono" style="font-size:11px;">1-slot EWMA &middot; D(k) = D(1)&middot;(1 + c&middot;(k-1))&middot;weight</span>
          <span id="benchmark-progress-label" class="badge run hidden"></span>
          <span id="benchmark-status" class="badge muted hidden"></span>
          <button id="benchmark-btn" class="primary hidden" type="button">Benchmark Roles</button>
          <button id="benchmark-results-btn" class="hidden" type="button">Benchmark Results</button>
          <button id="benchmark-cancel-btn" class="danger hidden" type="button">Cancel Benchmark</button>
        </div>
      </div>
      <div class="panel-body">
        <div id="bench-config-panel" class="bench-config hidden">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <span style="font-weight:600;font-size:13px;">Configure Role Benchmark</span>
            <div class="bench-presets">
              <span class="muted" style="font-size:11px;">Presets:</span>
              <button type="button" class="bench-preset-btn" data-bench-preset="quick">Quick (short)</button>
              <button type="button" class="bench-preset-btn" data-bench-preset="coding">Coding (0k / 8k / 32k)</button>
              <button type="button" class="bench-preset-btn" data-bench-preset="long">Long Context (0k / 8k / 32k / 64k)</button>
            </div>
          </div>
          <div>
            <div class="scope-label" style="margin-bottom:4px;">Context Sizes (tokens)</div>
            <div class="bench-checks">
              <label><input type="checkbox" class="bench-ctx-cb" value="0" checked> short (0)</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="4096"> 4k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="8192"> 8k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="16384"> 16k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="32768"> 32k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="65536"> 64k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="131072"> 128k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="262144"> 256k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="524288"> 512k</label>
              <label><input type="checkbox" class="bench-ctx-cb" value="1048576"> 1M</label>
              <input id="bench-ctx-custom" type="text" placeholder="custom e.g. 256k,512k,900000" style="min-width:190px;">
            </div>
          </div>
          <div>
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">
              <span class="scope-label">Target Roles</span>
              <button type="button" id="bench-roles-all" style="padding:2px 7px;font-size:11px;">All</button>
              <button type="button" id="bench-roles-none" style="padding:2px 7px;font-size:11px;">None</button>
            </div>
            <div id="bench-roles-checks" class="bench-checks"></div>
          </div>
          <div class="bench-grid">
            <div class="bench-field">
              <label for="bench-mode">Mode</label>
              <select id="bench-mode">
                <option value="api" selected>api (streaming /chat/completions)</option>
                <option value="worker">worker (agent harness)</option>
              </select>
            </div>
            <div class="bench-field">
              <label for="bench-max-tokens">Max Output Tokens</label>
              <input id="bench-max-tokens" type="number" min="64" max="2048" value="384">
            </div>
            <div class="bench-field">
              <label for="bench-samples">Samples (k=1)</label>
              <input id="bench-samples" type="number" min="1" max="5" value="1">
            </div>
            <div class="bench-field">
              <label for="bench-timeout">Timeout (s)</label>
              <input id="bench-timeout" type="number" min="30" max="3600" value="240">
            </div>
          </div>
          <div class="bench-checks">
            <label><input id="bench-concurrency" type="checkbox" checked> Sweep concurrency (k=1..max)</label>
            <label><input id="bench-seed" type="checkbox" checked> Seed EFT stats</label>
            <label><input id="bench-wake" type="checkbox" checked> Wake sleeping endpoints</label>
            <label><input id="bench-cache-bust" type="checkbox" checked> Bust KV prefix cache</label>
          </div>
          <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button id="bench-close-btn" type="button">Close</button>
            <button id="bench-run-btn" class="primary" type="button">Start Benchmark</button>
          </div>
        </div>
        <div id="worker-roles-wrap" class="roles-table-wrap"><div class="empty">Loading worker profiles...</div></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">
          Work Queue &amp; Scheduler
          <span id="queue-active-count" class="badge muted">0 active</span>
          <span id="queue-inflight-count" class="badge muted">0 in flight</span>
          <span id="queue-ready-count" class="badge muted">0 ready</span>
          <span id="queue-blocked-count" class="badge muted">0 blocked</span>
        </div>
      </div>
      <div class="panel-body">
        <div id="work-queues-list"><div class="empty">No active work queued.</div></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">Subagent Sessions</div>
        <div class="filters">
          <select id="f-host"><option value="">All hosts</option></select>
          <select id="f-role"><option value="">All roles</option></select>
          <select id="f-backend">
            <option value="">All backends</option>
            <option value="opencode">opencode</option>
            <option value="pi">pi</option>
            <option value="sdk">sdk</option>
          </select>
          <select id="f-status">
            <option value="">All statuses</option>
            <option value="running">running</option>
            <option value="stale">stale</option>
            <option value="orphaned_running">orphaned_running</option>
            <option value="completed">completed</option>
            <option value="failed">failed</option>
            <option value="cancelled">cancelled</option>
            <option value="timed_out">timed_out</option>
            <option value="orphaned">orphaned</option>
          </select>
          <input id="f-search" type="search" placeholder="Search id / prompt / cwd...">
        </div>
      </div>
      <div class="panel-body stack">
        <div>
          <div class="group-label">Active &amp; Stale <span id="active-count" class="badge muted">0</span></div>
          <div id="active-list"><div class="empty">No active sessions.</div></div>
        </div>
        <div>
          <div class="group-label">Recent Finished <span id="recent-count" class="badge muted">0</span></div>
          <div id="recent-list"><div class="empty">No finished sessions yet.</div></div>
        </div>
      </div>
    </section>
  </div>

  <section id="inspector" class="panel inspector-panel hidden">
    <div class="panel-head">
      <div class="panel-title">
        Transcript Inspector
        <span id="insp-status-badge" class="badge muted"></span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;">
        <button id="insp-cancel-btn" class="danger hidden">Cancel Worker</button>
        <button id="insp-close-btn">Close</button>
      </div>
    </div>
    <div id="insp-meta" class="inspector-meta"></div>
    <div class="inspector-controls">
      <label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;">
        <input id="insp-show-thinking" type="checkbox" checked> Show thinking
      </label>
      <label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;">
        <input id="insp-autoscroll" type="checkbox" checked> Auto-scroll
      </label>
      <span id="insp-metrics" class="mono muted" style="font-size:12px;margin-left:auto;"></span>
    </div>
    <div id="transcript" class="transcript"></div>
  </section>
</main>

<script>
(() => {
  const qs = new URLSearchParams(window.location.search);
  let uiToken = qs.get("token") || sessionStorage.getItem("local_ai_ui_token") || "";
  if (qs.get("token")) {
    sessionStorage.setItem("local_ai_ui_token", uiToken);
  }

  const state = {
    overview: null,
    selectedId: null,
    events: [],
    lastSeq: 0,
    sessionDetail: null,
    overviewEs: null,
    sessionEs: null,
    collapsedWaves: new Set(),
    collapsedOrchs: new Set(),
    collapsedAgents: new Set(),
    collapsedActiveQueues: new Set(),
    scopeProject: qs.get("project") || "",
    scopeParent: qs.get("parent_session_id") || "",
    benchRolesKey: "",
    benchSelectedRoles: null,
  };

  const el = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  function authHeaders() {
    return uiToken ? { Authorization: "Bearer " + uiToken } : {};
  }

  function withTokenUrl(path) {
    if (!uiToken) return path;
    const sep = path.includes("?") ? "&" : "?";
    return path + sep + "token=" + encodeURIComponent(uiToken);
  }

  async function apiFetch(path, opts = {}) {
    const res = await fetch(path, {
      ...opts,
      headers: { ...(opts.headers || {}), ...authHeaders() },
    });
    if (res.status === 401) {
      el("auth-overlay").classList.remove("hidden");
      throw new Error("Unauthorized");
    }
    return res;
  }

  function statusBadgeClass(status) {
    if (status === "running" || status === "preflight") return "run";
    if (status === "completed" || status === "finished") return "ok";
    if (status === "stale" || status === "orphaned_running" || status === "cancelled") return "warn";
    if (status === "failed" || status === "timed_out" || status === "orphaned") return "err";
    return "muted";
  }

  function formatSec(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "—";
    return Number(sec).toFixed(1) + "s";
  }

  function formatDuration(sess) {
    if (sess.duration_s != null) return sess.duration_s.toFixed(1) + "s";
    if (sess.started_at) {
      const startMs = Date.parse(sess.started_at);
      if (!Number.isNaN(startMs)) {
        return Math.max(0, (Date.now() - startMs) / 1000).toFixed(0) + "s";
      }
    }
    return sess.elapsed_s != null ? sess.elapsed_s + "s" : "0s";
  }

  function formatCompactNum(n) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    const num = Number(n);
    if (num >= 1000000) return (num / 1000000).toFixed(2).replace(/\.00$/, "") + "M";
    if (num >= 10000) return (num / 1000).toFixed(1).replace(/\.0$/, "") + "k";
    if (num >= 1000) return (num / 1000).toFixed(1) + "k";
    return String(Math.round(num));
  }

  function truncateLine(raw, maxLen = 92) {
    const clean = String(raw == null ? "" : raw).replace(/\s+/g, " ").trim();
    if (!clean) return "";
    return clean.length <= maxLen ? clean : clean.slice(0, maxLen - 3).trimEnd() + "...";
  }

  function summarizeToolInput(tool, input) {
    if (input == null) return "";
    if (typeof input === "string") return truncateLine(input, 92);
    if (typeof input !== "object") return truncateLine(String(input), 92);
    if (Array.isArray(input)) return truncateLine(JSON.stringify(input), 92);

    const cmd = input.command || input.cmd;
    if (typeof cmd === "string" && cmd.trim()) return truncateLine(cmd, 92);

    const fpath = input.filePath || input.file_path || input.path;
    if (typeof fpath === "string" && fpath.trim()) {
      const start = input.start_line ?? input.offset;
      const end = input.end_line ?? input.limit;
      const span = start != null ? `:${start}${end != null ? "-" + end : ""}` : "";
      return truncateLine(fpath + span, 92);
    }

    const pat = input.pattern || input.query || input.regex;
    if (typeof pat === "string" && pat.trim()) {
      const loc = input.path || input.glob || "";
      return truncateLine(`/${pat}/${loc ? " in " + loc : ""}`, 92);
    }

    if (typeof input.url === "string" && input.url.trim()) return truncateLine(input.url, 92);

    if (Array.isArray(input.roles) || typeof input.role === "string") {
      const rPart = Array.isArray(input.roles) ? input.roles.join(",") : input.role;
      const tPart = Array.isArray(input.tasks) ? ` (${input.tasks.length} tasks)` : "";
      return truncateLine(rPart + tPart, 92);
    }

    if (typeof input.prompt === "string" && input.prompt.trim()) return truncateLine(input.prompt, 92);

    const parts = [];
    for (const [k, v] of Object.entries(input)) {
      if (v == null || v === "") continue;
      if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
        parts.push(`${k}=${String(v)}`);
      } else if (Array.isArray(v)) {
        parts.push(`${k}=[${v.length}]`);
      } else {
        parts.push(`${k}={...}`);
      }
      if (parts.length >= 3) break;
    }
    return truncateLine(parts.join(" "), 92);
  }

  function summarizeToolOutput(output, isError, isDenied) {
    const raw = String(output == null ? "" : output).trim();
    if (!raw) return isDenied ? "blocked by permissions/policy" : (isError ? "error (no output)" : "");
    if (raw.startsWith("{") && raw.endsWith("}")) {
      try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") {
          const msg = parsed.error || parsed.message || parsed.status || parsed.output;
          if (typeof msg === "string" && msg.trim()) return truncateLine(msg, 92);
        }
      } catch (_) {}
    }
    const lines = raw.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    if (!lines.length) return "";
    if (/^exit_code=\d+$/.test(lines[0]) && lines.length > 1) {
      return truncateLine(`${lines[0]} · ${lines[1]}`, 92);
    }
    return truncateLine(lines[0], 92);
  }

  function formatContextSummary(sess) {
    const m = sess && sess.metrics;
    const ctx = m && m.context_tokens != null ? Number(m.context_tokens) : null;
    const win = sess && sess.context_window != null ? Number(sess.context_window) : null;
    if (ctx == null) return null;
    let pct = null;
    let cls = "ok";
    if (win && win > 0) {
      pct = Math.min(999, Math.round((ctx / win) * 100));
      if (pct >= 90) cls = "err";
      else if (pct >= 75) cls = "warn";
    }
    const text = (win && win > 0)
      ? `${formatCompactNum(ctx)}/${formatCompactNum(win)} (${pct}%)`
      : `${formatCompactNum(ctx)}`;
    return { text, pct, cls, ctx, win };
  }

  function formatMetrics(m, sess = null) {
    const hasMetrics = m && typeof m === "object";
    const parts = [];
    const maxSteps = sess && sess.max_steps != null ? Number(sess.max_steps) : null;
    if (hasMetrics && m.turns != null) {
      parts.push("turns=" + m.turns + (maxSteps ? "/" + maxSteps : ""));
    } else if (maxSteps) {
      parts.push("turns=0/" + maxSteps);
    }
    if (hasMetrics && m.tool_calls != null) parts.push("tools=" + m.tool_calls);
    const ctxInfo = hasMetrics ? formatContextSummary({ ...sess, metrics: m }) : null;
    if (ctxInfo) parts.push("ctx=" + ctxInfo.text);
    if (hasMetrics && m.total_tokens != null) {
      let s = "cum=" + formatCompactNum(m.total_tokens);
      const sub = [];
      if (m.input_tokens != null) sub.push("in:" + formatCompactNum(m.input_tokens));
      if (m.output_tokens != null) sub.push("out:" + formatCompactNum(m.output_tokens));
      if (m.reasoning_tokens) sub.push("think:" + formatCompactNum(m.reasoning_tokens));
      if (m.cached_tokens) sub.push("cache:" + formatCompactNum(m.cached_tokens));
      if (sub.length) s += " (" + sub.join(", ") + ")";
      parts.push(s);
    }
    return parts.join(" | ");
  }

  function renderTelemetryBadges(m) {
    if (!m || typeof m !== "object") return "";
    const denied = Number(m.tool_denied || 0);
    const errs = Number(m.tool_errors || 0);
    const otherErrs = Math.max(0, errs - denied);
    const compactions = Number(m.compactions || 0);
    const out = [];
    if (denied > 0) {
      out.push(`<span class="badge warn" title="Tool calls denied or blocked by permissions/policy">${esc(denied)} denied</span>`);
    }
    if (otherErrs > 0) {
      out.push(`<span class="badge err" title="Non-permission tool errors">${esc(otherErrs)} tool err</span>`);
    } else if (errs > 0 && denied === 0) {
      out.push(`<span class="badge err" title="Tool call errors">${esc(errs)} tool err</span>`);
    }
    if (compactions > 0) {
      out.push(`<span class="badge muted" style="color:var(--purple);border-color:rgba(188,140,255,0.45);" title="Context compactions during this session">compacted &times;${esc(compactions)}</span>`);
    }
    return out.join("");
  }

  function formatTokRate(rate) {
    if (rate == null || Number.isNaN(Number(rate))) return "";
    const r = Number(rate);
    if (r <= 0) return "";
    if (r >= 1000) return (r / 1000).toFixed(2).replace(/\.?0+$/, "") + "k t/s";
    if (r >= 100) return Math.round(r) + " t/s";
    return r.toFixed(1) + " t/s";
  }

  function renderSpeedSummary(m, asChip = false) {
    if (!m || typeof m !== "object") return "";
    const dec = formatTokRate(m.decode_tok_s);
    const pref = formatTokRate(m.prefill_tok_s);
    const parts = [];
    if (dec) parts.push("dec " + dec);
    if (pref) parts.push("prefill " + pref);
    if (!parts.length) return "";
    const text = parts.join(" · ");
    if (!asChip) return text;
    return `<span class="speed-chip" title="Observed model decode and prompt prefill throughput">${esc(text)}</span>`;
  }

  function renderWorkerRoles(ov) {
    const roles = Array.isArray(ov && ov.worker_roles) ? ov.worker_roles : [];
    el("roles-count").textContent = String(roles.length);
    const wrap = el("worker-roles-wrap");
    if (!roles.length) {
      wrap.innerHTML = '<div class="empty">No worker profiles configured or observed yet.</div>';
      return;
    }

    const bodyRows = roles.map((r) => {
      const rankBadge = r.speed_rank != null
        ? `<span class="badge ok">#${esc(r.speed_rank)}</span>`
        : '<span class="badge warn">cold-start</span>';
      const activeBadge = r.active_slots > 0
        ? `<span class="badge run">${esc(r.active_slots)}/${esc(r.max_concurrency)}</span>`
        : `<span class="badge muted">0/${esc(r.max_concurrency)}</span>`;
      const ewmaStr = r.cold_start
        ? `<span class="muted">default ${formatSec(r.base_estimate_s)}</span>`
        : `<span class="mono"><b>${r.ewma_tok_s != null ? esc(r.ewma_tok_s) + " tok/s" : "—"}</b> &middot; ${formatSec(r.ewma_duration_s)}</span>`;
      const proj = Array.isArray(r.projected_slot_durations) ? r.projected_slot_durations : [];
      const projHtml = proj.map((p) => {
        const isCurrent = r.endpoint_active_slots > 0 && p.slots === r.endpoint_active_slots;
        const srcCls = isCurrent ? "active" : (p.measured ? "measured" : "estimated");
        const tokPart = p.est_tok_s != null ? ` (${p.est_tok_s} tok/s${p.aggregate_tok_s && p.slots > 1 ? `, ${p.aggregate_tok_s} agg` : ""})` : "";
        const srcLabel = p.measured ? `measured (${p.samples || 0} runs)` : `estimated (c=${r.contention_factor})`;
        const title = `k=${p.slots} [${srcLabel}, scale ${p.scale}x]: normal=${p.normal_s}s, heavy=${p.heavy_s}s, light=${p.light_s}s${tokPart}`;
        const aggBit = (p.aggregate_tok_s != null && p.slots > 1) ? ` [${p.aggregate_tok_s} agg]` : "";
        const tokBit = p.est_tok_s != null ? ` &middot; ${esc(p.est_tok_s)}t/s${esc(aggBit)}` : "";
        return `<span class="slot-chip ${srcCls}" title="${esc(title)}">${esc(p.slots)}&times;: ${esc(p.normal_s)}s${tokBit}</span>`;
      }).join("");

      return `
        <tr>
          <td>${rankBadge}</td>
          <td>
            <div style="font-weight:600;">${esc(r.role)} <span class="badge muted">${esc(r.mode)}</span></div>
            <div class="muted mono" style="font-size:11px;">${esc(r.endpoint)}/${esc(r.model)}</div>
          </td>
          <td>${activeBadge}</td>
          <td class="mono">${esc(r.samples || 0)}</td>
          <td>${ewmaStr}</td>
          <td class="mono">${esc(r.contention_factor)}</td>
          <td><div class="slot-chips">${projHtml}</div></td>
        </tr>`;
    }).join("");

    wrap.innerHTML = `
      <table class="roles-table">
        <thead>
          <tr>
            <th>Speed</th>
            <th>Role / Target</th>
            <th>Slots</th>
            <th>Samples</th>
            <th>1-Slot EWMA</th>
            <th>Contention</th>
            <th>Projected D(k)</th>
          </tr>
        </thead>
        <tbody>${bodyRows}</tbody>
      </table>`;
  }

  function renderEftDecision(d) {
    const batchBit = d.wave_id ? ` <span class="muted">[${esc(d.wave_id)}]</span>` : "";
    if (!d.admitted) {
      const hasFaster = Array.isArray(d.faster_roles) && d.faster_roles.length > 0;
      const faster = hasFaster ? d.faster_roles.join(", ") : "";
      const slowRatio = Number(d.sibling_slowdown_ratio || 1.0);
      const reasonDesc = hasFaster
        ? `reserving ${esc(d.ready_count)} ready task${d.ready_count === 1 ? "" : "s"} for <b>${esc(faster)}</b>${slowRatio > 1.05 ? ` (sibling slowdown ${slowRatio.toFixed(2)}&times;)` : ""}`
        : `self-contention slowdown (${slowRatio.toFixed(2)}&times;) would lengthen pool makespan`;
      return `
        <div class="eft-item backoff">
          <span>
            <b>${esc(d.role)}</b> slot #${esc(d.candidate_k)} backed off &mdash;
            ${reasonDesc}
            (next: <span class="mono">${esc(d.next_task_id)}</span> [${esc(d.next_task_weight)}])${batchBit}
          </span>
          <span class="mono">makespan ${formatSec(d.t_take_s)} &ge; hold ${formatSec(d.t_leave_s)}</span>
        </div>`;
    }
    const detail = d.t_leave_s != null
      ? `makespan ${formatSec(d.t_take_s)} &lt; hold ${formatSec(d.t_leave_s)}`
      : (d.t_take_s != null ? `est ${formatSec(d.t_take_s)}` : "gathering stats");
    return `
      <div class="eft-item admitted">
        <span><b>${esc(d.role)}</b> slot #${esc(d.candidate_k)} admitted (<span class="mono">${esc(d.reason)}</span> &middot; <span class="mono">${esc(d.next_task_id)}</span>)${batchBit}</span>
        <span class="mono">${detail}</span>
      </div>`;
  }

  function groupActiveWorkQueues(queues, ov) {
    const sessById = new Map();
    const activeSessions = Array.isArray(ov && ov.sessions && ov.sessions.active) ? ov.sessions.active : [];
    const recentSessions = Array.isArray(ov && ov.sessions && ov.sessions.recent) ? ov.sessions.recent : [];
    for (const s of [...activeSessions, ...recentSessions]) {
      if (s && s.session_id) sessById.set(s.session_id, s);
    }
    const parentMetaById = new Map();
    const parentList = Array.isArray(ov && ov.parent_sessions) ? ov.parent_sessions : [];
    for (const p of parentList) {
      if (p && p.id) parentMetaById.set(p.id, p);
    }

    const activeBatches = queues.filter((q) => {
      if (!q || q.status === "finished") return false;
      const inFlight = Array.isArray(q.in_flight) ? q.in_flight : [];
      const ready = Array.isArray(q.ready) ? q.ready : [];
      const waiting = Array.isArray(q.waiting_deps) ? q.waiting_deps : [];
      if (q.status === "preflight") return true;
      return inFlight.length > 0 || ready.length > 0 || waiting.length > 0;
    });

    const groupsMap = new Map();
    const groups = [];
    for (const q of activeBatches) {
      const parentId = String(q.parent_session_id || "").trim();
      const rootId = String(q.root_session_id || "").trim();
      const hostId = String(q.host_id || "").trim() || "local";
      const key = parentId ? ("orch:" + parentId) : (rootId ? ("root:" + rootId) : ("shared:" + hostId));

      let grp = groupsMap.get(key);
      if (!grp) {
        const parentSess = parentId ? sessById.get(parentId) : null;
        const parentMeta = parentId ? parentMetaById.get(parentId) : null;
        let ownerKind = "shared";
        if (parentId) {
          if ((parentSess && parentSess.tool === "orchestrate") || (parentMeta && parentMeta.tool === "orchestrate")) {
            ownerKind = "orchestrator";
          } else {
            ownerKind = "agy";
          }
        } else if (rootId) {
          ownerKind = "agy";
        }
        const ownerId = parentId || rootId || hostId;
        const rawPreview = parentSess && parentSess.prompt_preview ? parentSess.prompt_preview : "";
        grp = {
          key,
          ownerKind,
          ownerId,
          ownerSessionId: parentSess ? parentSess.session_id : null,
          ownerPreview: truncateLine(rawPreview, 48),
          rootSessionId: rootId && rootId !== ownerId ? rootId : "",
          hosts: [],
          projects: [],
          status: q.status || "running",
          waves: [],
          rolesMap: new Map(),
          eftMap: new Map(),
          inFlightByBatch: [],
          readyByBatch: [],
          waitingByBatch: [],
          inFlightCount: 0,
          readyCount: 0,
          waitingCount: 0,
        };
        groupsMap.set(key, grp);
        groups.push(grp);
      }

      grp.waves.push(q);
      if (q.status === "running") grp.status = "running";
      else if (q.status === "preflight" && grp.status !== "running") grp.status = "preflight";

      if (q.host_id && !grp.hosts.includes(q.host_id)) grp.hosts.push(q.host_id);
      if (q.project && !grp.projects.includes(q.project)) grp.projects.push(q.project);

      for (const r of Array.isArray(q.roles) ? q.roles : []) {
        if (!r || !r.role) continue;
        const prev = grp.rolesMap.get(r.role);
        const maxConc = Number(r.max_concurrency || 1);
        const activeSlots = Number(r.active_slots || 0);
        if (!prev) {
          grp.rolesMap.set(r.role, {
            role: r.role,
            active_slots: Math.min(maxConc, activeSlots),
            max_concurrency: maxConc,
            ewma_tok_s: r.ewma_tok_s ?? null,
            ewma_duration_s: r.ewma_duration_s ?? null,
          });
        } else {
          const effMax = Math.max(prev.max_concurrency, maxConc);
          prev.max_concurrency = effMax;
          prev.active_slots = Math.min(effMax, prev.active_slots + activeSlots);
          if (r.ewma_tok_s != null) prev.ewma_tok_s = r.ewma_tok_s;
          if (r.ewma_duration_s != null) prev.ewma_duration_s = r.ewma_duration_s;
        }
      }

      for (const d of Array.isArray(q.eft_decisions) ? q.eft_decisions : []) {
        if (!d) continue;
        const eftKey = `${d.role || ""}|${d.candidate_k || ""}|${d.next_task_id || ""}|${d.admitted ? 1 : 0}`;
        if (grp.eftMap.has(eftKey)) grp.eftMap.delete(eftKey);
        grp.eftMap.set(eftKey, { ...d, wave_id: q.wave_id || "" });
      }

      const inFlight = Array.isArray(q.in_flight) ? q.in_flight : [];
      const ready = Array.isArray(q.ready) ? q.ready : [];
      const waiting = Array.isArray(q.waiting_deps) ? q.waiting_deps : [];
      if (inFlight.length) {
        grp.inFlightByBatch.push({ wave_id: q.wave_id, tasks: inFlight });
        grp.inFlightCount += inFlight.length;
      }
      if (ready.length) {
        grp.readyByBatch.push({ wave_id: q.wave_id, tasks: ready });
        grp.readyCount += ready.length;
      }
      if (waiting.length) {
        grp.waitingByBatch.push({ wave_id: q.wave_id, tasks: waiting });
        grp.waitingCount += waiting.length;
      }
    }

    for (const grp of groups) {
      grp.roles = Array.from(grp.rolesMap.values());
      const eftAll = Array.from(grp.eftMap.values());
      grp.eftDecisions = eftAll.slice(-8).map((d) => (grp.waves.length > 1 ? d : { ...d, wave_id: "" }));
    }
    return groups;
  }

  function renderWorkQueues(ov) {
    const rawQueues = Array.isArray(ov && ov.work_queues) ? ov.work_queues : [];
    const filtered = rawQueues.filter(matchesWorkQueueFilters);
    const groups = groupActiveWorkQueues(filtered, ov);

    const totalInFlight = groups.reduce((acc, g) => acc + g.inFlightCount, 0);
    const totalReady = groups.reduce((acc, g) => acc + g.readyCount, 0);
    const totalBlocked = groups.reduce((acc, g) => acc + g.waitingCount, 0);

    const activeBadge = el("queue-active-count");
    activeBadge.textContent = `${groups.length} active`;
    activeBadge.className = "badge " + (groups.length ? "run" : "muted");

    const inFlightBadge = el("queue-inflight-count");
    inFlightBadge.textContent = `${totalInFlight} in flight`;
    inFlightBadge.className = "badge " + (totalInFlight ? "run" : "muted");

    el("queue-ready-count").textContent = `${totalReady} ready`;
    el("queue-blocked-count").textContent = `${totalBlocked} blocked`;

    const listEl = el("work-queues-list");
    if (!groups.length) {
      listEl.innerHTML = '<div class="empty">No active work queued.</div>';
      return;
    }

    listEl.innerHTML = groups.map((g) => {
      const collapsed = state.collapsedActiveQueues.has(g.key);

      let ownerHtml = "";
      if (g.ownerKind === "orchestrator") {
        const idNode = g.ownerSessionId
          ? `<span class="queue-orch-link" data-sid="${esc(g.ownerSessionId)}" title="Open orchestrator inspector">${esc(g.ownerId)}</span>`
          : `<span class="mono" style="font-weight:600;font-size:12px;">${esc(g.ownerId)}</span>`;
        ownerHtml = `<span class="badge" style="color:var(--purple);border-color:rgba(188,140,255,0.45);background:rgba(188,140,255,0.12);">Orchestrator</span>${idNode}${g.ownerPreview ? `<span class="muted" style="font-size:11.5px;">${esc(g.ownerPreview)}</span>` : ""}`;
      } else if (g.ownerKind === "agy") {
        const shortOwner = g.ownerId.length > 20 ? g.ownerId.slice(0, 18) + "…" : g.ownerId;
        ownerHtml = `<span class="badge run">Agy / Caller</span><span class="mono" style="font-weight:600;font-size:12px;" title="${esc(g.ownerId)}">${esc(shortOwner)}</span>`;
      } else {
        ownerHtml = `<span class="badge muted">Shared Queue</span><span class="mono" style="font-weight:600;font-size:12px;">${esc(g.ownerId)}</span>`;
      }

      const rolesHtml = g.roles.map((r) => {
        const perfBit = r.ewma_tok_s != null
          ? `${r.ewma_tok_s}t/s (${formatSec(r.ewma_duration_s)})`
          : (r.ewma_duration_s != null ? formatSec(r.ewma_duration_s) : "cold-start");
        return `
          <span class="queue-role-pill">
            <b>${esc(r.role)}</b>
            <span class="mono">${esc(r.active_slots || 0)}/${esc(r.max_concurrency || 1)} slots</span>
            <span class="muted mono">${esc(perfBit)}</span>
          </span>`;
      }).join("");

      const eftHtml = g.eftDecisions.length
        ? `<div class="eft-strip">${g.eftDecisions.map(renderEftDecision).join("")}</div>`
        : "";

      const renderInFlightChip = (t) => {
        const est = Number(t.est_dur_s || 0);
        let elapsed = 0;
        if (t.started_at) {
          const ms = Date.parse(t.started_at);
          if (!Number.isNaN(ms)) elapsed = Math.max(0, (Date.now() - ms) / 1000);
        }
        const pct = est > 0 ? Math.min(100, Math.round((elapsed / est) * 100)) : 0;
        return `
          <div class="task-chip clickable queue-task-open" data-sid="${esc(t.session_id)}">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
              <span><b class="mono">${esc(t.id)}</b> <span class="weight-badge ${esc(t.weight || "normal")}">${esc(t.weight || "normal")}</span></span>
              <span class="mono muted">${esc(t.role)} #${esc(t.active_slots || 1)}</span>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:11px;" class="muted mono">
              <span class="q-elapsed-label" data-started="${esc(t.started_at || "")}" data-est="${esc(est)}">${elapsed.toFixed(0)}s / est ${est > 0 ? est.toFixed(0) + "s" : "—"}</span>
              <span>${pct}%</span>
            </div>
            <div class="prog-bar"><div class="prog-fill q-prog-fill" data-started="${esc(t.started_at || "")}" data-est="${esc(est)}" style="width:${pct}%"></div></div>
            <div class="sess-prompt" title="${esc(t.prompt_preview || "")}">${esc(t.prompt_preview || "")}</div>
          </div>`;
      };

      const renderReadyChip = (t, idx) => `
        <div class="task-chip">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <span><span class="muted mono">#${idx + 1}</span> <b class="mono">${esc(t.id)}</b></span>
            <span class="weight-badge ${esc(t.weight || "normal")}">${esc(t.weight || "normal")}</span>
          </div>
          <div class="sess-prompt" title="${esc(t.prompt_preview || "")}">${esc(t.prompt_preview || "")}</div>
        </div>`;

      const renderWaitingChip = (t) => {
        const unmet = Array.isArray(t.unmet_deps) ? t.unmet_deps : (t.depends_on || []);
        return `
          <div class="task-chip">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
              <b class="mono">${esc(t.id)}</b>
              <span class="weight-badge ${esc(t.weight || "normal")}">${esc(t.weight || "normal")}</span>
            </div>
            <div class="muted mono" style="font-size:11px;">needs: ${esc(unmet.join(", "))}</div>
          </div>`;
      };

      const inFlightHtml = g.inFlightByBatch.length ? g.inFlightByBatch.map((batch) => `
        <div class="queue-batch-group">
          <div class="queue-batch-head"><span>${esc(batch.wave_id)}</span><span>${batch.tasks.length}</span></div>
          ${batch.tasks.map(renderInFlightChip).join("")}
        </div>`).join("") : '<div class="muted" style="font-size:12px;">No tasks running</div>';

      let readyOffset = 0;
      const readyHtml = g.readyByBatch.length ? g.readyByBatch.map((batch) => {
        const cards = batch.tasks.map((t) => renderReadyChip(t, readyOffset++)).join("");
        return `
          <div class="queue-batch-group">
            <div class="queue-batch-head"><span>${esc(batch.wave_id)}</span><span>${batch.tasks.length}</span></div>
            ${cards}
          </div>`;
      }).join("") : '<div class="muted" style="font-size:12px;">Queue empty</div>';

      const waitingHtml = g.waitingByBatch.length ? g.waitingByBatch.map((batch) => `
        <div class="queue-batch-group">
          <div class="queue-batch-head"><span>${esc(batch.wave_id)}</span><span>${batch.tasks.length}</span></div>
          ${batch.tasks.map(renderWaitingChip).join("")}
        </div>`).join("") : '<div class="muted" style="font-size:12px;">No blocked tasks</div>';

      const batchBadge = g.waves.length > 1
        ? `<span class="badge muted">${g.waves.length} batches</span>`
        : `<span class="badge muted mono">${esc(g.waves[0].wave_id)}</span>`;
      const rootBadge = g.rootSessionId
        ? `<span class="badge muted">agy: ${esc(g.rootSessionId.length > 16 ? g.rootSessionId.slice(0, 14) + "…" : g.rootSessionId)}</span>`
        : "";

      return `
        <div class="queue-card ${esc(g.status)}">
          <div class="queue-head" data-qgroup="${esc(g.key)}">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span>${collapsed ? "&#9654;" : "&#9660;"}</span>
              <span class="badge ${statusBadgeClass(g.status)}">${esc(g.status)}</span>
              ${ownerHtml}
              ${g.hosts.map((h) => `<span class="badge muted">${esc(h)}</span>`).join("")}
              ${g.projects.map((p) => `<span class="badge muted">${esc(p)}</span>`).join("")}
              ${rootBadge}
              ${batchBadge}
              <span class="muted mono" style="font-size:11.5px;">
                in flight ${esc(g.inFlightCount)} &middot;
                ready ${esc(g.readyCount)} &middot;
                blocked ${esc(g.waitingCount)}
              </span>
            </div>
          </div>
          <div class="queue-body ${collapsed ? "hidden" : ""}">
            ${rolesHtml ? `<div class="queue-roles-strip">${rolesHtml}</div>` : ""}
            ${eftHtml}
            <div class="queue-grid">
              <div class="queue-bucket">
                <div class="queue-bucket-title"><span>In Flight</span><span class="mono">${g.inFlightCount}</span></div>
                ${inFlightHtml}
              </div>
              <div class="queue-bucket">
                <div class="queue-bucket-title"><span>Ready Queue (LPT)</span><span class="mono">${g.readyCount}</span></div>
                ${readyHtml}
              </div>
              <div class="queue-bucket">
                <div class="queue-bucket-title"><span>Waiting on Deps</span><span class="mono">${g.waitingCount}</span></div>
                ${waitingHtml}
              </div>
            </div>
          </div>
        </div>`;
    }).join("");

    listEl.querySelectorAll(".queue-head").forEach((qh) => {
      qh.addEventListener("click", () => {
        const gkey = qh.getAttribute("data-qgroup");
        if (!gkey) return;
        if (state.collapsedActiveQueues.has(gkey)) state.collapsedActiveQueues.delete(gkey);
        else state.collapsedActiveQueues.add(gkey);
        renderWorkQueues(state.overview);
      });
    });

    listEl.querySelectorAll(".queue-orch-link").forEach((ol) => {
      ol.addEventListener("click", (e) => {
        e.stopPropagation();
        const sid = ol.getAttribute("data-sid");
        if (sid) openInspector(sid);
      });
    });

    listEl.querySelectorAll(".queue-task-open").forEach((tc) => {
      tc.addEventListener("click", () => {
        const sid = tc.getAttribute("data-sid");
        if (sid) openInspector(sid);
      });
    });
  }

  function renderEndpoints(ov) {
    const eps = ov.endpoints || {};
    const names = Object.keys(eps).sort();
    el("ep-count").textContent = String(names.length);
    const grid = el("endpoints-grid");
    if (!names.length) {
      grid.innerHTML = '<div class="empty">No endpoints reported or configured yet.</div>';
      return;
    }
    const canWake = Boolean(ov.capabilities && ov.capabilities.can_wake);
    grid.innerHTML = names.map((key) => {
      const ep = eps[key] || {};
      const reachBadge = ep.reachable
        ? '<span class="badge ok"><span class="dot"></span>online</span>'
        : '<span class="badge err"><span class="dot"></span>offline</span>';
      const mutexBadge = ep.mutually_exclusive_models
        ? '<span class="badge warn">mutually exclusive</span>'
        : "";
      const sourceBadge = ep.host_id
        ? `<span class="badge muted">${esc(ep.host_id)}</span>`
        : `<span class="badge muted">${esc(ep.source || ov.mode)}</span>`;
      const running = Array.isArray(ep.running) ? ep.running : [];
      const runningHtml = running.length
        ? running.map((r) => `<span class="model-pill">${esc(r.model || "?")} · ${esc(r.state || "ready")}</span>`).join("")
        : '<span class="muted" style="font-size:12px;">No loaded models reported</span>';
      const wakeBtn = canWake && ep.wake_configured
        ? `<button class="primary wake-btn" data-ep="${esc(ep.name || key)}">Wake</button>`
        : "";
      const reportedBy = ep.sources && ep.sources.length > 1
        ? `<span>sources: ${esc(ep.sources.join(", "))}</span>`
        : "";
      return `
        <div class="ep-card">
          <div class="ep-top">
            <div>
              <div class="ep-name">${esc(ep.name || key)}</div>
              <div class="ep-url">${esc(ep.url || "")}</div>
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              ${reachBadge}
              ${wakeBtn}
            </div>
          </div>
          <div class="ep-meta">
            ${sourceBadge}
            <span class="badge muted">${esc(ep.api || "openai")}</span>
            ${mutexBadge}
            ${ep.total_models != null ? `<span>${ep.total_models} models</span>` : ""}
            ${reportedBy}
          </div>
          ${ep.description ? `<div class="muted" style="font-size:12px;">${esc(ep.description)}</div>` : ""}
          <div class="ep-models">${runningHtml}</div>
          ${ep.error && !ep.reachable ? `<div class="muted" style="font-size:11px;color:var(--red);">${esc(ep.error)}</div>` : ""}
        </div>`;
    }).join("");

    grid.querySelectorAll(".wake-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const epName = btn.getAttribute("data-ep");
        btn.disabled = true;
        btn.textContent = "Waking...";
        try {
          const r = await apiFetch("/api/v1/endpoints/" + encodeURIComponent(epName) + "/wake", { method: "POST" });
          const body = await r.json();
          if (!r.ok || !body.ok) alert("Wake failed: " + (body.message || r.status));
          await fetchOverview(true);
        } catch (err) {
          alert("Wake request failed: " + err);
        } finally {
          btn.disabled = false;
          btn.textContent = "Wake";
        }
      });
    });
  }

  function syncSelectOptions(selectEl, values, allLabel, forcedValue = "") {
    const cur = forcedValue || selectEl.value;
    const items = values.slice();
    if (cur && !items.includes(cur)) items.push(cur);
    const opts = ['<option value="">' + esc(allLabel) + "</option>"]
      .concat(items.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`));
    selectEl.innerHTML = opts.join("");
    selectEl.value = cur && items.includes(cur) ? cur : "";
  }

  function syncParentOptions(selectEl, parents, forcedValue = "") {
    const cur = forcedValue || selectEl.value;
    const list = Array.isArray(parents) ? parents.slice() : [];
    if (cur && !list.some((p) => p.id === cur)) {
      list.push({ id: cur, label: cur, project: "", tool: "agy", child_count: 0, active_count: 0 });
    }
    const opts = ['<option value="">All parent sessions</option>'].concat(
      list.map((p) => {
        const prefix = p.tool === "orchestrate" ? "orch" : "agy";
        const orchBit = p.orchestrator_count ? `${p.orchestrator_count} orch` : "";
        const viaBit = p.root_session_id && p.root_session_id !== p.id ? `via ${p.root_session_id.slice(0, 10)}` : "";
        const meta = [p.project, orchBit, p.child_count ? p.child_count + " sub" : "", p.active_count ? p.active_count + " active" : "", viaBit]
          .filter(Boolean).join(", ");
        const text = meta ? `${prefix}: ${p.label} [${meta}]` : `${prefix}: ${p.label}`;
        return `<option value="${esc(p.id)}">${esc(text)}</option>`;
      })
    );
    selectEl.innerHTML = opts.join("");
    selectEl.value = cur && list.some((p) => p.id === cur) ? cur : "";
  }

  function updateScopeUrlAndSummary() {
    const parts = [];
    if (state.scopeProject) parts.push("project=" + state.scopeProject);
    if (state.scopeParent) parts.push("parent=" + state.scopeParent);
    el("scope-summary").textContent = parts.length ? parts.join(" · ") : "All projects & sessions";
    if (parts.length) el("f-clear-scope").classList.remove("hidden");
    else el("f-clear-scope").classList.add("hidden");

    const url = new URL(window.location.href);
    if (state.scopeProject) url.searchParams.set("project", state.scopeProject);
    else url.searchParams.delete("project");
    if (state.scopeParent) url.searchParams.set("parent_session_id", state.scopeParent);
    else url.searchParams.delete("parent_session_id");
    window.history.replaceState({}, "", url.toString());
  }

  function matchesWorkQueueFilters(q) {
    const host = el("f-host").value;
    if (host && (q.host_id || "") !== host) return false;
    if (state.scopeProject && (q.project || "") !== state.scopeProject) return false;
    if (state.scopeParent && (q.parent_session_id || "") !== state.scopeParent && (q.root_session_id || "") !== state.scopeParent) return false;
    return true;
  }

  function isPlanExecuteSession(s) {
    if (!s || typeof s !== "object") return false;
    if (s.mode === "plan-execute") return true;
    if (s.metrics && typeof s.metrics === "object" && s.metrics.plan_execute) return true;
    if (s.phase === "running:plan" || s.phase === "running:execute") return true;
    if (typeof s.output_preview === "string" && s.output_preview.includes("### Plan-Execute Telemetry")) return true;
    return false;
  }

  function renderPlanExecuteAgentCard(label, agentInfo, isCurrentPhase, isSessionActive, compact) {
    if (!agentInfo || typeof agentInfo !== "object") return "";
    const m = (agentInfo.metrics && typeof agentInfo.metrics === "object") ? agentInfo.metrics : {};
    const passes = Number(agentInfo.passes || 0);
    const activeNow = Boolean(isCurrentPhase && isSessionActive);
    const ctxInfo = formatContextSummary({ context_window: agentInfo.context_window, metrics: m });
    const ctxPart = ctxInfo
      ? (compact
          ? `ctx=${ctxInfo.text}`
          : `<span class="ctx-meter">ctx <span class="mono">${esc(ctxInfo.text)}</span>${ctxInfo.pct != null ? `<span class="ctx-bar-wrap"><span class="ctx-bar-fill ${ctxInfo.cls}" style="width:${Math.min(100, ctxInfo.pct)}%"></span></span>` : ""}${m.peak_context_tokens != null && Number(m.peak_context_tokens) > ctxInfo.ctx ? ` <span class="muted">(peak ${esc(formatCompactNum(m.peak_context_tokens))})</span>` : ""}</span>`)
      : (agentInfo.context_window ? `<span class="muted">limit ${esc(formatCompactNum(agentInfo.context_window))}</span>` : "");
    const cumSubs = [];
    if (m.input_tokens != null) cumSubs.push("in:" + formatCompactNum(m.input_tokens));
    if (m.output_tokens != null) cumSubs.push("out:" + formatCompactNum(m.output_tokens));
    if (m.reasoning_tokens) cumSubs.push("think:" + formatCompactNum(m.reasoning_tokens));
    if (m.cached_tokens) cumSubs.push("cache:" + formatCompactNum(m.cached_tokens));
    const cumText = m.total_tokens != null
      ? `cum=${formatCompactNum(m.total_tokens)}${cumSubs.length ? ` (${cumSubs.join(", ")})` : ""}`
      : "cum=0";
    const turnsText = `turns=${m.turns != null ? m.turns : 0}`;
    const speedText = renderSpeedSummary(m, false);
    return `
      <div class="pe-agent-pill ${activeNow ? "active" : ""}">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
          <span><b>${esc(label)}:</b> <span class="mono">${esc(agentInfo.role || "?")}</span>${activeNow ? ' <span class="badge pe" style="font-size:10px;padding:0 6px;"><span class="dot pulse"></span>active</span>' : ""}</span>
          <span class="muted mono" style="font-size:11px;">${passes ? `${esc(passes)} pass${passes === 1 ? "" : "es"}` : "standby"}</span>
        </div>
        <div class="muted mono" style="font-size:11px;">${esc(agentInfo.endpoint || "")}/${esc(agentInfo.model || "")}${agentInfo.effort ? ` (${esc(agentInfo.effort)})` : ""}</div>
        <div class="mono" style="font-size:11px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <span>${esc(turnsText)}</span>
          ${ctxPart ? (compact ? `<span>${esc(ctxPart)}</span>` : ctxPart) : ""}
          <span>${esc(cumText)}</span>
          ${speedText ? `<span style="color:#7ee787;">${esc(speedText)}</span>` : ""}
        </div>
      </div>`;
  }

  function matchesFilters(sess) {
    const host = el("f-host").value;
    const role = el("f-role").value;
    const backend = el("f-backend").value;
    const status = el("f-status").value;
    const q = el("f-search").value.trim().toLowerCase();
    const pe = (sess.metrics && typeof sess.metrics === "object") ? sess.metrics.plan_execute : null;
    if (host && (sess.host_id || "") !== host) return false;
    if (state.scopeProject && (sess.project || "") !== state.scopeProject) return false;
    if (
      state.scopeParent
      && (sess.parent_session_id || "") !== state.scopeParent
      && (sess.root_session_id || "") !== state.scopeParent
      && sess.session_id !== state.scopeParent
    ) {
      return false;
    }
    if (role) {
      const pePlanner = pe && pe.planner ? pe.planner.role : "";
      const peExec = pe && pe.executor ? pe.executor.role : "";
      if (sess.role !== role && pePlanner !== role && peExec !== role) return false;
    }
    if (backend && sess.backend !== backend) return false;
    if (status && sess.status !== status) return false;
    if (q) {
      const hay = [
        sess.session_id,
        sess.role,
        sess.model,
        sess.prompt_preview,
        sess.cwd,
        sess.host_id,
        sess.task_id,
        sess.project,
        sess.parent_session_id,
        sess.root_session_id,
        isPlanExecuteSession(sess) ? "plan-execute" : "",
        pe && pe.planner ? pe.planner.role : "",
        pe && pe.planner ? pe.planner.model : "",
        pe && pe.executor ? pe.executor.role : "",
        pe && pe.executor ? pe.executor.model : "",
        pe && pe.executor ? pe.executor.endpoint : "",
      ].filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function renderSessionRow(sess, canCancel) {
    const isActive = sess.status === "running" || sess.status === "orphaned_running" || sess.status === "stale";
    const pulse = sess.status === "running" ? "pulse" : "";
    const selected = state.selectedId === sess.session_id ? "selected" : "";
    const isPe = isPlanExecuteSession(sess);
    const pe = (sess.metrics && typeof sess.metrics === "object") ? sess.metrics.plan_execute : null;
    const metricsStr = formatMetrics(sess.metrics, sess);
    const telemetryBadges = renderTelemetryBadges(sess.metrics);
    const cancelBtn = canCancel && (sess.status === "running" || sess.status === "orphaned_running")
      ? `<button class="danger cancel-btn" data-sid="${esc(sess.session_id)}">Cancel</button>`
      : "";
    const titleLabel = sess.task_id ? `${sess.task_id} (${sess.session_id})` : sess.session_id;
    const handoffBadge = pe && Number(pe.handoffs || 0) > 0
      ? `<span class="badge muted" title="Planner <-> Executor handoffs">${esc(pe.handoffs)} handoff${Number(pe.handoffs) === 1 ? "" : "s"}</span>`
      : "";
    const peAgentsHtml = pe
      ? `<div class="pe-agents-strip">${renderPlanExecuteAgentCard("Planner", pe.planner, pe.active_phase === "plan", isActive, true)}${renderPlanExecuteAgentCard("Executor", pe.executor, pe.active_phase === "execute", isActive, true)}</div>`
      : "";
    return `
      <div class="sess-row ${isPe ? "plan-execute" : ""} ${selected}" data-sid="${esc(sess.session_id)}">
        <div class="sess-top">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="badge ${statusBadgeClass(sess.status)}"><span class="dot ${pulse}"></span>${esc(sess.status)}</span>
            ${isPe ? '<span class="badge pe">plan-execute</span>' : ""}
            ${handoffBadge}
            ${isActive && sess.phase !== sess.status ? `<span class="badge muted">${esc(sess.phase)}</span>` : ""}
            ${telemetryBadges}
            <span class="sess-id">${esc(titleLabel)}</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="mono muted duration-cell" data-started="${esc(sess.started_at)}" data-finished="${esc(sess.finished_at || "")}" data-dur="${sess.duration_s ?? ""}">${esc(formatDuration(sess))}</span>
            ${cancelBtn}
          </div>
        </div>
        <div class="sess-sub">
          ${sess.host_id ? `<span>host: <b>${esc(sess.host_id)}</b></span>` : ""}
          ${sess.project ? `<span>project: <b>${esc(sess.project)}</b></span>` : ""}
          ${sess.parent_session_id ? `<span>parent: <span class="mono">${esc(sess.parent_session_id)}</span></span>` : ""}
          ${sess.root_session_id && sess.root_session_id !== sess.parent_session_id ? `<span>agy: <span class="mono">${esc(sess.root_session_id)}</span></span>` : ""}
          ${pe ? "" : `<span>role: <b>${esc(sess.role)}</b> (${esc(sess.mode)})</span><span>model: <span class="mono">${esc(sess.endpoint)}/${esc(sess.model)}</span></span>`}
          <span>backend: <b>${esc(sess.backend)}</b></span>
          <span>via: ${esc(sess.tool)}</span>
          ${renderSpeedSummary(sess.metrics, true)}
          ${metricsStr ? `<span class="mono">${esc(metricsStr)}</span>` : ""}
        </div>
        ${peAgentsHtml}
        <div class="sess-prompt" title="${esc(sess.prompt_preview || "")}">${esc(sess.prompt_preview || "")}</div>
      </div>`;
  }

  function renderFlatOrWaveGroup(sessions, canCancel) {
    if (!sessions.length) return "";
    const items = [];
    const waves = new Map();
    for (const s of sessions) {
      if (s.wave_id) {
        if (!waves.has(s.wave_id)) {
          const grp = { type: "wave", wave_id: s.wave_id, tasks: [] };
          waves.set(s.wave_id, grp);
          items.push(grp);
        }
        waves.get(s.wave_id).tasks.push(s);
      } else {
        items.push({ type: "single", session: s });
      }
    }

    return items.map((item) => {
      if (item.type === "single") return renderSessionRow(item.session, canCancel);
      const tasks = item.tasks;
      const runningN = tasks.filter((t) => t.status === "running" || t.status === "orphaned_running").length;
      const okN = tasks.filter((t) => t.status === "completed").length;
      const failN = tasks.filter((t) => t.status === "failed" || t.status === "timed_out" || t.status === "orphaned").length;
      const waveBadge = runningN > 0
        ? `<span class="badge run"><span class="dot pulse"></span>${runningN} running</span>`
        : (failN > 0 ? `<span class="badge err">${okN}/${tasks.length} ok</span>` : `<span class="badge ok">${okN}/${tasks.length} ok</span>`);
      const collapsed = state.collapsedWaves.has(item.wave_id);
      const sample = tasks[0];
      return `
        <div class="wave-box">
          <div class="wave-head" data-wave="${esc(item.wave_id)}">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span>${collapsed ? "▶" : "▼"}</span>
              ${waveBadge}
              <span class="mono" style="font-weight:600;font-size:12px;">${esc(item.wave_id)}</span>
              <span class="muted" style="font-size:12px;">${tasks.length} tasks · ${esc(sample.role)} · ${esc(sample.host_id || "")}</span>
            </div>
          </div>
          <div class="wave-tasks ${collapsed ? "hidden" : ""}">
            ${tasks.map((t) => renderSessionRow(t, canCancel)).join("")}
          </div>
        </div>`;
    }).join("");
  }

  function _renderTopItems(sessions, canCancel, childrenByParent) {
    if (!sessions.length) return "";
    const topItems = [];
    const waves = new Map();
    for (const s of sessions) {
      const children = childrenByParent.get(s.session_id) || [];
      if ((!isPlanExecuteSession(s) && s.tool === "orchestrate") || children.length > 0) {
        topItems.push({ type: "orch", session: s, children });
      } else if (s.wave_id) {
        if (!waves.has(s.wave_id)) {
          const grp = { type: "wave", wave_id: s.wave_id, tasks: [] };
          waves.set(s.wave_id, grp);
          topItems.push(grp);
        }
        waves.get(s.wave_id).tasks.push(s);
      } else {
        topItems.push({ type: "single", session: s });
      }
    }

    return topItems.map((item) => {
      if (item.type === "orch") {
        const children = item.children;
        const collapsed = state.collapsedOrchs.has(item.session.session_id);
        const childRunning = children.filter((c) => c.status === "running" || c.status === "orphaned_running").length;
        const childLabel = children.length
          ? `${children.length} child session${children.length === 1 ? "" : "s"}${childRunning ? ` (${childRunning} running)` : ""}`
          : "No child workers dispatched yet";
        return `
          <div class="orch-box">
            <div class="orch-parent">${renderSessionRow(item.session, canCancel)}</div>
            <div class="orch-bar" data-orch="${esc(item.session.session_id)}">
              <span>${collapsed ? "▶" : "▼"} Orchestrator Tree · ${esc(childLabel)}</span>
            </div>
            <div class="orch-children ${collapsed ? "hidden" : ""}">
              ${children.length ? renderFlatOrWaveGroup(children, canCancel) : '<div class="muted" style="font-size:12px;padding:4px 0;">Waiting for child tasks...</div>'}
            </div>
          </div>`;
      }
      if (item.type === "single") return renderSessionRow(item.session, canCancel);
      return renderFlatOrWaveGroup(item.tasks, canCancel);
    }).join("");
  }

  function renderSessionGroup(sessions, canCancel, childrenByParent, visibleById, sectionKey) {
    if (!sessions.length) return "";
    const blocks = [];
    const callerGroups = new Map();
    for (const s of sessions) {
      const candidateRoot = s.root_session_id && !visibleById.has(s.root_session_id) ? s.root_session_id : "";
      const candidateParent = s.parent_session_id && !visibleById.has(s.parent_session_id) ? s.parent_session_id : "";
      const callerId = candidateRoot || candidateParent;
      if (callerId) {
        if (!callerGroups.has(callerId)) {
          const grp = { type: "agent", caller_id: callerId, project: s.project || "", items: [] };
          callerGroups.set(callerId, grp);
          blocks.push(grp);
        }
        callerGroups.get(callerId).items.push(s);
      } else {
        blocks.push({ type: "direct", session: s });
      }
    }

    const parts = [];
    let directBatch = [];
    const flushDirect = () => {
      if (directBatch.length) {
        parts.push(_renderTopItems(directBatch, canCancel, childrenByParent));
        directBatch = [];
      }
    };

    for (const blk of blocks) {
      if (blk.type === "direct") {
        directBatch.push(blk.session);
        continue;
      }
      flushDirect();
      const cid = blk.caller_id;
      const key = `${sectionKey}:${cid}`;
      const collapsed = state.collapsedAgents.has(key);
      let orchCount = 0;
      let peCount = 0;
      let workerCount = 0;
      for (const s of blk.items) {
        const kids = childrenByParent.get(s.session_id) || [];
        if (isPlanExecuteSession(s) && kids.length === 0) {
          peCount += 1;
        } else if (s.tool === "orchestrate" || kids.length > 0) {
          orchCount += 1;
          workerCount += kids.length;
        } else {
          workerCount += 1;
        }
      }
      const countsLabel = [
        orchCount ? `${orchCount} orchestrator${orchCount === 1 ? "" : "s"}` : "",
        peCount ? `${peCount} plan-execute` : "",
        workerCount ? `${workerCount} worker${workerCount === 1 ? "" : "s"}` : "",
      ].filter(Boolean).join(", ");
      const scopeActive = state.scopeParent === cid;
      parts.push(`
        <div class="agent-box">
          <div class="agent-head" data-agent="${esc(key)}">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span>${collapsed ? "&#9654;" : "&#9660;"}</span>
              <span class="badge run">Agy / Caller Session</span>
              <span class="mono" style="font-weight:600;color:var(--cyan);">${esc(cid)}</span>
              ${blk.project ? `<span class="badge muted">${esc(blk.project)}</span>` : ""}
              ${countsLabel ? `<span class="muted mono">${esc(countsLabel)}</span>` : ""}
            </div>
            <button class="scope-parent-btn ${scopeActive ? "primary" : ""}" data-scope-parent="${esc(cid)}" type="button">${scopeActive ? "Scoped" : "Scope"}</button>
          </div>
          <div class="agent-children ${collapsed ? "hidden" : ""}">
            ${_renderTopItems(blk.items, canCancel, childrenByParent)}
          </div>
        </div>`);
    }
    flushDirect();
    return parts.join("");
  }

  function bindSessionListHandlers(container) {
    container.querySelectorAll(".agent-head").forEach((ah) => {
      ah.addEventListener("click", () => {
        const key = ah.getAttribute("data-agent");
        if (state.collapsedAgents.has(key)) state.collapsedAgents.delete(key);
        else state.collapsedAgents.add(key);
        renderSessions(state.overview);
      });
    });
    container.querySelectorAll(".scope-parent-btn").forEach((sb) => {
      sb.addEventListener("click", (e) => {
        e.stopPropagation();
        const pid = sb.getAttribute("data-scope-parent") || "";
        state.scopeParent = state.scopeParent === pid ? "" : pid;
        el("f-parent").value = state.scopeParent;
        updateScopeUrlAndSummary();
        renderWorkQueues(state.overview);
        renderSessions(state.overview);
      });
    });
    container.querySelectorAll(".orch-bar").forEach((ob) => {
      ob.addEventListener("click", () => {
        const oid = ob.getAttribute("data-orch");
        if (state.collapsedOrchs.has(oid)) state.collapsedOrchs.delete(oid);
        else state.collapsedOrchs.add(oid);
        renderSessions(state.overview);
      });
    });
    container.querySelectorAll(".wave-head").forEach((wh) => {
      wh.addEventListener("click", () => {
        const wid = wh.getAttribute("data-wave");
        if (state.collapsedWaves.has(wid)) state.collapsedWaves.delete(wid);
        else state.collapsedWaves.add(wid);
        renderSessions(state.overview);
      });
    });
    container.querySelectorAll(".sess-row").forEach((row) => {
      row.addEventListener("click", () => openInspector(row.getAttribute("data-sid")));
    });
    container.querySelectorAll(".cancel-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        await cancelSession(btn.getAttribute("data-sid"), btn);
      });
    });
  }

  function renderSessions(ov) {
    if (!ov) return;
    const sessSnap = ov.sessions || {};
    const activeAll = (sessSnap.active || []).filter(matchesFilters);
    const recentAll = (sessSnap.recent || []).filter(matchesFilters);
    const canCancel = Boolean(ov.capabilities && ov.capabilities.can_cancel);

    const visibleById = new Map();
    for (const s of activeAll) visibleById.set(s.session_id, s);
    for (const s of recentAll) visibleById.set(s.session_id, s);

    const childrenByParent = new Map();
    const nestedIds = new Set();
    for (const s of [...activeAll, ...recentAll]) {
      if (s.parent_session_id && visibleById.has(s.parent_session_id)) {
        if (!childrenByParent.has(s.parent_session_id)) {
          childrenByParent.set(s.parent_session_id, []);
        }
        childrenByParent.get(s.parent_session_id).push(s);
        nestedIds.add(s.session_id);
      }
    }

    const activeTop = activeAll.filter((s) => !nestedIds.has(s.session_id));
    const recentTop = recentAll.filter((s) => !nestedIds.has(s.session_id));

    el("active-count").textContent = String(activeAll.length);
    el("recent-count").textContent = String(recentAll.length);
    el("summary-counts").textContent = `${(sessSnap.active || []).length} active · ${(sessSnap.recent || []).length} recent`;

    const activeEl = el("active-list");
    const recentEl = el("recent-list");
    activeEl.innerHTML = activeTop.length ? renderSessionGroup(activeTop, canCancel, childrenByParent, visibleById, "active") : '<div class="empty">No matching active sessions.</div>';
    recentEl.innerHTML = recentTop.length ? renderSessionGroup(recentTop, canCancel, childrenByParent, visibleById, "recent") : '<div class="empty">No matching finished sessions.</div>';

    bindSessionListHandlers(activeEl);
    bindSessionListHandlers(recentEl);
  }

  function renderOverview(ov) {
    state.overview = ov;
    const modeBadge = el("mode-badge");
    modeBadge.textContent = ov.mode === "hub" ? "HUB (read-only)" : "LOCAL (" + (ov.host_id || "host") + ")";
    modeBadge.className = "badge " + (ov.mode === "hub" ? "warn" : "run");

    syncSelectOptions(el("f-host"), ov.hosts || [], "All hosts");
    syncSelectOptions(el("f-role"), ov.roles || [], "All roles");
    syncSelectOptions(el("f-project"), ov.projects || [], "All projects", state.scopeProject);
    syncParentOptions(el("f-parent"), ov.parent_sessions || [], state.scopeParent);
    updateScopeUrlAndSummary();

    const benchBtn = el("benchmark-btn");
    const benchCancelBtn = el("benchmark-cancel-btn");
    const benchStatus = el("benchmark-status");
    const benchProg = el("benchmark-progress-label");
    const canBench = Boolean(ov.capabilities && ov.capabilities.can_benchmark);
    const benchRunning = Boolean(ov.benchmark_running);
    const benchCancelling = Boolean(ov.benchmark_cancelling);
    if (canBench) {
      benchBtn.classList.remove("hidden");
      benchBtn.disabled = benchRunning;
      benchBtn.textContent = benchCancelling ? "Cancelling..." : (benchRunning ? "Benchmarking..." : "Benchmark Roles");
      if (benchRunning) {
        benchCancelBtn.classList.remove("hidden");
        benchCancelBtn.disabled = benchCancelling;
        benchCancelBtn.textContent = benchCancelling ? "Cancelling..." : "Cancel Benchmark";
      } else {
        benchCancelBtn.classList.add("hidden");
        benchCancelBtn.disabled = false;
        benchCancelBtn.textContent = "Cancel Benchmark";
      }
    } else {
      benchBtn.classList.add("hidden");
      benchCancelBtn.classList.add("hidden");
      el("bench-config-panel").classList.add("hidden");
    }
    if (benchRunning && ov.benchmark_progress) {
      const bp = ov.benchmark_progress;
      const done = Number(bp.completed_steps || 0);
      const tot = Number(bp.total_steps || 0);
      const ctxLbl = bp.current_context_tokens != null
        ? formatCtxTokenCount(bp.current_context_tokens)
        : "";
      const roleBit = bp.current_role ? ` · ${bp.current_role}` : "";
      const slotBit = bp.current_slots ? ` ${bp.current_slots}×` : "";
      const ctxBit = ctxLbl ? ` @ ${ctxLbl}` : "";
      benchProg.classList.remove("hidden");
      benchProg.textContent = tot > 0 ? `${done}/${tot}${roleBit}${ctxBit}${slotBit}` : "preparing...";
    } else {
      benchProg.classList.add("hidden");
      benchProg.textContent = "";
    }
    if (ov.last_benchmark) {
      const lb = ov.last_benchmark;
      benchStatus.classList.remove("hidden");
      if (lb.cancelled) {
        benchStatus.className = "badge warn";
        benchStatus.textContent = `bench cancelled (${lb.succeeded || 0}/${lb.total || 0})`;
      } else if (lb.ok) {
        benchStatus.className = "badge ok";
        benchStatus.textContent = `bench ${lb.succeeded}/${lb.total} ok (${lb.duration_s}s)`;
      } else {
        benchStatus.className = "badge err";
        benchStatus.textContent = lb.error ? "bench failed" : `bench 0/${lb.total || 0}`;
      }
    } else {
      benchStatus.classList.add("hidden");
    }

    syncBenchmarkRoleChecks(ov);
    renderEndpoints(ov);
    renderWorkerRoles(ov);
    renderBenchmarkMatrix(ov);
    renderWorkQueues(ov);
    renderSessions(ov);
  }

  function syncBenchmarkRoleChecks(ov) {
    const wrap = el("bench-roles-checks");
    if (!wrap) return;
    const roleNames = Array.isArray(ov && ov.worker_roles)
      ? ov.worker_roles.filter((r) => r.configured !== false).map((r) => r.role)
      : [];
    const key = roleNames.join(",");
    if (key === state.benchRolesKey) return;
    const firstLoad = state.benchSelectedRoles === null;
    if (firstLoad) state.benchSelectedRoles = new Set(roleNames);
    else {
      for (const name of roleNames) {
        if (!state.benchRolesKey.split(",").includes(name)) state.benchSelectedRoles.add(name);
      }
    }
    state.benchRolesKey = key;
    if (!roleNames.length) {
      wrap.innerHTML = '<span class="muted">No configured roles</span>';
      return;
    }
    wrap.innerHTML = roleNames.map((name) => {
      const checked = state.benchSelectedRoles.has(name) ? "checked" : "";
      return `<label><input type="checkbox" class="bench-role-cb" value="${esc(name)}" ${checked}> <span class="mono">${esc(name)}</span></label>`;
    }).join("");
    wrap.querySelectorAll(".bench-role-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        const val = cb.value;
        if (cb.checked) state.benchSelectedRoles.add(val);
        else state.benchSelectedRoles.delete(val);
      });
    });
  }

  function formatCtxTokenCount(tok) {
    const n = Number(tok);
    if (Number.isNaN(n) || n <= 0) return "short";
    if (n >= 1048576 && n % 1048576 === 0) return (n / 1048576) + "M";
    if (n >= 1024 && n <= 0x40000000 && (n & (n - 1)) === 0) return (n / 1024) + "k";
    if (n >= 1000000) return (n / 1000000).toFixed(2).replace(/\.?0+$/, "") + "M";
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.?0+$/, "") + "k";
    return String(Math.round(n));
  }

  function parseCtxTokenStr(raw) {
    let s = String(raw || "").trim().toLowerCase();
    if (!s) return NaN;
    let mult = 1;
    if (s.endsWith("k")) {
      mult = 1024;
      s = s.slice(0, -1).trim();
    } else if (s.endsWith("m")) {
      mult = 1048576;
      s = s.slice(0, -1).trim();
    }
    const n = Number(s);
    if (Number.isNaN(n) || n < 0) return NaN;
    return Math.round(n * mult);
  }

  function formatBenchContextLabel(pt) {
    if (!pt || pt.target_context_tokens == null) return "short";
    const base = formatCtxTokenCount(pt.target_context_tokens);
    if (pt.prompt_tokens != null && Number(pt.prompt_tokens) > 0) {
      return `${base} (${formatCompactNum(pt.prompt_tokens)}p)`;
    }
    return base;
  }

  function renderBenchmarkMatrix(ov) {
    const btn = el("benchmark-results-btn");
    const modal = el("bench-results-modal");
    const wrap = el("bench-results-wrap");
    const metaEl = el("bench-modal-meta");
    const countEl = el("bench-res-count");
    if (!wrap) return;

    const runningPts = (ov && ov.benchmark_running && ov.benchmark_progress && Array.isArray(ov.benchmark_progress.points))
      ? ov.benchmark_progress.points
      : [];
    let rows = [];
    let metaCls = "muted";
    let metaText = "";
    if (runningPts.length) {
      rows = runningPts;
      metaCls = "run";
      metaText = `live (${runningPts.length} pts)`;
    } else if (ov && ov.last_benchmark && Array.isArray(ov.last_benchmark.results)) {
      const lb = ov.last_benchmark;
      for (const r of lb.results) {
        if (Array.isArray(r.context_curve) && r.context_curve.length) {
          for (const pt of r.context_curve) rows.push(pt);
        } else {
          rows.push({
            role: r.role,
            target_context_tokens: 0,
            slots: 1,
            prefill_tok_s: r.measured_prefill_tok_s ?? null,
            ttft_s: r.measured_ttft_s ?? null,
            per_slot_tok_s: r.measured_tok_s ?? null,
            aggregate_tok_s: r.measured_tok_s ?? null,
            ok: Boolean(r.ok),
            cancelled: Boolean(r.cancelled),
            error: r.error,
          });
        }
      }
      metaCls = lb.cancelled ? "warn" : (lb.ok ? "ok" : "err");
      metaText = lb.cancelled ? "cancelled" : (lb.ok ? `${lb.duration_s}s` : "failed");
    } else if (ov && Array.isArray(ov.persisted_benchmarks) && ov.persisted_benchmarks.length) {
      rows = ov.persisted_benchmarks;
      metaCls = "muted";
      metaText = `saved baseline (${rows.length} pts)`;
    }

    if (btn) {
      if (rows.length) {
        btn.classList.remove("hidden");
        btn.textContent = runningPts.length ? `Live Results (${rows.length})` : `Benchmark Results (${rows.length})`;
      } else {
        btn.classList.add("hidden");
      }
    }

    const roleSel = el("bench-res-role");
    const ctxSel = el("bench-res-ctx");
    const slotSel = el("bench-res-slots");
    if (roleSel && ctxSel && slotSel) {
      const roles = Array.from(new Set(rows.map((r) => String(r.role || "")).filter(Boolean))).sort();
      syncSelectOptions(roleSel, roles, "All roles");

      const ctxVals = Array.from(new Set(rows.map((r) => Number(r.target_context_tokens || 0)))).sort((a, b) => a - b);
      const curCtx = ctxSel.value;
      ctxSel.innerHTML = ['<option value="">All contexts</option>'].concat(
        ctxVals.map((c) => {
          const lbl = c <= 0 ? "short (0)" : formatCtxTokenCount(c);
          return `<option value="${esc(String(c))}">${esc(lbl)}</option>`;
        })
      ).join("");
      if (curCtx && ctxVals.some((c) => String(c) === curCtx)) ctxSel.value = curCtx;

      const slotVals = Array.from(new Set(rows.map((r) => Number(r.slots || 1)))).sort((a, b) => a - b);
      const curSlot = slotSel.value;
      slotSel.innerHTML = ['<option value="">All slots</option>'].concat(
        slotVals.map((k) => `<option value="${esc(String(k))}">${esc(String(k))}&times;</option>`)
      ).join("");
      if (curSlot && slotVals.some((k) => String(k) === curSlot)) slotSel.value = curSlot;
    }

    if (!modal || modal.classList.contains("hidden")) {
      return;
    }

    if (metaEl) {
      metaEl.className = "badge " + metaCls;
      metaEl.textContent = metaText || `${rows.length} pts`;
    }

    const roleFilter = roleSel ? roleSel.value : "";
    const ctxFilter = ctxSel ? ctxSel.value : "";
    const slotFilter = slotSel ? slotSel.value : "";
    const q = el("bench-res-search") ? el("bench-res-search").value.trim().toLowerCase() : "";

    const filtered = rows.filter((pt) => {
      if (roleFilter && String(pt.role || "") !== roleFilter) return false;
      if (ctxFilter !== "" && String(Number(pt.target_context_tokens || 0)) !== ctxFilter) return false;
      if (slotFilter !== "" && String(Number(pt.slots || 1)) !== slotFilter) return false;
      if (q) {
        const hay = `${pt.role || ""} ${pt.model || ""} ${pt.endpoint || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (countEl) countEl.textContent = `${filtered.length} / ${rows.length} rows`;

    const prevTop = wrap.scrollTop;
    if (!filtered.length) {
      wrap.innerHTML = '<div class="empty">No matching benchmark rows.</div>';
      wrap.scrollTop = prevTop;
      return;
    }

    const trHtml = filtered.map((pt) => {
      const pf = pt.prefill_tok_s != null ? `${formatTokRate(pt.prefill_tok_s)}` : "—";
      const tt = pt.ttft_s != null ? `${Number(pt.ttft_s).toFixed(2)}s` : "—";
      const dec = pt.per_slot_tok_s != null ? `${formatTokRate(pt.per_slot_tok_s)}` : "—";
      const agg = (pt.aggregate_tok_s != null && Number(pt.slots || 1) > 1) ? `${formatTokRate(pt.aggregate_tok_s)}` : dec;
      let statusCell = '<span class="badge ok">ok</span>';
      if (pt.skipped) {
        statusCell = `<span class="badge warn" title="${esc(pt.skip_reason || "")}">skipped</span>`;
      } else if (pt.cancelled) {
        statusCell = `<span class="badge warn">cancelled</span>`;
      } else if (pt.ok === false) {
        statusCell = `<span class="badge err" title="${esc(pt.error || "")}">${esc((pt.error || "failed").slice(0, 32))}</span>`;
      }
      return `
        <tr>
          <td class="mono"><b>${esc(pt.role || "?")}</b></td>
          <td class="mono">${esc(formatBenchContextLabel(pt))}</td>
          <td class="mono">${esc(pt.slots || 1)}&times;</td>
          <td class="mono">${esc(pf)}</td>
          <td class="mono">${esc(tt)}</td>
          <td class="mono" style="color:#7ee787;">${esc(dec)}</td>
          <td class="mono">${esc(agg)}</td>
          <td>${statusCell}</td>
        </tr>`;
    }).join("");
    wrap.innerHTML = `
      <table class="roles-table">
        <thead>
          <tr>
            <th>Role</th>
            <th>Context</th>
            <th>Slots</th>
            <th>Prefill</th>
            <th>TTFT</th>
            <th>Decode / Slot</th>
            <th>Total Agg</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>${trHtml}</tbody>
      </table>`;
    wrap.scrollTop = prevTop;
  }

  function openBenchmarkResultsModal() {
    const modal = el("bench-results-modal");
    if (!modal) return;
    modal.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    renderBenchmarkMatrix(state.overview);
  }

  function closeBenchmarkResultsModal() {
    const modal = el("bench-results-modal");
    if (!modal) return;
    modal.classList.add("hidden");
    document.body.style.overflow = "";
  }

  function applyBenchmarkPreset(name) {
    const map = {
      quick: { ctx: [0], custom: "", maxTokens: 256, samples: 1, timeout: 180, conc: true },
      coding: { ctx: [0, 8192, 32768], custom: "", maxTokens: 384, samples: 1, timeout: 240, conc: true },
      long: { ctx: [0, 8192, 32768, 65536], custom: "", maxTokens: 384, samples: 1, timeout: 360, conc: true },
    };
    const p = map[name];
    if (!p) return;
    document.querySelectorAll(".bench-ctx-cb").forEach((cb) => {
      cb.checked = p.ctx.includes(Number(cb.value));
    });
    el("bench-ctx-custom").value = p.custom;
    el("bench-max-tokens").value = String(p.maxTokens);
    el("bench-samples").value = String(p.samples);
    el("bench-timeout").value = String(p.timeout);
    el("bench-concurrency").checked = p.conc;
  }

  function collectBenchmarkOptions() {
    const ctxSet = [];
    document.querySelectorAll(".bench-ctx-cb:checked").forEach((cb) => {
      const v = Number(cb.value);
      if (!Number.isNaN(v) && !ctxSet.includes(v)) ctxSet.push(v);
    });
    const customRaw = (el("bench-ctx-custom").value || "").trim();
    if (customRaw) {
      for (const tok of customRaw.split(",")) {
        const s = tok.trim();
        if (!s) continue;
        const n = parseCtxTokenStr(s);
        if (!Number.isNaN(n) && n >= 0 && !ctxSet.includes(n)) {
          ctxSet.push(n);
        }
      }
    }
    const roleChecks = Array.from(document.querySelectorAll(".bench-role-cb"));
    const selectedRoles = roleChecks.filter((cb) => cb.checked).map((cb) => cb.value);
    const allRoleCount = roleChecks.length;
    const payload = {
      mode: el("bench-mode").value || "api",
      samples: Math.max(1, Math.min(5, Number(el("bench-samples").value) || 1)),
      max_tokens: Math.max(64, Math.min(2048, Number(el("bench-max-tokens").value) || 384)),
      baseline_task_tokens: 4000,
      test_concurrency: Boolean(el("bench-concurrency").checked),
      seed_store: Boolean(el("bench-seed").checked),
      wake: Boolean(el("bench-wake").checked),
      cache_bust: Boolean(el("bench-cache-bust").checked),
      timeout_seconds: Math.max(30, Number(el("bench-timeout").value) || 240),
      context_sizes: ctxSet.length ? ctxSet : [0],
    };
    if (allRoleCount > 0 && selectedRoles.length > 0 && selectedRoles.length < allRoleCount) {
      payload.roles = selectedRoles;
    }
    return { payload, emptyRoles: allRoleCount > 0 && selectedRoles.length === 0 };
  }

  async function triggerBenchmark() {
    const { payload, emptyRoles } = collectBenchmarkOptions();
    if (emptyRoles) {
      alert("Select at least one role to benchmark.");
      return;
    }
    el("bench-config-panel").classList.add("hidden");
    const btn = el("benchmark-btn");
    const cancelBtn = el("benchmark-cancel-btn");
    btn.disabled = true;
    btn.textContent = "Benchmarking...";
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
    cancelBtn.textContent = "Cancel Benchmark";
    try {
      const r = await apiFetch("/api/v1/benchmark", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const body = await r.json();
      if (!r.ok && r.status !== 409) {
        cancelBtn.classList.add("hidden");
        btn.disabled = false;
        btn.textContent = "Benchmark Roles";
        alert("Benchmark failed: " + (body.error || r.status));
      }
      await fetchOverview(false);
    } catch (err) {
      cancelBtn.classList.add("hidden");
      btn.disabled = false;
      btn.textContent = "Benchmark Roles";
      alert("Benchmark error: " + err);
    }
  }

  async function cancelBenchmark() {
    const cancelBtn = el("benchmark-cancel-btn");
    cancelBtn.disabled = true;
    cancelBtn.textContent = "Cancelling...";
    try {
      const r = await apiFetch("/api/v1/benchmark/cancel", { method: "POST" });
      const body = await r.json();
      if (!r.ok && r.status !== 409) {
        alert("Cancel benchmark failed: " + (body.error || r.status));
      }
      await fetchOverview(false);
    } catch (err) {
      alert("Cancel benchmark error: " + err);
    }
  }

  async function cancelSession(sid, btn) {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Cancelling...";
    }
    try {
      const r = await apiFetch("/api/v1/sessions/" + encodeURIComponent(sid) + "/cancel", { method: "POST" });
      const body = await r.json();
      if (!r.ok || !body.ok) alert("Cancel failed: " + (body.message || body.error || r.status));
      await fetchOverview(false);
    } catch (err) {
      alert("Cancel error: " + err);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Cancel Worker";
      }
    }
  }

  function renderInspectorHeader() {
    const s = state.sessionDetail;
    if (!s) return;

    let evErrors = 0;
    let evDenied = 0;
    let evCompactions = 0;
    for (const ev of state.events || []) {
      const p = ev.payload || {};
      if (ev.event_type === "tool_result") {
        if (p.is_denied) {
          evDenied += 1;
          evErrors += 1;
        } else if (p.is_error) {
          evErrors += 1;
        }
      } else if (ev.event_type === "compaction") {
        evCompactions += 1;
      }
    }
    const rawM = (s.metrics && typeof s.metrics === "object") ? s.metrics : {};
    const m = {
      ...rawM,
      tool_errors: Math.max(Number(rawM.tool_errors || 0), evErrors),
      tool_denied: Math.max(Number(rawM.tool_denied || 0), evDenied),
      compactions: Math.max(Number(rawM.compactions || 0), evCompactions),
    };

    const badge = el("insp-status-badge");
    badge.textContent = s.status + (s.phase && s.phase !== s.status ? " / " + s.phase : "");
    badge.className = "badge " + statusBadgeClass(s.status);
    el("insp-metrics").textContent = formatMetrics(m, s) || "";

    const canCancel = Boolean(state.overview && state.overview.capabilities && state.overview.capabilities.can_cancel);
    const cancelBtn = el("insp-cancel-btn");
    if (canCancel && (s.status === "running" || s.status === "orphaned_running")) {
      cancelBtn.classList.remove("hidden");
    } else {
      cancelBtn.classList.add("hidden");
    }

    const pe = (m.plan_execute && typeof m.plan_execute === "object") ? m.plan_execute : null;
    const isPe = isPlanExecuteSession(s);
    const isSessActive = s.status === "running" || s.status === "orphaned_running" || s.status === "stale";
    const turnsVal = m.turns != null ? String(m.turns) : "0";
    const turnsStr = s.max_steps != null ? `${turnsVal} / ${s.max_steps}` : (m.turns != null ? turnsVal : "—");
    const ctxInfo = formatContextSummary({ ...s, metrics: m });
    const ctxHtml = ctxInfo
      ? `<span class="ctx-meter"><b>${pe ? "Active Context" : "Context"}:</b> <span class="mono">${esc(ctxInfo.text)}</span>${ctxInfo.pct != null ? `<span class="ctx-bar-wrap"><span class="ctx-bar-fill ${ctxInfo.cls}" style="width:${Math.min(100, ctxInfo.pct)}%"></span></span>` : ""}${m.peak_context_tokens != null && Number(m.peak_context_tokens) > ctxInfo.ctx ? ` <span class="muted">(peak ${esc(formatCompactNum(m.peak_context_tokens))})</span>` : ""}</span>`
      : (s.context_window != null ? `<span><b>Context Limit:</b> <span class="mono">${esc(formatCompactNum(s.context_window))}</span></span>` : "");
    const cumParts = [];
    if (m.input_tokens != null) cumParts.push("in:" + formatCompactNum(m.input_tokens));
    if (m.output_tokens != null) cumParts.push("out:" + formatCompactNum(m.output_tokens));
    if (m.reasoning_tokens) cumParts.push("think:" + formatCompactNum(m.reasoning_tokens));
    if (m.cached_tokens) cumParts.push("cache:" + formatCompactNum(m.cached_tokens));
    const cumHtml = m.total_tokens != null
      ? `<span><b>Cumulative Tokens:</b> <span class="mono">${esc(formatCompactNum(m.total_tokens))}${cumParts.length ? ` (${esc(cumParts.join(", "))})` : ""}</span></span>`
      : "";
    const healthBadges = renderTelemetryBadges(m);
    const handoffLabel = pe
      ? `${pe.handoffs || 0}${Number(pe.max_handoffs || 0) > 0 ? "/" + pe.max_handoffs : " (unlimited)"}`
      : "";
    const peGridHtml = pe
      ? `<div class="pe-insp-grid">${renderPlanExecuteAgentCard("Planner", pe.planner, pe.active_phase === "plan", isSessActive, false)}${renderPlanExecuteAgentCard("Executor", pe.executor, pe.active_phase === "execute", isSessActive, false)}</div>`
      : "";

    el("insp-meta").innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;">
        <span><b>ID:</b> <span class="mono">${esc(s.session_id)}</span></span>
        ${isPe ? '<span class="badge pe">Plan-Execute</span>' : ""}
        ${pe ? `<span><b>Handoffs:</b> <span class="mono">${esc(handoffLabel)}</span></span>` : ""}
        ${pe && pe.opencode_session_id ? `<span><b>OpenCode Session:</b> <span class="mono">${esc(pe.opencode_session_id)}</span></span>` : ""}
        ${s.host_id ? `<span><b>Host:</b> ${esc(s.host_id)}</span>` : ""}
        ${s.project ? `<span><b>Project:</b> ${esc(s.project)}</span>` : ""}
        ${s.parent_session_id ? `<span><b>Parent:</b> <span class="mono">${esc(s.parent_session_id)}</span></span>` : ""}
        ${s.root_session_id && s.root_session_id !== s.parent_session_id ? `<span><b>Agy / Root:</b> <span class="mono">${esc(s.root_session_id)}</span></span>` : ""}
        ${pe ? "" : `<span><b>Role:</b> ${esc(s.role)} (${esc(s.mode)})</span><span><b>Model:</b> <span class="mono">${esc(s.endpoint)}/${esc(s.model)}</span></span>`}
        <span><b>Backend:</b> ${esc(s.backend)} (${esc(s.effort)})</span>
        <span><b>Duration:</b> ${esc(formatDuration(s))}</span>
      </div>
      ${peGridHtml}
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:12px;">
        <span><b>Turns:</b> <span class="mono">${esc(turnsStr)}</span></span>
        <span><b>Tools:</b> <span class="mono">${esc(m.tool_calls != null ? m.tool_calls : 0)}</span></span>
        ${renderSpeedSummary(m, true)}
        ${ctxHtml}
        ${cumHtml}
        ${healthBadges}
      </div>
      <div class="muted"><b>CWD:</b> <span class="mono">${esc(s.cwd)}</span></div>
      <div><b>Prompt:</b> ${esc(s.prompt_preview || "")}</div>
      ${s.events_truncated ? '<div class="badge warn">Rolling transcript cap reached; older events trimmed (showing latest live stream).</div>' : ""}`;
  }

  function renderTranscript() {
    const container = el("transcript");
    const prevScrollTop = container.scrollTop;
    const showThinking = el("insp-show-thinking").checked;
    const events = state.events;

    if (!events.length) {
      const s = state.sessionDetail;
      if (s && (s.output_text || s.output_preview)) {
        container.innerHTML = `<pre class="ev-text">${esc(s.output_text || s.output_preview)}</pre>`;
      } else {
        container.innerHTML = '<div class="empty">Waiting for live events...</div>';
      }
      return;
    }

    // Coalesce adjacent text or thinking deltas for clean readability.
    const grouped = [];
    for (const ev of events) {
      const t = ev.event_type;
      const p = ev.payload || {};
      if ((t === "text" || t === "thinking") && grouped.length && grouped[grouped.length - 1].event_type === t) {
        grouped[grouped.length - 1].text += String(p.text || "");
      } else if (t === "text" || t === "thinking") {
        grouped.push({ event_type: t, text: String(p.text || ""), ts: ev.ts });
      } else {
        grouped.push(ev);
      }
    }

    const html = grouped.map((item) => {
      const t = item.event_type;
      if (t === "text") return `<pre class="ev-text">${esc(item.text)}</pre>`;
      if (t === "thinking") {
        if (!showThinking) return "";
        return `<details class="ev-block thinking"><summary><span>thinking</span><span>${esc(item.text.length)} chars</span></summary><pre>${esc(item.text)}</pre></details>`;
      }
      if (t === "tool_call") {
        const p = item.payload || {};
        const toolName = p.tool || "tool";
        const inp = p.input != null ? (typeof p.input === "string" ? p.input : JSON.stringify(p.input, null, 2)) : "";
        const preview = summarizeToolInput(toolName, p.input);
        return `<details class="ev-block tool-call"><summary><span class="ev-sum-left"><span class="ev-tool-tag call">CALL</span><span class="ev-tool-name">${esc(toolName)}</span>${preview ? `<span class="ev-tool-preview" title="${esc(preview)}">${esc(preview)}</span>` : ""}</span><span class="ev-sum-right">${esc(p.call_id || "")}</span></summary><pre>${esc(inp || "(no args)")}</pre></details>`;
      }
      if (t === "tool_result") {
        const p = item.payload || {};
        const toolName = p.tool || "tool";
        const isDenied = Boolean(p.is_denied);
        const isError = Boolean(p.is_error) || isDenied;
        const blkCls = isDenied ? "tool-result is-denied" : (isError ? "tool-result is-error" : "tool-result");
        const tagCls = isDenied ? "denied" : (isError ? "err" : "ok");
        const tagText = isDenied ? "DENIED" : (isError ? "ERROR" : "RESULT");
        const preview = summarizeToolOutput(p.output, isError, isDenied);
        const rightLabel = p.status || p.call_id || "";
        return `<details class="ev-block ${blkCls}"><summary><span class="ev-sum-left"><span class="ev-tool-tag ${tagCls}">${tagText}</span><span class="ev-tool-name">${esc(toolName)}</span>${preview ? `<span class="ev-tool-preview" title="${esc(preview)}">${esc(preview)}</span>` : ""}</span><span class="ev-sum-right">${esc(rightLabel)}</span></summary><pre>${esc(p.output || "(empty output)")}</pre></details>`;
      }
      if (t === "compaction") {
        const p = item.payload || {};
        const hasBefore = p.before_tokens != null;
        const hasAfter = p.after_tokens != null;
        const deltaStr = hasBefore && hasAfter
          ? ` &middot; ${esc(formatCompactNum(p.before_tokens))} &rarr; ${esc(formatCompactNum(p.after_tokens))} tokens`
          : (hasAfter ? ` &middot; reduced to ${esc(formatCompactNum(p.after_tokens))} tokens` : "");
        const reasonStr = p.reason ? ` (${esc(p.reason)})` : "";
        const sumTip = p.summary ? ` title="${esc(p.summary)}"` : "";
        return `<div class="ev-compaction"${sumTip}><span>&#9889; Context compacted${deltaStr}${reasonStr}</span><span class="muted">${esc(item.ts || "")}</span></div>`;
      }
      if (t === "stderr") {
        const p = item.payload || {};
        return `<pre class="ev-stderr">${esc(p.text || "")}</pre>`;
      }
      if (t === "phase") {
        const p = item.payload || {};
        if (p.phase === "running:plan" || p.phase === "running:execute") {
          const s = state.sessionDetail;
          const pe = (s && s.metrics && s.metrics.plan_execute) ? s.metrics.plan_execute : null;
          const targetRole = p.phase === "running:plan"
            ? (pe && pe.planner ? `Planner (${pe.planner.role})` : "Planner")
            : (pe && pe.executor ? `Executor (${pe.executor.role})` : "Executor");
          return `<div class="ev-handoff"><span>&longrightarrow; Switched to ${esc(targetRole)}</span><span class="muted">${esc(item.ts || "")}</span></div>`;
        }
        return `<div class="ev-phase">[${esc(item.ts)}] phase → ${esc(p.phase || "")}${p.status ? " (" + esc(p.status) + ")" : ""}</div>`;
      }
      if (t === "truncated") {
        return `<div class="badge warn">Older transcript events trimmed at byte limit &mdash; continuing live stream.</div>`;
      }
      return "";
    }).join("");

    container.innerHTML = html || '<div class="empty">No displayable events yet.</div>';
    if (el("insp-autoscroll").checked) {
      container.scrollTop = container.scrollHeight;
    } else {
      container.scrollTop = prevScrollTop;
    }
  }

  async function openInspector(sid) {
    if (!sid) return;
    if (state.sessionEs) {
      state.sessionEs.close();
      state.sessionEs = null;
    }
    state.selectedId = sid;
    state.events = [];
    state.lastSeq = 0;
    state.sessionDetail = null;
    el("transcript").scrollTop = 0;
    el("inspector").classList.remove("hidden");
    el("main-layout").classList.add("with-inspector");
    renderSessions(state.overview);

    try {
      const r = await apiFetch("/api/v1/sessions/" + encodeURIComponent(sid) + "?after_seq=0&limit=3000");
      if (r.ok) {
        const body = await r.json();
        state.sessionDetail = body.session;
        state.events = body.events || [];
        if (state.events.length) state.lastSeq = state.events[state.events.length - 1].seq;
        renderInspectorHeader();
        renderTranscript();
      }
    } catch (_) {
      return;
    }

    if (state.sessionDetail && state.sessionDetail.phase !== "finished") {
      const url = withTokenUrl(
        "/api/v1/events/stream?session_id=" + encodeURIComponent(sid) + "&after_seq=" + state.lastSeq
      );
      const es = new EventSource(url);
      state.sessionEs = es;
      es.addEventListener("session", (ev) => {
        state.sessionDetail = JSON.parse(ev.data);
        renderInspectorHeader();
      });
      es.addEventListener("transcript", (ev) => {
        const payload = JSON.parse(ev.data);
        const batch = payload.events || [];
        let touchedMetrics = false;
        for (const item of batch) {
          if (item.seq > state.lastSeq) {
            state.events.push(item);
            state.lastSeq = item.seq;
            if (item.event_type === "metrics" && state.sessionDetail && item.payload) {
              state.sessionDetail.metrics = item.payload;
              touchedMetrics = true;
            } else if (item.event_type === "tool_result" || item.event_type === "compaction") {
              touchedMetrics = true;
            }
          }
        }
        if (touchedMetrics) renderInspectorHeader();
        renderTranscript();
      });
      es.addEventListener("done", () => {
        es.close();
        if (state.sessionEs === es) state.sessionEs = null;
        apiFetch("/api/v1/sessions/" + encodeURIComponent(sid))
          .then((r) => r.json())
          .then((b) => {
            state.sessionDetail = b.session;
            renderInspectorHeader();
            renderTranscript();
          })
          .catch(() => {});
      });
    }
  }

  function closeInspector() {
    if (state.sessionEs) {
      state.sessionEs.close();
      state.sessionEs = null;
    }
    state.selectedId = null;
    el("inspector").classList.add("hidden");
    el("main-layout").classList.remove("with-inspector");
    renderSessions(state.overview);
  }

  async function fetchOverview(refresh = false) {
    try {
      const r = await apiFetch("/api/v1/overview" + (refresh ? "?refresh=1" : ""));
      if (!r.ok) return;
      const ov = await r.json();
      renderOverview(ov);
    } catch (_) {}
  }

  function startOverviewStream() {
    if (state.overviewEs) state.overviewEs.close();
    const es = new EventSource(withTokenUrl("/api/v1/events/stream"));
    state.overviewEs = es;
    es.addEventListener("open", () => {
      el("conn-badge").textContent = "live SSE";
      el("conn-badge").className = "badge ok";
    });
    es.addEventListener("overview", (ev) => {
      renderOverview(JSON.parse(ev.data));
    });
    es.addEventListener("error", () => {
      el("conn-badge").textContent = "reconnecting";
      el("conn-badge").className = "badge warn";
    });
  }

  // Event listeners
  el("f-project").addEventListener("change", () => {
    state.scopeProject = el("f-project").value;
    updateScopeUrlAndSummary();
    renderWorkQueues(state.overview);
    renderSessions(state.overview);
  });
  el("f-parent").addEventListener("change", () => {
    state.scopeParent = el("f-parent").value;
    updateScopeUrlAndSummary();
    renderWorkQueues(state.overview);
    renderSessions(state.overview);
  });
  el("f-clear-scope").addEventListener("click", () => {
    state.scopeProject = "";
    state.scopeParent = "";
    el("f-project").value = "";
    el("f-parent").value = "";
    updateScopeUrlAndSummary();
    renderWorkQueues(state.overview);
    renderSessions(state.overview);
  });
  ["f-host", "f-role", "f-backend", "f-status", "f-search"].forEach((id) => {
    el(id).addEventListener("input", () => {
      if (id === "f-host") renderWorkQueues(state.overview);
      renderSessions(state.overview);
    });
    el(id).addEventListener("change", () => {
      if (id === "f-host") renderWorkQueues(state.overview);
      renderSessions(state.overview);
    });
  });
  function normalizeWheelDelta(delta, deltaMode, pageSize) {
    if (!delta) return 0;
    if (deltaMode === 1) return delta * 20;
    if (deltaMode === 2) return delta * (pageSize || 400);
    return delta;
  }

  function isScrollable(node, axis) {
    if (!node || node.nodeType !== 1) return false;
    const style = window.getComputedStyle(node);
    const ov = axis === "x" ? style.overflowX : style.overflowY;
    if (ov !== "auto" && ov !== "scroll") return false;
    return axis === "x"
      ? node.scrollWidth > node.clientWidth + 1
      : node.scrollHeight > node.clientHeight + 1;
  }

  function canScrollInDirection(node, axis, delta) {
    if (!node || !delta) return false;
    if (axis === "x") {
      return delta > 0
        ? node.scrollLeft + node.clientWidth < node.scrollWidth - 1
        : node.scrollLeft > 0;
    }
    return delta > 0
      ? node.scrollTop + node.clientHeight < node.scrollHeight - 1
      : node.scrollTop > 0;
  }

  el("benchmark-btn").addEventListener("click", () => {
    const panel = el("bench-config-panel");
    panel.classList.toggle("hidden");
    if (!panel.classList.contains("hidden") && state.overview) {
      syncBenchmarkRoleChecks(state.overview);
    }
  });
  el("bench-close-btn").addEventListener("click", () => {
    el("bench-config-panel").classList.add("hidden");
  });
  el("bench-run-btn").addEventListener("click", triggerBenchmark);
  el("bench-roles-all").addEventListener("click", () => {
    document.querySelectorAll(".bench-role-cb").forEach((cb) => {
      cb.checked = true;
      if (state.benchSelectedRoles) state.benchSelectedRoles.add(cb.value);
    });
  });
  el("bench-roles-none").addEventListener("click", () => {
    document.querySelectorAll(".bench-role-cb").forEach((cb) => {
      cb.checked = false;
      if (state.benchSelectedRoles) state.benchSelectedRoles.delete(cb.value);
    });
  });
  document.querySelectorAll(".bench-preset-btn").forEach((pbtn) => {
    pbtn.addEventListener("click", () => applyBenchmarkPreset(pbtn.getAttribute("data-bench-preset")));
  });
  el("benchmark-cancel-btn").addEventListener("click", cancelBenchmark);
  el("benchmark-results-btn").addEventListener("click", openBenchmarkResultsModal);
  el("bench-modal-close").addEventListener("click", closeBenchmarkResultsModal);
  el("bench-results-modal").addEventListener("click", (e) => {
    if (e.target === el("bench-results-modal")) closeBenchmarkResultsModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !el("bench-results-modal").classList.contains("hidden")) {
      closeBenchmarkResultsModal();
    }
  });
  ["bench-res-role", "bench-res-ctx", "bench-res-slots", "bench-res-search"].forEach((id) => {
    el(id).addEventListener("input", () => renderBenchmarkMatrix(state.overview));
    el(id).addEventListener("change", () => renderBenchmarkMatrix(state.overview));
  });
  el("refresh-btn").addEventListener("click", () => fetchOverview(true));
  el("insp-close-btn").addEventListener("click", closeInspector);
  el("insp-show-thinking").addEventListener("change", renderTranscript);
  el("insp-cancel-btn").addEventListener("click", () => {
    if (state.selectedId) cancelSession(state.selectedId, el("insp-cancel-btn"));
  });
  el("inspector").addEventListener("wheel", (e) => {
    if (e.ctrlKey) return;
    e.preventDefault();
    const inspectorEl = el("inspector");
    const transcriptEl = el("transcript");
    const dy = normalizeWheelDelta(e.deltaY, e.deltaMode, transcriptEl ? transcriptEl.clientHeight : 400);
    const dx = normalizeWheelDelta(e.deltaX, e.deltaMode, transcriptEl ? transcriptEl.clientWidth : 400);
    const startNode = (e.target && e.target.nodeType === 1) ? e.target : (e.target ? e.target.parentElement : null);

    if (dy !== 0) {
      const candidates = [];
      let cur = startNode;
      while (cur && cur !== inspectorEl) {
        if (isScrollable(cur, "y")) candidates.push(cur);
        cur = cur.parentElement;
      }
      if (
        transcriptEl &&
        !candidates.includes(transcriptEl) &&
        transcriptEl.scrollHeight > transcriptEl.clientHeight + 1
      ) {
        candidates.push(transcriptEl);
      }
      for (const cand of candidates) {
        if (canScrollInDirection(cand, "y", dy)) {
          cand.scrollTop += dy;
          break;
        }
      }
    }

    if (dx !== 0) {
      let cur = startNode;
      while (cur && cur !== inspectorEl) {
        if (isScrollable(cur, "x") && canScrollInDirection(cur, "x", dx)) {
          cur.scrollLeft += dx;
          break;
        }
        cur = cur.parentElement;
      }
    }
  }, { passive: false });
  el("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    uiToken = el("auth-input").value.trim();
    sessionStorage.setItem("local_ai_ui_token", uiToken);
    el("auth-err").textContent = "";
    try {
      const r = await apiFetch("/api/v1/overview");
      if (!r.ok) throw new Error("Invalid token");
      el("auth-overlay").classList.add("hidden");
      renderOverview(await r.json());
      startOverviewStream();
    } catch (_) {
      el("auth-err").textContent = "Token rejected (401).";
    }
  });

  // Live 1s elapsed timer tick for active rows and in-flight queue progress
  setInterval(() => {
    document.querySelectorAll(".duration-cell").forEach((node) => {
      if (node.getAttribute("data-finished") || node.getAttribute("data-dur") !== "") return;
      const started = Date.parse(node.getAttribute("data-started") || "");
      if (!Number.isNaN(started)) {
        node.textContent = Math.max(0, Math.floor((Date.now() - started) / 1000)) + "s";
      }
    });
    document.querySelectorAll(".q-elapsed-label").forEach((node) => {
      const started = Date.parse(node.getAttribute("data-started") || "");
      const est = Number(node.getAttribute("data-est") || 0);
      if (!Number.isNaN(started)) {
        const elap = Math.max(0, Math.floor((Date.now() - started) / 1000));
        node.textContent = `${elap}s / est ${est > 0 ? est.toFixed(0) + "s" : "—"}`;
        if (node.nextElementSibling && est > 0) {
          node.nextElementSibling.textContent = Math.min(100, Math.round((elap / est) * 100)) + "%";
        }
      }
    });
    document.querySelectorAll(".q-prog-fill").forEach((node) => {
      const started = Date.parse(node.getAttribute("data-started") || "");
      const est = Number(node.getAttribute("data-est") || 0);
      if (!Number.isNaN(started) && est > 0) {
        const elap = Math.max(0, (Date.now() - started) / 1000);
        node.style.width = Math.min(100, Math.round((elap / est) * 100)) + "%";
      }
    });
  }, 1000);

  fetchOverview(false).then(() => startOverviewStream());
})();
</script>
</body>
</html>
"""
