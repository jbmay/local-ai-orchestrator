# PulseQueue — Target Architecture

**PulseQueue** is a zero-dependency Python 3.10+ stdlib persistent multi-tenant job queue, cron scheduler, and DAG workflow engine backed by WAL-mode SQLite and a `ThreadingHTTPServer` REST API.

## 1. Hard Constraints
- **Python 3.10+ stdlib only** — no third-party dependencies (`pip install` must not be required).
- **Thread-safe SQLite WAL** — concurrent API requests and worker threads must share `sessions`/job state safely without `database is locked` errors (`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`) and without double-claiming jobs.
- **No lingering background servers in tests** — all HTTP/worker tests must use ephemeral `127.0.0.1:0` sockets and cleanly shut down / close all threads and DB connections in `tearDown` / `finally`.

---

## 2. Package Layout & Disjoint Module Ownership

```text
pulsequeue/
├── __init__.py       # Package version and public exports
├── models.py         # Dataclasses, enums, error types, UTC ISO time helpers
├── config.py         # JSON + env configuration loader & validation
├── cron.py           # 5-field cron expression parser & next-run calculator
├── auth.py           # Per-tenant API key authenticator + thread-safe token bucket limiter
├── storage.py        # SQLite WAL store: jobs, leases, idempotency, DLQ, workflows, metrics
├── dag.py            # Workflow DAG validation (Kahn cycle check), unlocking & failure cascade
├── worker.py         # In-process worker pool: claim loop, lease heartbeat, backoff retries
├── api.py            # ThreadingHTTPServer REST API + auth/rate-limit middleware
└── cli.py            # CLI entrypoint (`serve`, `enqueue`, `status`, `inspect`, `replay-dlq`)

tests/
├── test_cron_auth.py
├── test_storage.py
├── test_dag_worker.py
├── test_api_cli.py
└── test_stress_concurrency.py
```

---

## 3. Data Models (`pulsequeue/models.py`)
- `JobStatus`: `"queued" | "running" | "succeeded" | "failed" | "dead_letter" | "cancelled" | "skipped"`
- `WorkflowStatus`: `"running" | "completed" | "failed" | "cancelled"`
- `Job`: `job_id`, `tenant_id`, `workflow_id`, `task_key`, `queue`, `payload` (`dict`), `status`, `priority` (`int`, higher runs sooner), `attempts`, `max_attempts`, `run_after` (UTC ISO), `lease_owner`, `lease_expires_at`, `idempotency_key`, `cron_expr`, `depends_on` (`list[str]`), `result`, `error`, `created_at`, `updated_at`, `started_at`, `finished_at`.
- `Workflow`: `workflow_id`, `tenant_id`, `name`, `status`, `created_at`, `finished_at`.
- Typed exceptions: `ValidationError`, `ConflictError`, `NotFoundError`, `UnauthorizedError`, `RateLimitError`.

---

## 4. Storage & Concurrency Invariants (`pulsequeue/storage.py`)
1. **Atomic Claim (`claim_next_job(worker_id, queues, lease_seconds)`):**
   - Uses `BEGIN IMMEDIATE` transaction so two concurrent worker threads can never claim the same `job_id`.
   - Picks highest `priority` (then oldest `created_at`) where `status = 'queued' AND run_after <= now`.
   - Also reclaims expired leases (`status = 'running' AND lease_expires_at < now`) if `attempts < max_attempts` (otherwise transitions them to `dead_letter`).
2. **Idempotency Keys:**
   - Unique index on `(tenant_id, idempotency_key)` when `idempotency_key IS NOT NULL`.
   - Enqueuing a duplicate `(tenant_id, idempotency_key)` returns the existing job (`created=False`) rather than inserting a duplicate.
3. **Heartbeat / Ack / Nack:**
   - `heartbeat(job_id, worker_id, lease_seconds)` extends `lease_expires_at` only if `lease_owner == worker_id` and `status == 'running'`.
   - `ack_success(job_id, worker_id, result)` sets `status = 'succeeded'`, records `result`, and returns unlocked workflow sibling IDs (if any).
   - `nack_failure(job_id, worker_id, error, backoff_seconds)` increments `attempts`; if `attempts >= max_attempts`, sets `status = 'dead_letter'` (and marks workflow/dependents skipped via `dag.py`), else sets `status = 'queued'` and `run_after = now + backoff_seconds`.
