# Coordinator Guide — Using `local-ai-workers` MCP Efficiently

Follow these rules whenever implementing [ARCHITECTURE.md](ARCHITECTURE.md) and [MILESTONES.md](MILESTONES.md):

## 1. Discover Live Topology First
- Call `local_ai_status()` before dispatching any workers.
- Inspect the configured `endpoints` (`mutually_exclusive_models`, `contention_factor`, `reachable`), `roles` (`mode`, `endpoint`, `model`, `max_concurrency`, `observed_perf`), and available backends.
- Never hardcode model names, endpoint URLs, or slot counts.

## 2. Saturate All Healthy Endpoints via Single Heterogeneous Waves
- **Never** emit `run_worker(role_A)` and `run_parallel_workers(role_B)` in the same turn — client MCP tool calls execute sequentially, leaving `role_B` idle while `role_A` runs (and vice versa).
- Instead, submit **all** ready tasks and their follow-up tests/clients into a **single** `run_parallel_workers` call using `roles=[...]`:
  - Include all compatible `edit` roles across distinct endpoints (or sharing the exact same model on a `mutually_exclusive_models: true` endpoint).
  - Use `weight: "heavy" | "normal" | "light"` on each task so the Longest-Processing-Time-First (LPT) scheduler places heavy tasks on the fastest slot first.
  - Use `depends_on: ["sibling-task-id"]` for intra-wave prerequisites (for example, `storage-core` -> `storage-tests`, or `http-api` -> `cli-client` -> `api-cli-tests`) so follow-up tasks unlock immediately without waiting for another coordinator turn.
  - Let the MCP's Earliest-Finish-Time (EFT) admission gate manage slow vs. fast slot reservation automatically.

## 3. Keep Scout Waves Separate from Edit Waves
- Run `read-only` reconnaissance with `read-only` scout roles first (pooling multiple scout roles if they live on distinct endpoints).
- Assign strictly disjoint file ownership across parallel `edit` tasks.
- Run the milestone verification command (`python3 -m unittest discover -s tests -v`) between milestones.

## 4. Async Milestone Handoff Mode (Zero-Token Wait)
- When asked to hand off full milestone execution autonomously:
  1. Call `local_ai_status()` to pick an `--orchestrator <role>` and `--workers <role1[:slots],role2[:slots]>`.
  2. Launch `local-ai-orchestrate` via backgrounded `run_command` (`WaitMsBeforeAsync: 500`), passing `--spec-file MILESTONES.md`, `--checkpoint-file .milestone-progress.md`, `--decisions-file .milestone-decisions.md`, and `--ambiguity-policy decide` (or `block`).
  3. **End your turn immediately** (call no more tools) so zero frontier tokens are burned while waiting; review the final report when woken up.
