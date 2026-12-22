# MCP Benchmark Starter Kit (`PulseQueue`)

Use this starter kit in an isolated directory to benchmark and validate your `local-ai-workers` MCP configuration: heterogeneous multi-role work-stealing, EFT admission gating, `weight` LPT ordering, intra-wave `depends_on` DAGs, and async `local-ai-orchestrate` handoff.

---

## 1. Setup an Isolated Benchmark Repo

```bash
cp -r /path/to/local-ai-orchestrator/examples/benchmark-starter /tmp/pulsequeue-bench
cd /tmp/pulsequeue-bench
git init
```

*(Optionally start `local-ai-dashboard` in another terminal to watch the live Orchestrator → Waves → Workers tree and streaming transcripts.)*

---

## 2. Mode A — Direct `agy` Heterogeneous MCP Wave Benchmark

Open `agy` inside `/tmp/pulsequeue-bench` and paste this prompt:

> Read `GEMINI.md`, `ARCHITECTURE.md`, and `MILESTONES.md`.
>
> Call `local_ai_status()` first to inspect all available endpoints, roles, `observed_perf`, and `mutually_exclusive_models` flags.
>
> Implement **PulseQueue** across Milestones 1, 2, and 3 by delegating work to local workers through the `local-ai-workers` MCP:
> - Submit each milestone's tasks together in a **single** `run_parallel_workers(roles=[...], tasks=[...])` call across all compatible healthy endpoints, using `weight` (`heavy`/`normal`/`light`) and intra-wave `depends_on` links as outlined in `MILESTONES.md`.
> - Run the verification gate (`python3 -m unittest discover -s tests -v`) after each milestone and resolve any failures before proceeding.
> - At the end, report what passed, any blockers, and summarize how many tasks each role executed.

---

## 3. Mode B — Async `local-ai-orchestrate` Handoff Benchmark (Zero-Token Wait)

Open `agy` inside `/tmp/pulsequeue-bench` and paste this prompt:

> Read `GEMINI.md`, `ARCHITECTURE.md`, and `MILESTONES.md`.
>
> Inspect configured roles via `local_ai_status()`, then launch an async `local-ai-orchestrate` run via a backgrounded `run_command` (`WaitMsBeforeAsync: 500`) choosing the best `--orchestrator` and `--workers` combination for my configured endpoints. Pass `--spec-file MILESTONES.md`, `--checkpoint-file .milestone-progress.md`, `--decisions-file .milestone-decisions.md`, and `--ambiguity-policy decide`, telling it to implement all 3 milestones of `ARCHITECTURE.md` using heterogeneous `run_parallel_workers` / `local-ai-wave` batches and pass all tests.
>
> End your turn immediately so you wait at zero tokens until woken up with the completion report, then run a final review of `python3 -m unittest discover -s tests -v`, `.milestone-progress.md`, and `.milestone-decisions.md`.

---

## 4. Measure Endpoint Overlap, Slot Saturation & Throughput

After the benchmark finishes, run the included analyzer against your `sessions.db`:

```bash
python3 analyze_benchmark.py --cwd /tmp/pulsequeue-bench
```

What healthy behavior looks like:
- **Multi-endpoint overlap %** > 0% (both/all configured edit endpoints running concurrently inside single `run_parallel_workers` waves rather than 0% sequential turns).
- **Fast endpoint utilization**: fast accelerator roles pick up `heavy` tasks first and execute multiple tasks while slower multi-slot endpoints finish fewer tasks without stranding tail tasks.
- **Intra-wave DAGs**: `storage-tests`, `http-api`, `cli-client`, `dag-worker-tests`, and `api-cli-tests` all appear inside the same `wave_id` with staggered `started_at` timestamps right after their `depends_on` prerequisites finish.
- **Final gate**: `python3 -m py_compile pulsequeue/*.py tests/*.py && python3 -m unittest discover -s tests -v` passes with zero failures.
