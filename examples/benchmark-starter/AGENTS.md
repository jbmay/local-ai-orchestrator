# Agent & Local Orchestrator Guide

This repository uses `local-ai-orchestrator` (`local-ai-workers` MCP and `local-ai-worker` / `local-ai-wave` CLIs) to build **PulseQueue** per [ARCHITECTURE.md](ARCHITECTURE.md) and [MILESTONES.md](MILESTONES.md).

## Delegation Rules
1. **Topology discovery**: Inspect `local_ai_status` (or `local-ai-worker --list-roles`) to see approved worker roles, modes (`read-only` vs `edit`), endpoints, `max_concurrency`, and `observed_perf`.
2. **Saturate endpoints with heterogeneous pools**:
   - When multiple `edit` roles are available on distinct endpoints, submit an entire milestone's tasks (with `weight: "heavy" | "normal" | "light"` and intra-wave `depends_on` links) in a **single** `run_parallel_workers(roles=[...], tasks=[...])` call (or `local-ai-wave role1,role2 --tasks-file tasks.json`).
   - Do **not** split independent endpoints across separate sequential tool calls.
3. **Disjoint ownership & anti-thrashing**:
   - Never assign two parallel `edit` tasks to the same file.
   - Never mix `read-only` and `edit` roles in one `roles` pool, and never mix different models on the same `mutually_exclusive_models: true` endpoint in one wave.
4. **Verification & Clean Shutdown**:
   - Every milestone ends with `python3 -m unittest discover -s tests -v`.
   - Never leave lingering background servers running after tests; never run `git commit`, `git push`, `git tag`, `git reset --hard`, or `sudo`.
