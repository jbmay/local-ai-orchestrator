# Local AI Orchestrator Guardrails

## Opt-In Only (Do Not Delegate by Default)

- **Do NOT call `local-ai-workers` MCP tools (`local_ai_status`, `run_worker`, `run_parallel_workers`, `wake_endpoint`, `worker_session`) or `local-ai-orchestrate` by default in arbitrary repositories.**
- Use local/LAN worker delegation **only when**:
  1. The current repository's `AGENTS.md` or project rules explicitly instruct you to use `local-ai-workers` / `local-ai-orchestrator`, **or**
  2. The user explicitly instructs you to use local workers or the `local-ai-workers` MCP in this conversation.
- When opted in, use the active frontier agent (`agy`) as the root architect and coordinator, and follow the guardrails below to delegate bounded reconnaissance, log analysis, and scoped implementation waves through the `local-ai-workers` MCP tools (or `local-ai-worker` from the CLI when outside `agy`).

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
- Roles hosted on **independent endpoints** (e.g., a separate LAN GPU box) may run concurrently in a single heterogeneous wave: pass `roles: ["fast-role", "multi-slot-role"]` to `run_parallel_workers` (with optional `role_concurrency`, task `weight: "heavy"|"normal"|"light"`, and intra-wave `depends_on` DAG links) so the MCP's EFT work-stealing scheduler keeps all endpoints saturated without sequential turn barriers.
- Call `local_ai_status` whenever you are unsure which model is currently resident, observed `ewma_tok_s` performance, or whether a wake-enabled endpoint is online.

## Structured Return Summaries & Scope Hygiene

- Brief every local worker with:
  1. Exact goal and target files/resources (strictly disjoint ownership across parallel tasks).
  2. Verification command(s) or evidence required.
  3. Explicit scope boundaries (read-only for scout roles; no commits/pushes/unrelated edits for edit roles; never start lingering background servers in shell commands).
- Enforce concise structured summaries (`## Findings` or `## Changes`, `## Commands Run`, `## Blockers`) so verbose local reasoning does not bloat the coordinator's context window.
- Never call `agy-delegate` from inside `agy` (use `agy-delegate` only from Pi or OpenCode when escalating back up to Gemini).

## Async Milestone Handoff (Zero-Token-Wait Local Orchestrator)

- For multi-feature milestones planned in `agy`, instead of micro-managing every leaf worker turn via synchronous MCP calls, hand execution off to a dynamically composed local orchestrator (`local-ai-orchestrate`) launched via `run_command` with `WaitMsBeforeAsync: 500` (and `NotificationTimeoutSeconds` omitted or high), then **end your turn** (call no more tools) so `agy` spends zero tokens while waiting and wakes up automatically when the command exits.
- Discover roles with `local_ai_status` first, then select `--orchestrator <role>` and `--workers <role1[:slots],role2[:slots]>` respecting model-homogeneous rules (either separate endpoints or the same model on a `mutually_exclusive_models: true` endpoint).
- Default `--ambiguity-policy decide` resolves minor ambiguities autonomously with durable notes in `## Decisions Made` (and optional `--decisions-file` / `--checkpoint-file`); pass `--ambiguity-policy block` when you want the orchestrator to stop and wake `agy` on architectural ambiguities.

## Timeout & Disconnect Recovery

- A client-side MCP timeout (`context deadline exceeded`) or disconnect does **not** cancel already-running local workers on the MCP server; they continue executing until completion or the server-side `timeout_seconds` limit, and session state/output is persisted in SQLite.
- Before retrying or spawning a replacement worker after any timeout or disconnect:
  1. Call `worker_session(action="list")` or `local_ai_status` and inspect `sessions.active` and `sessions.recent`.
  2. If the previous worker is still active (`status` is `"running"` or `"orphaned_running"`), **do not spawn another `edit` worker touching overlapping files** — call `worker_session(action="attach", session_id=...)` to reconnect and wait for its full output and metrics, or `worker_session(action="cancel", session_id=...)` to stop a stuck worker.
  3. If the worker already finished while disconnected, `worker_session(action="attach", session_id=...)` immediately returns its full persisted output and metrics; if the MCP server restarted mid-flight (`status="orphaned"`), check `git status` / `git diff` in the target repo before dispatching follow-up work.
