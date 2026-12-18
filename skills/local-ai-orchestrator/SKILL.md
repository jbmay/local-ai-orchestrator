---
name: local-ai-orchestrator
description: Use when coordinating multi-agent tasks across configured local/LAN AI endpoints (llama-swap, Ollama, vLLM, llama.cpp), optional Wake-on-LAN hosts, and OpenCode/Pi/Antigravity SDK worker backends.
---

# Local AI Multi-Agent Orchestrator

Use this runbook to delegate bounded reconnaissance and implementation work across any local or LAN endpoints configured in `~/.config/local-ai-orchestrator/config.json` without thrashing model weights.

## 1. MCP Tools (`local-ai-workers`)

- `local_ai_status()`: Inspects configured endpoints (reachability, API type, `mutually_exclusive_models`, live loaded models, wake capability), configured roles (`mode`, `endpoint`, `model`, `max_concurrency`, `context_window`), configured timeouts, available sub-agent backends (`opencode`, `pi`, `sdk`), and `sessions` (`active` running workers and `recent` finished workers with output previews and metrics).
- `run_worker(role, prompt, cwd?, backend?, reasoning_effort?, wake?, timeout_seconds?)`: Runs a single scoped worker or read-only scout for any configured `role`. Automatically wakes the endpoint (when `wake: true` and configured) and pre-warms the model (for `llama-swap` endpoints).
- `run_parallel_workers(role, tasks, backend?, max_concurrency?, wake?, timeout_seconds?)`: Wakes (if configured) and pre-warms `role`'s model once, then runs a homogeneous parallel batch of disjoint tasks up to `role.max_concurrency`. Each task is `{id?, prompt, cwd?, backend?, reasoning_effort?}`.
- `wake_endpoint(endpoint, action?)`: `"ensure"` (wake an offline endpoint via UpSnap or custom command and wait for `/v1/models`) or `"status"`.
- `worker_session(action, session_id?, wait_seconds?, limit?)`: `"list"` active/orphaned/recent SQLite-backed sessions, `"attach"` to reconnect and wait for a worker's full output and token/turn metrics (or retrieve finished output after a disconnect), or `"cancel"` to terminate a running or orphaned worker process.

## 2. Sub-Agent Backends

Each tool accepts an optional `backend` parameter (defaults to `default_backend` in `config.json` or `LOCAL_AI_BACKEND`, fallback `opencode`):

- `opencode`: Runs `opencode run --agent <local-scout|local-worker> -m <provider>/<model>` with dynamic `OPENCODE_CONFIG_CONTENT` provider and `small_model` injection.
- `pi`: Runs ephemeral `pi -p --no-session` (`--tools read,grep,find,ls` + `skills/pi-read-only-scout/SKILL.md` for `read-only` roles).
- `sdk`: Runs `google.antigravity.LocalOpenAIAgentConfig` in-process with thread-safe `cwd`-bound tools (bootstrap once with `local-ai-sdk-install`).

## 3. CLI Equivalents (Shell, Pi, or OpenCode)

- `local-ai-worker --status`
- `local-ai-worker --list-roles`
- `local-ai-worker <role> [--dir DIR] [--effort low|medium|high] [--backend opencode|pi|sdk] [--no-wake] [--] PROMPT`
- `local-ai-wake {ensure|status|list-devices|init-env} [ENDPOINT]`

## 4. Model-Homogeneous Wave Pattern

1. **Discover topology**: Call `local_ai_status` if you have not checked the active endpoints and roles in this session.
2. **Wave 1 — Read-only reconnaissance**: Dispatch all read-only scout investigations first on your scout role(s). If you also have an edit role on a *separate* endpoint, it may run concurrently without disturbing the scout host.
3. **Wave 2 — Parallel implementation**: Once reconnaissance is complete, assign strictly disjoint file ownership and dispatch a single `run_parallel_workers` wave on your parallel edit role.
4. **Targeted iteration**: Route fast single-stream edit/test loops to your fastest dedicated edit role, keeping file reads sized to its configured `context_window`.

## 5. Wake-on-LAN Setup (Optional)

Endpoints with `"wake": {"type": "upsnap", ...}` load credentials from a mode-`0600` env file outside version control (default `~/.config/local-ai-orchestrator/upsnap.env`):

```bash
local-ai-wake init-env
# Edit upsnap.env with UPSNAP_URL and credentials
local-ai-wake list-devices <endpoint>
local-ai-wake status <endpoint>
```

Custom wake mechanisms (e.g., `etherwake`, `wakeonlan`, `ipmitool`, Home Assistant) are also supported via `"wake": {"type": "command", "command": [...]}` in `config.json`.

## 6. Handling Client Timeouts & Orphaned Sessions

A client-side MCP timeout (`context deadline exceeded`) or disconnect does **not** terminate an already-running worker inside `local-ai-mcp`, and session state/outputs are persisted in SQLite (`~/.local/state/local-ai-orchestrator/sessions.db`). To recover work or stop a stuck session without spawning overlapping replacements:

1. Call `worker_session(action="list")` (or `local_ai_status()`) immediately and inspect `sessions.active` and `sessions.recent`.
2. If the prior worker is still active (`status` is `"running"` or `"orphaned_running"`), **do not launch another `edit` worker for overlapping files** — call `worker_session(action="attach", session_id=..., wait_seconds=...)` to reconnect and wait for its full output and metrics, or `worker_session(action="cancel", session_id=...)` to stop it.
3. If the session already completed while disconnected, `worker_session(action="attach", session_id=...)` returns the full persisted output and metrics immediately; if the MCP server exited mid-flight (`status="orphaned"`), inspect `git status` / `git diff` in the target repository before dispatching follow-up work.
