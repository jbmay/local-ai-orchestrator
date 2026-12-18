# Local AI Orchestrator Guardrails

Use the active frontier agent (`agy`) as the root architect and coordinator, and delegate bounded reconnaissance, log analysis, and scoped implementation waves to local/LAN hardware workers through the `local-ai-workers` MCP tools (or `local-ai-worker` from the CLI when outside `agy`).

## Dynamic Topology Discovery

- **Never assume hardcoded hostnames, IPs, model IDs, or concurrency limits.** Call `local_ai_status` to inspect the user's configured `endpoints`, `roles`, live loaded models, `mutually_exclusive_models` flags, `wake_configured` hosts, and available backends (`opencode`, `pi`, `sdk`).
- Each worker role defines its `mode` (`read-only` vs `edit`), `endpoint`, `model`, `max_concurrency`, and `context_window`. Respect those limits when sizing prompts and batches.
- Prefer `read-only` roles for log triage, cluster/host inspection, and codebase reconnaissance; use `edit` roles for bounded code changes and test loops.

## Model-Homogeneous Waves (Anti-Thrashing Guardrail)

- On any endpoint where `mutually_exclusive_models: true` (such as a single-GPU or unified-memory `llama-swap` host), switching between models unloads and reloads multi-GB weights.
- **Group dispatches targeting the same mutually-exclusive endpoint into model-homogeneous waves**:
  1. Run all read-only reconnaissance (`run_worker` or `run_parallel_workers` with a scout role) first.
  2. Synthesize findings in the coordinator and plan strictly disjoint file ownership.
  3. Dispatch edit workers in a single `run_parallel_workers` wave once ready to implement and test.
- **Never alternate** between two different models on the same mutually-exclusive endpoint within the same step.
- Roles hosted on **independent endpoints** (e.g., a separate LAN GPU box) may run concurrently without triggering model reloads on other endpoints.
- Call `local_ai_status` whenever you are unsure which model is currently resident or whether a wake-enabled endpoint is online.

## Structured Return Summaries & Scope Hygiene

- Brief every local worker with:
  1. Exact goal and target files/resources (strictly disjoint ownership across parallel tasks).
  2. Verification command(s) or evidence required.
  3. Explicit scope boundaries (read-only for scout roles; no commits/pushes/unrelated edits for edit roles; never start lingering background servers in shell commands).
- Enforce concise structured summaries (`## Findings` or `## Changes`, `## Commands Run`, `## Blockers`) so verbose local reasoning does not bloat the coordinator's context window.
- Never call `agy-delegate` from inside `agy` (use `agy-delegate` only from Pi or OpenCode when escalating back up to Gemini).

## Timeout & Disconnect Recovery

- A client-side MCP timeout (`context deadline exceeded`) or disconnect does **not** cancel already-running local workers on the MCP server; they continue executing until completion or the server-side `timeout_seconds` limit, and session state/output is persisted in SQLite.
- Before retrying or spawning a replacement worker after any timeout or disconnect:
  1. Call `worker_session(action="list")` or `local_ai_status` and inspect `sessions.active` and `sessions.recent`.
  2. If the previous worker is still active (`status` is `"running"` or `"orphaned_running"`), **do not spawn another `edit` worker touching overlapping files** — call `worker_session(action="attach", session_id=...)` to reconnect and wait for its full output and metrics, or `worker_session(action="cancel", session_id=...)` to stop a stuck worker.
  3. If the worker already finished while disconnected, `worker_session(action="attach", session_id=...)` immediately returns its full persisted output and metrics; if the MCP server restarted mid-flight (`status="orphaned"`), check `git status` / `git diff` in the target repo before dispatching follow-up work.