4. **Dead-Letter Replay:**
   - `replay_dead_letter(tenant_id, job_id)` resets `status = 'queued'`, `attempts = 0`, `error = None`, `run_after = now` (raises `NotFoundError` / `ConflictError` appropriately).

---

## 5. Cron Parser (`pulsequeue/cron.py`)
- Supports standard 5-field UTC cron expressions: `minute hour dom month dow`.
- Supports `*`, `*/step`, single integers, comma lists (`1,15,30`), ranges (`1-5`), and ranged steps (`10-50/10`).
- Rejects malformed expressions with `ValidationError`.
- `next_run_after(expr: str, after: datetime) -> datetime` returns the next matching UTC minute strictly after `after`.

---

## 6. Auth & Token-Bucket Rate Limiter (`pulsequeue/auth.py`)
- Per-tenant API keys (`hmac.compare_digest` verification against `Authorization: Bearer <key>` or `X-API-Key: <key>`).
- Thread-safe token bucket per `tenant_id` (`capacity`, `refill_per_second`, injectable monotonic clock for deterministic tests).
- Raises `UnauthorizedError` (HTTP `401`) or `RateLimitError` (HTTP `429`, including `retry_after_seconds`).

---

## 7. DAG Workflow Engine (`pulsequeue/dag.py`)
- Validates workflow task specs (`task_key`, `depends_on`, unique keys, no self-dependencies, no cycles via Kahn's algorithm).
- `submit_workflow(storage, tenant_id, name, tasks)`: inserts workflow + initial jobs (`queued` when `depends_on == []`, or held in `queued` with unsatisfied dependencies / blocked until parents finish — wait: keep invariant explicit: dependent jobs carry `depends_on` and are only claimable once all `depends_on` sibling `task_key`s in that `workflow_id` have `status = 'succeeded'`).
- On failure/dead-letter of a task, transitively marks downstream dependents `status = 'skipped'` and updates `workflows.status` (`completed` when all jobs are `succeeded`, `failed` when any job reaches `dead_letter`/`failed`/`skipped` and none remain `queued`/`running`).

---

## 8. Worker Runtime (`pulsequeue/worker.py`)
- `WorkerPool(storage, handlers, worker_id_prefix, queues, concurrency, lease_seconds, poll_interval, base_backoff_seconds)`.
- Runs `concurrency` daemon threads claiming jobs, renewing leases periodically while long handlers run, executing registered `handlers[job.queue](job)`, and calling `ack_success` / `nack_failure` with exponential backoff (`base_backoff * (2 ** (attempts - 1))`).
- Supports `start()` / `stop(timeout=5.0)` for clean shutdown.

---

## 9. REST API (`pulsequeue/api.py`) & CLI (`pulsequeue/cli.py`)
- `GET /healthz` -> `200 {"status": "ok"}` (unauthenticated)
- `POST /v1/jobs` -> enqueue job (`201` created, `200` idempotent replay)
- `GET /v1/jobs/{job_id}` -> fetch job (`200` / `404` scoped to tenant)
- `GET /v1/jobs?status=...&queue=...` -> list tenant jobs (`200`)
- `POST /v1/jobs/{job_id}/replay` -> replay dead-letter job (`200` / `404` / `409`)
- `POST /v1/workflows` -> submit DAG workflow (`201` / `400`)
- `GET /v1/workflows/{workflow_id}` -> workflow status + task breakdown (`200` / `404`)
- `GET /v1/metrics` -> queue depth, counts by status, active leases (`200`)
- Errors return JSON `{"error": "...", "code": "..."}` with `400`, `401`, `404`, `409`, `429`.
- `cli.py` provides subcommands: `serve`, `enqueue`, `status`, `inspect`, `replay-dlq` (working both locally against `--db` or against `--url` + `--api-key`).
