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

  .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .filters input[type="search"] { min-width: 180px; }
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

  .sess-row { display: flex; flex-direction: column; gap: 5px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-card); cursor: pointer; margin-bottom: 7px; transition: border-color 0.12s, background 0.12s; }
  .wave-tasks .sess-row { border: none; border-bottom: 1px solid var(--border); border-radius: 0; margin-bottom: 0; background: transparent; padding-left: 20px; }
  .wave-tasks .sess-row:last-child { border-bottom: none; }
  .sess-row:hover { background: var(--bg-hover); }
  .sess-row.selected { border-color: var(--accent); background: rgba(88, 166, 255, 0.08); }
  .sess-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }
  .sess-id { font-family: var(--mono); font-size: 12px; font-weight: 600; }
  .sess-sub { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--text-muted); align-items: center; }
  .sess-prompt { font-size: 12px; color: #c9d1d9; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }

  .inspector-panel { position: sticky; top: 68px; max-height: calc(100vh - 86px); display: flex; flex-direction: column; }
  .inspector-meta { padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--bg-card); font-size: 12px; display: flex; flex-direction: column; gap: 6px; }
  .inspector-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 8px 14px; border-bottom: 1px solid var(--border); background: var(--bg-elev); }
  .transcript { padding: 12px 14px; overflow-y: auto; flex: 1 1 auto; min-height: 300px; max-height: calc(100vh - 280px); display: flex; flex-direction: column; gap: 8px; }

  .ev-text { white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 12.5px; background: rgba(255,255,255,0.02); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; margin: 0; }
  .ev-stderr { white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 12px; background: rgba(248,81,73,0.08); border: 1px solid rgba(248,81,73,0.35); color: #ffa198; border-radius: 6px; padding: 7px 10px; margin: 0; }
  .ev-phase { font-size: 11px; color: var(--text-muted); font-family: var(--mono); padding: 2px 0; }
  details.ev-block { border: 1px solid var(--border); border-radius: 6px; background: var(--bg-card); }
  details.ev-block > summary { cursor: pointer; padding: 6px 10px; font-size: 12px; font-family: var(--mono); color: var(--text-muted); list-style: none; display: flex; justify-content: space-between; gap: 8px; }
  details.ev-block.thinking > summary { color: var(--purple); }
  details.ev-block.tool > summary { color: var(--cyan); }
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

<main id="main-layout" class="layout">
  <div class="stack">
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
    if (status === "running") return "run";
    if (status === "completed") return "ok";
    if (status === "stale" || status === "orphaned_running" || status === "cancelled") return "warn";
    if (status === "failed" || status === "timed_out" || status === "orphaned") return "err";
    return "muted";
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

  function formatMetrics(m) {
    if (!m || typeof m !== "object") return "";
    const parts = [];
    if (m.turns != null) parts.push("turns=" + m.turns);
    if (m.tool_calls != null) parts.push("tools=" + m.tool_calls);
    if (m.total_tokens != null) {
      let s = "tok=" + m.total_tokens;
      const sub = [];
      if (m.input_tokens != null) sub.push("in:" + m.input_tokens);
      if (m.output_tokens != null) sub.push("out:" + m.output_tokens);
      if (m.reasoning_tokens) sub.push("think:" + m.reasoning_tokens);
      if (m.cached_tokens) sub.push("cache:" + m.cached_tokens);
      if (sub.length) s += " (" + sub.join(", ") + ")";
      parts.push(s);
    }
    return parts.join(" | ");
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

  function syncSelectOptions(selectEl, values, allLabel) {
    const cur = selectEl.value;
    const opts = ['<option value="">' + esc(allLabel) + "</option>"]
      .concat(values.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`));
    selectEl.innerHTML = opts.join("");
    if (values.includes(cur)) selectEl.value = cur;
  }

  function matchesFilters(sess) {
    const host = el("f-host").value;
    const role = el("f-role").value;
    const backend = el("f-backend").value;
    const status = el("f-status").value;
    const q = el("f-search").value.trim().toLowerCase();
    if (host && (sess.host_id || "") !== host) return false;
    if (role && sess.role !== role) return false;
    if (backend && sess.backend !== backend) return false;
    if (status && sess.status !== status) return false;
    if (q) {
      const hay = [sess.session_id, sess.role, sess.model, sess.prompt_preview, sess.cwd, sess.host_id, sess.task_id]
        .filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function renderSessionRow(sess, canCancel) {
    const isActive = sess.status === "running" || sess.status === "orphaned_running" || sess.status === "stale";
    const pulse = sess.status === "running" ? "pulse" : "";
    const selected = state.selectedId === sess.session_id ? "selected" : "";
    const metricsStr = formatMetrics(sess.metrics);
    const cancelBtn = canCancel && (sess.status === "running" || sess.status === "orphaned_running")
      ? `<button class="danger cancel-btn" data-sid="${esc(sess.session_id)}">Cancel</button>`
      : "";
    const titleLabel = sess.task_id ? `${sess.task_id} (${sess.session_id})` : sess.session_id;
    return `
      <div class="sess-row ${selected}" data-sid="${esc(sess.session_id)}">
        <div class="sess-top">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="badge ${statusBadgeClass(sess.status)}"><span class="dot ${pulse}"></span>${esc(sess.status)}</span>
            ${isActive && sess.phase !== sess.status ? `<span class="badge muted">${esc(sess.phase)}</span>` : ""}
            <span class="sess-id">${esc(titleLabel)}</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="mono muted duration-cell" data-started="${esc(sess.started_at)}" data-finished="${esc(sess.finished_at || "")}" data-dur="${sess.duration_s ?? ""}">${esc(formatDuration(sess))}</span>
            ${cancelBtn}
          </div>
        </div>
        <div class="sess-sub">
          ${sess.host_id ? `<span>host: <b>${esc(sess.host_id)}</b></span>` : ""}
          <span>role: <b>${esc(sess.role)}</b> (${esc(sess.mode)})</span>
          <span>model: <span class="mono">${esc(sess.endpoint)}/${esc(sess.model)}</span></span>
          <span>backend: <b>${esc(sess.backend)}</b></span>
          <span>via: ${esc(sess.tool)}</span>
          ${metricsStr ? `<span class="mono">${esc(metricsStr)}</span>` : ""}
        </div>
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

  function renderSessionGroup(sessions, canCancel, childrenByParent) {
    if (!sessions.length) return "";
    const topItems = [];
    const waves = new Map();
    for (const s of sessions) {
      const children = childrenByParent.get(s.session_id) || [];
      if (s.tool === "orchestrate" || children.length > 0) {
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

  function bindSessionListHandlers(container) {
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
    activeEl.innerHTML = activeTop.length ? renderSessionGroup(activeTop, canCancel, childrenByParent) : '<div class="empty">No matching active sessions.</div>';
    recentEl.innerHTML = recentTop.length ? renderSessionGroup(recentTop, canCancel, childrenByParent) : '<div class="empty">No matching finished sessions.</div>';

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

    renderEndpoints(ov);
    renderSessions(ov);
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
    const badge = el("insp-status-badge");
    badge.textContent = s.status + (s.phase && s.phase !== s.status ? " / " + s.phase : "");
    badge.className = "badge " + statusBadgeClass(s.status);
    el("insp-metrics").textContent = formatMetrics(s.metrics) || "";

    const canCancel = Boolean(state.overview && state.overview.capabilities && state.overview.capabilities.can_cancel);
    const cancelBtn = el("insp-cancel-btn");
    if (canCancel && (s.status === "running" || s.status === "orphaned_running")) {
      cancelBtn.classList.remove("hidden");
    } else {
      cancelBtn.classList.add("hidden");
    }

    el("insp-meta").innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:10px;">
        <span><b>ID:</b> <span class="mono">${esc(s.session_id)}</span></span>
        ${s.host_id ? `<span><b>Host:</b> ${esc(s.host_id)}</span>` : ""}
        <span><b>Role:</b> ${esc(s.role)} (${esc(s.mode)})</span>
        <span><b>Model:</b> <span class="mono">${esc(s.endpoint)}/${esc(s.model)}</span></span>
        <span><b>Backend:</b> ${esc(s.backend)} (${esc(s.effort)})</span>
        <span><b>Duration:</b> ${esc(formatDuration(s))}</span>
      </div>
      <div class="muted"><b>CWD:</b> <span class="mono">${esc(s.cwd)}</span></div>
      <div><b>Prompt:</b> ${esc(s.prompt_preview || "")}</div>
      ${s.events_truncated ? '<div class="badge warn">Transcript event log cap reached; showing partial stream + final output.</div>' : ""}`;
  }

  function renderTranscript() {
    const container = el("transcript");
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
        const inp = p.input != null ? (typeof p.input === "string" ? p.input : JSON.stringify(p.input, null, 2)) : "";
        return `<details class="ev-block tool"><summary><span>tool_call: ${esc(p.tool || "tool")}</span><span>${esc(p.call_id || "")}</span></summary><pre>${esc(inp || "(no args)")}</pre></details>`;
      }
      if (t === "tool_result") {
        const p = item.payload || {};
        return `<details class="ev-block tool"><summary><span>tool_result: ${esc(p.tool || "tool")} ${p.is_error ? "(error)" : ""}</span><span>${esc(p.status || "")}</span></summary><pre>${esc(p.output || "")}</pre></details>`;
      }
      if (t === "stderr") {
        const p = item.payload || {};
        return `<pre class="ev-stderr">${esc(p.text || "")}</pre>`;
      }
      if (t === "phase") {
        const p = item.payload || {};
        return `<div class="ev-phase">[${esc(item.ts)}] phase → ${esc(p.phase || "")}${p.status ? " (" + esc(p.status) + ")" : ""}</div>`;
      }
      if (t === "truncated") {
        return `<div class="badge warn">Event stream truncated at byte limit.</div>`;
      }
      return "";
    }).join("");

    container.innerHTML = html || '<div class="empty">No displayable events yet.</div>';
    if (el("insp-autoscroll").checked) {
      container.scrollTop = container.scrollHeight;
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
    el("inspector").classList.remove("hidden");
    el("main-layout").classList.add("with-inspector");
    renderSessions(state.overview);

    try {
      const r = await apiFetch("/api/v1/sessions/" + encodeURIComponent(sid) + "?after_seq=0&limit=1000");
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
        for (const item of batch) {
          if (item.seq > state.lastSeq) {
            state.events.push(item);
            state.lastSeq = item.seq;
          }
        }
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
  ["f-host", "f-role", "f-backend", "f-status", "f-search"].forEach((id) => {
    el(id).addEventListener("input", () => renderSessions(state.overview));
    el(id).addEventListener("change", () => renderSessions(state.overview));
  });
  el("refresh-btn").addEventListener("click", () => fetchOverview(true));
  el("insp-close-btn").addEventListener("click", closeInspector);
  el("insp-show-thinking").addEventListener("change", renderTranscript);
  el("insp-cancel-btn").addEventListener("click", () => {
    if (state.selectedId) cancelSession(state.selectedId, el("insp-cancel-btn"));
  });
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

  // Live 1s elapsed timer tick for active rows
  setInterval(() => {
    document.querySelectorAll(".duration-cell").forEach((node) => {
      if (node.getAttribute("data-finished") || node.getAttribute("data-dur") !== "") return;
      const started = Date.parse(node.getAttribute("data-started") || "");
      if (!Number.isNaN(started)) {
        node.textContent = Math.max(0, Math.floor((Date.now() - started) / 1000)) + "s";
      }
    });
  }, 1000);

  fetchOverview(false).then(() => startOverviewStream());
})();
</script>
</body>
</html>
"""
