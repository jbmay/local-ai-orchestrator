# PulseQueue — Implementation Milestones

Execute these milestones in order. Run the verification gate after each milestone before moving to the next.

---

## Milestone 1: Core Foundations (Models, Config, Cron, Auth, Storage)

### Tasks (Disjoint File Ownership)
1. **`models-and-config`** (`weight: "light"`, no deps)
   - Implement `pulsequeue/__init__.py`, `pulsequeue/models.py`, and `pulsequeue/config.py`.
   - Include all dataclasses, status enums, typed errors, UTC ISO helpers, and JSON/env config loader.
2. **`cron-parser`** (`weight: "normal"`, no deps)
   - Implement `pulsequeue/cron.py` (`validate_cron`, `next_run_after`).
   - Support `*`, `*/step`, integers, ranges, comma lists, and validation errors.
3. **`auth-ratelimit`** (`weight: "normal"`, no deps)
   - Implement `pulsequeue/auth.py` (`TenantAuth`, `TokenBucketLimiter`).
   - Constant-time key verification and thread-safe token bucket with injectable clock.
4. **`storage-core`** (`weight: "heavy"`, `depends_on: ["models-and-config"]`)
   - Implement `pulsequeue/storage.py` (`JobStore`).
   - SQLite WAL schema, `BEGIN IMMEDIATE` atomic claim, lease expiry reclaim, idempotency keys, heartbeat, ack/nack, dead-letter replay, and metrics query.
5. **`cron-auth-tests`** (`weight: "light"`, `depends_on: ["cron-parser", "auth-ratelimit"]`)
   - Implement `tests/test_cron_auth.py` covering valid/invalid cron expressions, leap/month rollover, key auth, and token bucket refill/exhaustion.
6. **`storage-tests`** (`weight: "normal"`, `depends_on: ["storage-core"]`)
   - Implement `tests/test_storage.py` covering atomic claim under thread contention, idempotency, lease expiry & DLQ transition, and DLQ replay.

### Milestone 1 Gate
```bash
python3 -m unittest discover -s tests -v
```

---

## Milestone 2: DAG Engine, Worker Runtime, REST API & CLI

### Tasks (Disjoint File Ownership)
1. **`dag-engine`** (`weight: "heavy"`, no deps)
   - Implement `pulsequeue/dag.py` (`validate_workflow_tasks`, `submit_workflow`, `on_task_finished`, `compute_workflow_status`).
   - Note: coordinate cleanly with `JobStore` methods in `pulsequeue/storage.py` (read `pulsequeue/storage.py` first; do not break Milestone 1 APIs).
2. **`worker-runtime`** (`weight: "heavy"`, no deps)
   - Implement `pulsequeue/worker.py` (`WorkerPool`).
   - Multi-threaded claim loop, periodic lease renewal for slow handlers, exponential backoff retries, graceful shutdown.
3. **`http-api`** (`weight: "heavy"`, `depends_on: ["dag-engine", "worker-runtime"]`)
   - Implement `pulsequeue/api.py` (`PulseQueueApp`, `PulseQueueServer`).
   - All `/healthz`, `/v1/jobs`, `/v1/workflows`, `/v1/metrics` routes with auth & token-bucket rate limiting and clean JSON error mapping (`400`, `401`, `404`, `409`, `429`).
4. **`cli-client`** (`weight: "normal"`, `depends_on: ["http-api"]`)
   - Implement `pulsequeue/cli.py` (`serve`, `enqueue`, `status`, `inspect`, `replay-dlq`).
5. **`dag-worker-tests`** (`weight: "normal"`, `depends_on: ["dag-engine", "worker-runtime"]`)
   - Implement `tests/test_dag_worker.py` covering cycle rejection, multi-step workflow completion, failure cascade skipping, lease renewal during slow handler, and retry backoff.
6. **`api-cli-tests`** (`weight: "normal"`, `depends_on: ["http-api", "cli-client"]`)
   - Implement `tests/test_api_cli.py` covering HTTP endpoints, tenant isolation, `401`/`404`/`409`/`429` responses, idempotent enqueue, workflow submission, and CLI subcommands.

### Milestone 2 Gate
```bash
python3 -m unittest discover -s tests -v
```

---

## Milestone 3: Scout Audit, Concurrency Stress Tests & Hardening

### Wave 1 — Read-Only Audit (`read-only` scout)
- Audit `pulsequeue/` for:
  1. Lease-expiry / double-claim edge cases under multi-thread contention.
  2. DAG dependency check consistency inside `storage.py` vs `dag.py`.
  3. Proper HTTP status codes and socket/DB cleanup in `api.py` and `tests/`.

### Wave 2 — Hardening & Stress Suite (`edit` pool)
1. **`stress-concurrency-tests`** (`weight: "heavy"`)
   - Implement `tests/test_stress_concurrency.py`: multi-thread worker contention (e.g., 8 workers claiming 100 jobs with zero duplicate completions), concurrent HTTP API enqueues + rate limits, and lease-expiry recovery under simulated stalled workers.
2. **`api-edge-hardening`** (`weight: "normal"`)
   - Fix any issues surfaced by the Wave 1 scout audit across `pulsequeue/storage.py`, `pulsequeue/dag.py`, and `pulsequeue/api.py`.
3. **`readme-docs`** (`weight: "light"`)
   - Create `README.md` documenting architecture, API routes, CLI commands, and how to run tests.

### Final Verification Gate
```bash
python3 -m py_compile pulsequeue/*.py tests/*.py && python3 -m unittest discover -s tests -v
```
