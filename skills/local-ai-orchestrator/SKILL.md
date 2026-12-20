---
name: local-ai-orchestrator
description: Use only when the current repository's AGENTS.md/rules explicitly instruct using local-ai-workers/local-ai-orchestrator or the user explicitly asks to delegate tasks across configured local/LAN AI endpoints (llama-swap, Ollama, vLLM, llama.cpp), optional Wake-on-LAN hosts, and OpenCode/Pi/Antigravity SDK worker backends.
---

# Local AI Multi-Agent Orchestrator

**Opt-in only:** Do not invoke `local-ai-workers` MCP tools or `local-ai-orchestrate` unless the current repository's `AGENTS.md`/project rules explicitly instruct you to, or the user explicitly asks to use local workers.

When opted in, use this runbook to delegate bounded reconnaissance and implementation work across any local or LAN endpoints configured in `~/.config/local-ai-orchestrator/config.json` without thrashing model weights.

## 1. MCP Tools (`local-ai-workers`)

- `local_ai_status()`: Inspects configured endpoints (reachability, API type, `mutually_exclusive_models`, `contention_factor`, live loaded models, wake capability), configured roles (`mode`, `endpoint`, `model`, `max_concurrency`, `context_window`, `observed_perf` EWMA stats), configured timeouts, available sub-agent backends (`opencode`, `pi`, `sdk`), and `sessions` (`active` running workers and `recent` finished workers with output previews and metrics).
- `run_worker(role, prompt, cwd?, backend?, reasoning_effort?, wake?, timeout_seconds?, project?, parent_session_id?)`: Runs a single scoped worker or read-only scout for any configured `role`. Automatically wakes the endpoint (when `wake: true` and configured) and pre-warms the model (for `llama-swap` endpoints).
- `run_parallel_workers(role? | roles?, tasks, role_concurrency?, backend?, max_concurrency?, wake?, timeout_seconds?, project?, parent_session_id?)`: Wakes and pre-warms all target `(endpoint, model)` pairs concurrently, then drives a shared work-stealing pool across endpoints with Earliest-Finish-Time (EFT) slot admission, Longest-Processing-Time-First (`weight`) ordering, and intra-wave `depends_on` DAG scheduling. Each task is `{id?, prompt, cwd?, backend?, reasoning_effort?, weight?, depends_on?}`.
- `benchmark_roles(roles?, mode?, samples?, max_tokens?, baseline_task_tokens?, test_concurrency?, backend?, wake?, seed_store?, timeout_seconds?)`: Out-of-band baseline benchmark across configured roles to measure per-concurrency `tok/s` curves and seed SQLite EWMA stats for EFT scheduling.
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
- `local-ai-worker <role> [--dir DIR] [--effort low|medium|high] [--backend opencode|pi|sdk] [--parent-session-id ID] [--project NAME] [--no-wake] [--] PROMPT`
- `local-ai-wave <role[,role2[:slots]...]> --tasks-file <tasks.json|-> [--max-concurrency N] [--parent-session-id ID] [--project NAME] [--backend ...] [--timeout SECONDS]`
- `local-ai-orchestrate --orchestrator <role> --workers <r1[:slots],r2[:slots]> [--dir DIR] [--spec-file PATH] [--parent-session-id ID] [--project NAME] [--ambiguity-policy decide|block] [--decisions-file PATH] [--checkpoint-file PATH] [--max-steps 100] [--timeout 0] [--] [PROMPT]`
- `local-ai-orchestrate --mode plan-execute --orchestrator <planner-role> --executor <executor-role> [--dir DIR] [--spec-file PATH] [--effort LEVEL] [--executor-effort LEVEL] [--max-handoffs 16] [--no-auto-review] [--plugin-path PATH] [--max-steps 100] [--timeout 0] [--] [PROMPT]`
- `local-ai-benchmark [--roles R1,R2] [--mode api|worker] [--samples 1] [--baseline-task-tokens 4000] [--no-concurrency]`
- `local-ai-wake {ensure|status|list-devices|init-env} [ENDPOINT]`

## 4. Async Milestone Handoff (`agy` -> `local-ai-orchestrate`)

When `agy` has finished planning a milestone doc (e.g. `docs/milestone-1.md`):
1. Call `local_ai_status` to inspect active endpoints and roles.
2. Launch `local-ai-orchestrate` via backgrounded `run_command` (`WaitMsBeforeAsync: 500`), passing `--orchestrator`, `--workers`, `--spec-file`, `--parent-session-id <your-conversation-id>` (so the dashboard links the orchestrator and all of its leaf workers back to your `agy` session), and optional `--checkpoint-file` / `--decisions-file`, then **stop calling tools** to wait reactively at 0 tokens until the system wakes `agy` with the completion report.
3. `local-ai-orchestrate` automatically caps shared `(endpoint, model)` worker concurrency (`max(1, max_concurrency - 1)` unless overridden via `role:N`), blocks `mutually_exclusive_models` thrashing upfront, and defaults to `--timeout 0` (bounded by `--max-steps 100` and manual dashboard Cancel).

### Single-Session Plan-Execute Mode (`--mode plan-execute`)

To compare single-session model switching against leaf-subagent fan-out, pass `--mode plan-execute --orchestrator <planner-role> --executor <executor-role>`. Instead of injecting `local-ai-workers` MCP tools, `local-ai-orchestrate` drives OpenCode's `orchestrator.js` plugin in external handoff mode over one shared `--session`:

- Starts in `plan` (read-only) on the Planner role and switches to `build` on the Executor role when `exit_plan_mode({ plan })` writes `handoff.json`.
- Auto-reviews back to Planner when an Executor turn ends without calling `enter_plan_mode` (disable with `--no-auto-review`).
- Reports separate Planner/Executor turn & token totals under `### Plan-Execute Telemetry`.

## 5. Model-Homogeneous Wave Pattern

1. **Discover topology**: Call `local_ai_status` if you have not checked the active endpoints and roles in this session.
2. **Wave 1 — Read-only reconnaissance**: Dispatch all read-only scout investigations first on your scout role(s). If you also have an edit role on a *separate* endpoint, it may run concurrently without disturbing the scout host.
3. **Wave 2 — Heterogeneous Parallel Implementation**: Once reconnaissance is complete, assign strictly disjoint file ownership and submit all tasks (plus `weight: "heavy"|"normal"|"light"` hints and any intra-wave `depends_on` follow-ups) into a single `run_parallel_workers(roles=[<fast-gpu-role>, <multi-slot-role>], tasks=[...])` call instead of splitting separate sequential tool calls per host. The EFT work-stealing scheduler automatically prioritizes the fastest idle endpoint and prevents slower slots from starving fast accelerators at wave tails.
4. **Targeted iteration**: Route fast single-stream edit/test loops to your fastest dedicated edit role, keeping file reads sized to its configured `context_window`.

## 6. Wake-on-LAN Setup (Optional)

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
