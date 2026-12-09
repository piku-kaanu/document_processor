# Document Processor

Production-oriented service that accepts a ZIP of contract documents (up to 1,000 files, 15 MB each), extracts a caller-supplied set of variables through a pluggable extraction client, and holds every finding for human accept or reject.

This repository is the Tech Lead (Python) assignment for Leegality, built so the same design can run for real users. Version 1 ships with a deterministic mock extractor. The extraction, storage, and worker boundaries are interfaces, so a real OCR or LLM provider, object storage, and additional workers can replace the defaults without rewriting the API or the review flow.

Version 1 is implemented. The sections below are the design that the code, tests, and Compose stack follow. Run it with the steps in [Running](#running).

## What reviewers and operators get

A caller submits one batch:

1. A ZIP archive of contract files.
2. The variable names to extract, for example `effective_date`, `expiry_date`, `governing_law`, `termination_clause`, or `security_deposit`, `monthly_rent`, `maintenance_charges`, `notice_period`.

The service stores the archive, records one document row per file, and processes documents on background workers. For each document the extractor returns one value per requested variable. A reviewer then accepts or rejects each finding. Batch and document status stay queryable for the whole lifetime of the job.

Out of scope for version 1, and described under [How the design evolves](#how-the-design-evolves): live OCR providers, editing a finding's value, full audit history, multiple roles, S3, volumes above this assignment's limits, and a multi-node scheduler. The schema and module boundaries leave room for each of them.

## Requirements traceability

| Requirement | Where it lives |
| --- | --- |
| ZIP upload, up to 1,000 documents, 15 MB each | [Ingestion](#ingestion) |
| Caller-defined variables | [API](#api) `POST /api/v1/batches` |
| Background processing | [Workers](#workers) |
| Mocked extraction API | [Extraction](#extraction) |
| Accept or reject each finding | [Review](#review) |
| Track the batch and each document | [Status model](#status-model) |
| Tests | [Testing](#testing) |
| Setup and usage | [Running](#running) |
| Design, assumptions, trade-offs, limitations | This document |
| Production incident write-up | [Production incident case study](#production-incident-case-study) |
| Frontend | Not required. OpenAPI at `/docs` is the supported interface. |

## Architecture

```mermaid
flowchart LR
  Client[Client or future UI] --> API[FastAPI]
  API --> PG[(PostgreSQL)]
  API --> Store[Storage backend]
  API --> Broker[Redis]
  Broker --> Worker[Celery worker]
  Worker --> Store
  Worker --> Extract[Extraction client]
  Worker --> PG
  Beat[Celery beat] --> Broker
  Beat --> PG
```

| Piece | Choice | Why |
| --- | --- | --- |
| API | FastAPI on Python 3.10+ (3.12 in the image) | Upload, status, and review are an HTTP API. OpenAPI is the contract for a future UI and for tests. |
| DB | PostgreSQL 16 | Transactions, row locks, and unique constraints are what keep batch status, document status, and findings aligned. |
| Queue | Redis 7 + Celery 5 | At-least-once delivery is explicit. Idempotent handlers and leases make redelivery safe. |
| Scheduler | Celery beat | Runs the lease reaper and the batch reconciler. |
| Files | Local disk behind a storage interface | Matches a single-host deploy. The interface is the swap point for S3. |
| Extractor | Mock client behind `ExtractionClient` | Satisfies the assignment and keeps provider code out of the worker. |
| Migrations | Alembic | Schema changes are versioned and applied on deploy. |
| Packaging | Docker Compose | One command brings up API, worker, beat, Postgres, and Redis. |

Document status in PostgreSQL is the source of truth. The queue delivers work. Redis does not store extraction results. Batch status is a projection of document rows, updated in the same transaction that finishes a document, and repaired by the reconciler if it ever drifts.

### Processes

| Process | Role |
| --- | --- |
| `api` | Authenticate, validate the upload, persist files and rows, enqueue work, serve status and review. |
| `worker` | Claim a document, call the extractor, write findings, finish the document. |
| `beat` | Requeue expired leases. Recompute batch counters from document rows. |
| `postgres` | System of record. |
| `redis` | Broker only. |

The API never calls the extractor and never holds a database transaction open across file or network I/O.

## Repository layout

```
document_processor/
├── README.md
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── pyproject.toml
├── alembic.ini
├── alembic/
└── app/
    ├── main.py                 # FastAPI app, middleware, routers
    ├── core/
    │   ├── config.py           # Settings from environment
    │   ├── logging.py
    │   └── security.py         # API key
    ├── api/
    │   ├── batches.py
    │   ├── documents.py
    │   ├── findings.py
    │   └── health.py
    ├── db/
    │   ├── session.py
    │   └── models.py
    ├── schemas/                # Pydantic request and response models
    ├── storage/
    │   ├── base.py
    │   └── local.py
    ├── extraction/
    │   ├── base.py
    │   └── mock.py
    ├── services/
    │   ├── ingestion.py
    │   ├── batches.py
    │   ├── review.py
    │   └── reconciliation.py
    └── workers/
        ├── celery_app.py
        ├── tasks.py            # per-document task
        └── maintenance.py      # reaper and reconciler
└── tests/
    ├── unit/
    ├── integration/
    └── conftest.py
```

## Status model

### Batch

`validating` → `queued` → `processing` → `completed` or `completed_with_errors`

`failed` is terminal when the ZIP itself is rejected or a systemic storage error aborts ingestion. `cancelled` is reserved and unused in version 1.

A batch is `completed` when every document is `extracted` or `skipped`. It is `completed_with_errors` when every document is terminal and at least one is `failed`.

### Document

`queued` → `processing` → `extracted`

Alternate terminals: `failed` (extraction error after retries, or an oversized or unreadable entry discovered during processing) and `skipped` (unsupported extension, recorded so the batch can still finish).

### Finding review

`pending` → `accepted` or `rejected`

The same decision submitted again returns the current finding. The opposite decision returns `409`. Changing a decision and editing the extracted value belong to the later audit and edit work.

### Consistency rules

These rules are the permanent fixes for the production issues in [Part 2](#production-incident-case-study). They are part of version 1, not a follow-up.

1. **Claim before work.** A worker finishes a document only by winning a conditional update:

   ```sql
   UPDATE documents
      SET status = 'processing',
          processing_token = :token,
          locked_until = now() + :lease,
          attempt_count = attempt_count + 1,
          started_at = now()
    WHERE id = :id
      AND status IN ('queued', 'processing')
      AND (locked_until IS NULL OR locked_until < now())
   RETURNING *;
   ```

   Zero rows means another worker owns the document. The task exits successfully.

2. **Fence the completion.** The write that stores findings and sets `extracted` matches `processing_token`. A late worker whose lease was stolen cannot overwrite the winner.

3. **One finding per variable.** Unique `(document_id, variable_name)`. Writes are inserts of the full variable set in one transaction, using upsert. A retry replaces values only while every finding on that document is still `pending`.

4. **Atomic batch projection.** The same transaction increments `processed_count`, `failed_count`, or `skipped_count` with SQL arithmetic and, when `processed_count + failed_count + skipped_count = total_documents`, sets the terminal batch status. Application code does not read a counter and write back `count + 1`.

5. **Snapshot the variables.** `batches.variables` is immutable after create. Workers read that snapshot, so a later request cannot change what an in-flight batch extracts.

6. **Lease reaper.** Beat returns documents still `processing` with `locked_until < now()` to `queued`, unless `attempt_count` has reached the maximum, in which case it marks them `failed`. This is what clears documents that would otherwise sit in `processing` after a worker crash.

7. **Reconciler.** Beat recounts documents by status and rewrites batch counters and batch status from those counts. Document rows stay authoritative if a counter update is ever lost.

8. **External calls sit outside transactions.** The extractor is invoked after the claim commits. Findings are written in a new short transaction.

9. **Stable mock values.** The mock seeds its RNG with the document id and the variable name. Retries return the same value, so a redelivery cannot flicker a finding.

10. **Freeze after review.** Once any finding on a document is `accepted` or `rejected`, further extraction writes for that document are rejected. Reprocessing cannot clobber a human decision.

## Data model

### `batches`

| Column | Notes |
| --- | --- |
| `id` | UUID primary key |
| `name` | Optional label |
| `status` | State machine above |
| `variables` | JSON array of `{name, description?}` captured at create |
| `total_documents` | Set when ingestion commits |
| `processed_count`, `failed_count`, `skipped_count` | Atomic counters |
| `idempotency_key` | Optional client key, unique when present |
| `request_fingerprint` | Hash of the variable snapshot plus the ZIP checksum |
| `source_archive_key` | Storage key of the original ZIP |
| `source_checksum_sha256` | SHA-256 of the uploaded ZIP |
| `error_code`, `error_message` | Population on batch failure |
| `created_at`, `updated_at`, `completed_at` | Timestamps |

Index: `(status, created_at)` for the operations list.

### `documents`

| Column | Notes |
| --- | --- |
| `id` | UUID |
| `batch_id` | Foreign key |
| `relative_path` | Path inside the ZIP, sanitized |
| `checksum_sha256` | Content hash |
| `storage_key` | Backend key |
| `media_type`, `size_bytes` | From the ZIP entry |
| `status` | State machine above |
| `attempt_count` | Incremented on each successful claim |
| `processing_token` | UUID fence |
| `locked_until` | Lease deadline |
| `dispatch_pending` | True until a broker message for this document has been published |
| `dispatch_after` | Earliest time the sweeper may publish another message |
| `error_code`, `error_message` | Last failure |
| `started_at`, `finished_at` | Timing |

Unique `(batch_id, relative_path)`. Index `(batch_id, status)` and `(status, locked_until)` for the reaper.

### `findings`

| Column | Notes |
| --- | --- |
| `id` | UUID |
| `document_id`, `batch_id` | `batch_id` denormalized for review lists |
| `variable_name` | From the batch snapshot |
| `value` | Text. Numbers and dates are canonical strings. |
| `review_status` | `pending`, `accepted`, `rejected` |
| `review_note` | Optional note supplied with the decision |
| `reviewed_at` | Null until a decision |
| `created_at`, `updated_at` | Timestamps |

Unique `(document_id, variable_name)`.

### `extraction_attempts`

One row per claim, written for diagnosis: `document_id`, `attempt`, `token`, `status`, `started_at`, `finished_at`, `latency_ms`, `error_code`. This is the minimum history needed to explain duplicates and timeouts. A general audit log of every field change is future work.

Files are not stored in PostgreSQL.

## API

Base path `/api/v1`. Mutating and data-reading routes require header `X-API-Key`. Health routes stay open for the orchestrator. Interactive schema: `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/batches` | Create a batch. Multipart: `file` (ZIP) and `payload` (JSON). |
| `GET` | `/batches` | Paginated list. Filters: `status`. |
| `GET` | `/batches/{id}` | Summary, counters, timestamps, error. |
| `GET` | `/batches/{id}/documents` | Paginated documents and their status. |
| `GET` | `/documents/{id}` | Document plus its findings. |
| `POST` | `/findings/{id}/accept` | Body optional `{ "note": "..." }`. |
| `POST` | `/findings/{id}/reject` | Body optional `{ "note": "..." }`. |
| `GET` | `/health` | Process is up. |
| `GET` | `/ready` | PostgreSQL and Redis respond. |

`POST /batches` returns `202` with the batch id as soon as ingestion commits and work is enqueued. Validation failures return `400` with a stable `error_code`. A repeated `Idempotency-Key` header returns the original batch.

### Create payload

```json
{
  "name": "Vendor contracts Q1",
  "variables": [
    { "name": "effective_date", "description": "Date the contract takes effect" },
    { "name": "expiry_date" },
    { "name": "governing_law" },
    { "name": "termination_clause" }
  ]
}
```

A JSON array of strings is also accepted and normalized to `{name}` objects. Names match `^[a-z][a-z0-9_]{0,63}$`. At least one variable, at most 50.

### Example

```bash
curl -sS -X POST http://localhost:8000/api/v1/batches \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: $(uuidgen)" \
  -F 'payload={"name":"Rent agreements","variables":["security_deposit","monthly_rent","maintenance_charges","notice_period"]};type=application/json' \
  -F "file=@contracts.zip;type=application/zip"

curl -sS http://localhost:8000/api/v1/batches/$BATCH_ID \
  -H "X-API-Key: $API_KEY"

curl -sS -X POST http://localhost:8000/api/v1/findings/$FINDING_ID/accept \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"note":"Matches the signature page"}'
```

List endpoints use `limit` (default 50, max 200) and `offset`. Responses include `total` so a client can page a 1,000-document batch without loading it at once.

### Error shape

```json
{
  "error_code": "zip_too_many_files",
  "message": "Archive contains 1204 files; the limit is 1000.",
  "details": { "limit": 1000, "actual": 1204 }
}
```

Stable codes include `unauthorized`, `zip_invalid`, `zip_slip`, `zip_too_many_files`, `zip_entry_too_large`, `zip_too_large`, `zip_no_processable_documents`, `variables_invalid`, `validation_error`, `batch_not_found`, `document_not_found`, `finding_not_found`, `review_conflict`, `idempotency_conflict`, `not_ready`. Unsupported files are skipped with document error code `unsupported_type` rather than failing the upload. Archive metadata such as `__MACOSX/` and `.DS_Store` is skipped with `ignored_metadata`.

## Ingestion

`POST /batches` streams the ZIP to a temporary file. It does not read the archive into memory.

For each entry, in order:

1. Reject directories as documents and reject names that escape the archive root (ZIP-slip).
2. Reject entries whose uncompressed size is unknown or greater than 15 MB. Running uncompressed total must stay within `MAX_UNCOMPRESSED_BYTES` (default 15 GB, the assignment ceiling).
3. Stop with `zip_too_many_files` once the file count would exceed 1,000.
4. Allow `pdf`, `docx`, `doc`, `txt`, `rtf`. Anything else becomes a `skipped` document with a reason, and does not fail the batch. A batch of only skipped or invalid entries fails ingestion.
5. Write the entry through the storage interface and insert the document row as `queued`.

Ingestion runs in the API process and is bounded by the upload. The request holds one database transaction for the batch row plus a bulk insert of document rows after all entries are stored. If anything fails, stored objects for that batch are deleted and the batch is marked `failed` (or the request errors before a batch exists, for a corrupt ZIP).

The original ZIP is retained under `source_archive_key` so an operator can re-read what was submitted. Workers read per-document objects, not the ZIP.

## Extraction

```python
class ExtractionClient(Protocol):
    def extract(
        self,
        *,
        document_id: UUID,
        storage_key: str,
        variables: list[Variable],
        timeout_s: float,
    ) -> list[ExtractedValue]:
        """Return one value per variable or raise ExtractionError."""
```

The mock client ignores file bytes (it still confirms the object exists) and returns one value per variable. The RNG seed is `sha256(document_id + variable_name)`, so retries are stable.

| Name pattern | Example value |
| --- | --- |
| `*_date`, `date_*` | ISO date inside a plausible contract range |
| `*_rent`, `*_deposit`, `*_charges`, `*_amount`, `*_fee` | Decimal string with two places |
| `notice_period` | `"30 days"`, `"60 days"`, or `"90 days"` |
| `governing_law` | A jurisdiction name |
| `*_clause`, `termination_clause` | A short fixed clause sentence from a small list |
| anything else | A short stable token `mock_<8 hex chars>` |

Configurable through environment, for tests and for incident drills:

| Variable | Default | Effect |
| --- | --- | --- |
| `MOCK_LATENCY_MS_MIN` / `MOCK_LATENCY_MS_MAX` | `20` / `80` | Simulated provider time |
| `MOCK_FAILURE_RATE` | `0` | Fraction of calls that raise |
| `MOCK_TIMEOUT_RATE` | `0` | Fraction of calls that sleep past `EXTRACTION_TIMEOUT_S` |

Production defaults never fail. Tests and the case-study drills opt in.

A real provider replaces `MockExtractionClient` and is selected with `EXTRACTION_BACKEND=mock|http`. The HTTP implementation is a stub that posts storage metadata and the variable list to `EXTRACTION_HTTP_URL` and is not wired to a live vendor in version 1.

## Workers

Celery task `process_document(document_id)`, `acks_late=True`, `reject_on_worker_lost=True`, `worker_prefetch_multiplier=1`. Soft time limit is below the hard limit, and both sit above the extraction timeout so the worker records a clean failure before the process is killed.

Task id is the document id. A second enqueue of the same document is deduplicated by the broker.

On claim:

1. Conditional update (rule 1). Exit if the claim is lost.
2. Open an `extraction_attempts` row.
3. Call `ExtractionClient.extract` with `EXTRACTION_TIMEOUT_S` (default 30).
4. On success, and only if the token still matches and no finding is reviewed: upsert all findings, set the document `extracted`, update batch counters, close the attempt.
5. On timeout or error: if attempts remain, set the document back to `queued` and retry with exponential backoff plus jitter (base 5 seconds, max 3 attempts). Otherwise set `failed` and count it on the batch.

Enqueue happens in chunks of 100 ids after ingestion commits, so a 1,000-document batch does not open one giant broker pipeline inside the request. Worker concurrency is the backpressure valve. Default is 4 child processes. Raising it increases throughput until the extractor's timeout rate climbs; the runbook says to lower it when timeouts rise.

### Lease and reconciler

| Job | Schedule | Behavior |
| --- | --- | --- |
| `reap_expired_leases` | every 30 seconds | Stolen leases return to `queued` or become `failed` at max attempts, then the requeued ids are published again. |
| `reconcile_batches` | every 60 seconds | Recount documents for batches in `queued` or `processing`, and for batches completed in the last hour. Repair counters and status. |
| `dispatch_pending_documents` | every 60 seconds | Republish queued documents whose broker message never landed. A grace period skips rows the API is still enqueueing, and `dispatch_after` stops a retry storm. |

Lease length defaults to 90 seconds, which is longer than the extraction timeout plus the database write. A healthy task finishes or fails before the reaper can see it.

## Review

`POST /findings/{id}/accept` and `/reject` update one row. Conditions:

- The finding exists.
- The document is `extracted`.
- The current `review_status` is `pending` or already equal to the requested decision.

The update is a single conditional `UPDATE ... WHERE review_status = 'pending'`. That makes two reviewers racing on the same finding safe: one wins, the other receives `409` with `review_conflict`. Review does not take a lock on the batch row.

The document detail endpoint returns findings in variable-snapshot order so a reviewer comparing documents sees a stable layout.

## Security

| Control | Behavior |
| --- | --- |
| API key | `X-API-Key` compared in constant time to `API_KEY`. Missing or wrong key returns `401`. |
| ZIP-slip | Entry names are normalized and must stay inside the batch prefix. |
| Size limits | 15 MB per entry, 1,000 files, compressed and uncompressed ceilings. |
| Content | Extensions are allow-listed. Nothing from the archive is executed or parsed as code. |
| Filenames | Stored relative paths are the sanitized archive names. Storage keys are uuids, not user paths. |
| Secrets | `API_KEY` and database credentials come from the environment. `.env` is not committed. |
| Network | Version 1 binds the API for a reverse proxy. TLS ends at that proxy. |

One shared key is the version-1 access model. Per-user identity and roles are a later change; the review routes already go through one service so a user id can be added beside `review_note` without rewriting findings.

## Configuration

Copy `.env.example` to `.env`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_KEY` | required | Shared client credential |
| `DATABASE_URL` | `postgresql+psycopg://postgres:postgres@postgres:5432/document_processor` | SQLAlchemy URL |
| `REDIS_URL` | `redis://redis:6379/0` | Celery broker |
| `STORAGE_BACKEND` | `local` | `local` in version 1 |
| `STORAGE_LOCAL_ROOT` | `/data/documents` | Volume mount |
| `MAX_DOCUMENTS_PER_BATCH` | `1000` | Assignment ceiling |
| `MAX_DOCUMENT_BYTES` | `15728640` | 15 MB |
| `MAX_ZIP_BYTES` | `16106127360` | 15 GB compressed ceiling |
| `MAX_UNCOMPRESSED_BYTES` | `16106127360` | 15 GB running total |
| `WORKER_CONCURRENCY` | `4` | Celery prefork children |
| `EXTRACTION_BACKEND` | `mock` | `mock` or `http` |
| `EXTRACTION_TIMEOUT_S` | `30` | Client timeout |
| `EXTRACTION_MAX_ATTEMPTS` | `3` | Includes the first try |
| `LEASE_SECONDS` | `90` | Claim lease |
| `LOG_LEVEL` | `INFO` | `DEBUG` in development |
| `MOCK_FAILURE_RATE` | `0` | Drill switch |
| `MOCK_TIMEOUT_RATE` | `0` | Drill switch |

## Running

Docker is the supported way to run and to deploy.

```bash
cp .env.example .env
# set API_KEY in .env

docker compose up --build
```

Compose starts Postgres, Redis, the API on port 8000, a worker, and beat. The API container applies Alembic migrations before it serves traffic.

| URL | Use |
| --- | --- |
| `http://localhost:8000/docs` | OpenAPI |
| `http://localhost:8000/api/v1/health` | Liveness |
| `http://localhost:8000/api/v1/ready` | Database and broker |

Stop with `docker compose down`. Add `-v` to drop the database volume and the document volume.

### Local Python, without rebuilding images

Requires Python 3.10 or newer, PostgreSQL, and Redis. The container image is Python 3.12. Point `DATABASE_URL` and `REDIS_URL` at `localhost` when the processes run on the host and Compose publishes the database ports.

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
alembic upgrade head

uvicorn app.main:app --reload --port 8000
celery -A app.workers.celery_app worker --loglevel=info --concurrency=4
celery -A app.workers.celery_app beat --loglevel=info
```

On macOS or Linux the virtualenv path is `.venv/bin/activate`. On Windows the worker process must use the solo pool, because Celery's prefork pool does not run there: `celery -A app.workers.celery_app worker --loglevel=info --pool=solo`. The Compose worker runs on Linux and keeps the default prefork pool.

### Deploying for users

Version 1 is a single host running Docker Compose, sized for the stated limits.

| Resource | Starting point |
| --- | --- |
| CPU | 2 vCPU for mock extraction. Add cores when a real extractor is CPU-heavy. |
| Memory | 4 GB. A 15 MB file is streamed; workers must not load the whole ZIP. |
| Disk | Document volume sized for retained files plus the retained ZIP. Worst case approaches 30 GB for one full batch if the ZIP and the extracted files overlap. Size the volume for the retention window, not for one batch. |
| Postgres | Dedicated volume. Daily logical backup via `pg_dump`. |
| Proxy | Caddy or nginx in front, TLS, `client_max_body_size` at least the ZIP ceiling, proxy read timeout above the longest upload. |

Compose publishes Postgres on `localhost:5432` and Redis on `localhost:6379` so tests and a host-run API can reach them. A locked-down server should remove those two port mappings and expose only the TLS proxy in front of the API. Postgres and Redis stay on the Compose network either way.

Operational habits that match the design:

- Watch documents stuck in `processing` longer than two lease intervals. The reaper should clear them; a growing count means workers are dying faster than leases expire, or the extractor is slower than `LEASE_SECONDS`.
- Watch `failed` rate and extraction latency. If timeouts rise, lower `WORKER_CONCURRENCY` before raising the timeout.
- Poll batch status from clients on a backoff of several seconds. Counters are current as of the last committed document; the reconciler closes any gap within a minute.
- Keep `MOCK_FAILURE_RATE` and `MOCK_TIMEOUT_RATE` at `0` for real traffic.
- Rotate `API_KEY` by setting the new value and restarting the API. Version 1 has no second active key.

## Observability

- Structured JSON logs on stdout. Every line from a request or a task carries `request_id`, and when known `batch_id` and `document_id`.
- Access log for each HTTP request: method, path, status, duration.
- Worker log for each attempt: document id, attempt, latency, outcome.
- Readiness failure returns `503` so an orchestrator can stop sending uploads while workers drain.
- A future Prometheus exporter can count the same outcomes. Version 1 stays with logs plus the SQL below so the deploy has no extra moving parts.

Useful checks:

```sql
-- Documents that should have been reaped already
SELECT id, batch_id, attempt_count, locked_until
FROM documents
WHERE status = 'processing' AND locked_until < now() - interval '2 minutes';

-- Batch projection drift
SELECT b.id, b.status, b.processed_count, b.failed_count, b.skipped_count,
       count(*) FILTER (WHERE d.status = 'extracted') AS extracted_actual
FROM batches b
JOIN documents d ON d.batch_id = b.id
WHERE b.status IN ('processing', 'queued', 'completed', 'completed_with_errors')
GROUP BY b.id
HAVING b.processed_count <> count(*) FILTER (WHERE d.status = 'extracted');
```

## Testing

Pytest. Integration tests use PostgreSQL and Redis from `docker compose`, with Celery `task_always_eager` so a test exercises the real task function without a separate worker. Lease, reaper, and reconciler tests call those functions directly.

| Area | What it proves |
| --- | --- |
| ZIP validation | Path traversal, too many files, oversized entry, unsupported type, empty archive |
| Ingestion | Document count, checksum, storage key, batch left `queued` |
| Mock extractor | One value per variable, stable across two calls, failure and timeout flags |
| Claim | Second claim of a locked document is a no-op |
| Completion fence | Stale token does not write findings or counters |
| Findings | Unique variable, full set in one transaction, no write after review |
| Batch rollup | Last document flips the batch; failures produce `completed_with_errors` |
| Reaper | Expired lease returns to `queued`; max attempts become `failed` |
| Reconciler | Hand-broken counters are repaired |
| Review | Accept, reject, repeat is idempotent, opposite decision conflicts |
| API | Auth, idempotency key, pagination, 404 and 400 shapes |

```bash
docker compose up -d postgres redis
pytest
```

The suite is the definition of done for each phase. A phase is finished when its tests pass and the existing suite stays green.

## Implementation plan

The service was built in this order. Each phase stayed deployable on top of the previous one, and a phase was finished only when its tests passed.

### Phase 0 — Skeleton

- `pyproject.toml` with FastAPI, Uvicorn, SQLAlchemy 2, Alembic, Psycopg, Celery, Redis, Pydantic Settings, Pytest, HTTPX.
- Package layout above, settings object, JSON logging, `/health` and `/ready`.
- `Dockerfile` and `docker-compose.yml` with healthchecks.
- `.env.example` and `.gitignore`.

### Phase 1 — Schema

- SQLAlchemy models and the first Alembic revision for `batches`, `documents`, `findings`, `extraction_attempts`.
- Constraints and indexes from [Data model](#data-model).

### Phase 2 — Storage and ingestion

- `Storage` protocol and local backend.
- Streaming ZIP validator and ingestion service.
- `POST /batches` and idempotency.
- Unit tests for hostile ZIPs and an integration test for a small valid archive.

### Phase 3 — Extractor

- `ExtractionClient`, mock implementation, seeded values, failure and timeout switches.
- Unit tests for stability and for each name pattern.

### Phase 4 — Worker

- Celery application and `process_document`.
- Claim, fence, upsert, retries, batch counter update.
- Tests for double claim, stale token, and the last-document completion race (two transactions finishing together).

### Phase 5 — Read API

- List and detail endpoints, pagination, status filters.
- Integration test that uploads, runs the eager task, and reads per-document results.

### Phase 6 — Review

- Accept and reject.
- Tests for idempotency, conflict, and the freeze that blocks a later extraction write.

### Phase 7 — Maintenance jobs

- Reaper and reconciler, beat schedule.
- Tests that expire a lease and that repair a drifted counter.

### Phase 8 — Hardening

- API key, error codes, request id, upload limits at the proxy and the app.
- Full suite against Compose Postgres and Redis.
- Smoke script: build, up, upload a fixture ZIP, poll until terminal, accept one finding.

### Phase 9 — Case study artifacts

- Keep the case study in this README current with the controls that were actually implemented.
- Add a short comment in the worker module pointing at the claim, fence, and reconciler so a reader can map each incident to code.

## Assumptions

- One organization shares one API key. Callers are trusted once they hold it. Abuse isolation between tenants is out of scope.
- Variable values are text. The mock does not return structured JSON, bounding boxes, or page references. A future provider can add columns without changing the review state machine.
- "Processed" for a document means the extractor returned and findings were committed, or the document was skipped or failed. It does not mean a reviewer has finished.
- Unsupported files inside an otherwise valid ZIP are skipped and listed, because failing a 1,000-file batch for one `.ds_store` entry is worse for a user than reporting that file as skipped.
- The mock does not read document contents. Demos and tests still show end-to-end batch, status, and review behavior. Real extraction is a new client, not a new pipeline.
- At-least-once task delivery is acceptable because completion is idempotent and fenced.
- Batch counters may lag the true document states by one reconciler interval after a crash. They do not lag after a normal commit.
- English variable names and Latin filenames are the tested path. ZIP entry names are handled as UTF-8 with a CP437 fallback, which is what most ZIP writers emit.
- A single Compose host meets the assignment volume. Horizontal workers are possible because claims are conditional; we do not require them for 1,000 mock documents.
- Reviewers poll. Version 1 has no webhooks and no server-sent events.
- Clocks on API, workers, and Postgres are NTP-synchronized. Lease math uses database `now()`, not the application clock.

## Trade-offs

| Decision | What we gain | What we give up |
| --- | --- | --- |
| FastAPI, no server-rendered UI | A stable contract and a smaller system to operate | Reviewers need `curl`, a generated client, or a later UI |
| Celery rather than a thread pool inside the API | Crash isolation, retries, and a concurrency cap | Redis and a worker process to run |
| Prefetch 1 and modest concurrency | Predictable load on the extractor and the database | A large batch takes longer than a fully parallel burst |
| Document row is the source of truth, batch row is a projection | Status drift is detectable and repairable | A hot batch row updates once per finished document |
| Unique finding per document and variable | Duplicates cannot persist | A second legitimate value for the same variable needs the future edit model, not a second row |
| Seeded mock | Retries do not change answers under review | The mock is not a realism test of OCR quality |
| Shared API key | Deployable access control in one step | No per-reviewer attribution |
| Local disk | Simple, fast, no cloud account | No durability beyond the host volume. Backups are an operator task. |
| Skip unknown extensions | Valid contracts still finish | A misnamed PDF is skipped until someone re-uploads it |
| Reaper plus fence | Crashed workers cannot leave documents stuck or double-write | A lease shorter than a real provider's runtime would cause needless retries. Lease stays above the timeout. |
| Counters in the completion transaction | Batch status matches documents at commit time | A 1,000-way completion stampede serializes briefly on one batch row. Acceptable at this volume; the reconciler-only mode is the later scale step. |

## Known limitations

- The extractor does not read the contract. Values are synthetic.
- Findings cannot be edited, and a decision cannot be reversed.
- There is no per-user audit trail. `extraction_attempts` records worker attempts only.
- One API key, no roles, no per-batch ownership.
- No object-storage backend is shipped. A disk failure loses files unless the volume is backed up.
- No authentication integration (OIDC, SSO).
- No webhooks, no UI, no bulk accept.
- No distributed scheduler beyond "run more Celery workers against the same broker". Beat must run as a single replica.
- Highest tested design point is 1,000 documents of 15 MB. Larger inputs are rejected on purpose.
- HTTP extraction is a seam, not a certified integration.
- Idempotency keys are stored on the batch row and never expire in version 1.
- Failed documents are not auto-retried after the batch reaches `completed_with_errors`. An operator re-uploads or a later admin action requeues them. Version 1 keeps that action out of the API to avoid surprise reprocessing.
- Time zones: timestamps are UTC.

## How the design evolves

Each item maps to a seam that version 1 already keeps. None of this is required to ship the assignment.

| Future requirement | Evolution |
| --- | --- |
| Real extraction or OCR | Implement `ExtractionClient` for the vendor. Store provider request ids on `extraction_attempts`. Keep the claim, timeout, and idempotent write path. Add per-provider concurrency and a circuit breaker in the client, because a real provider is the system the case study shows falling over. |
| Editing findings | Allow a new value only from `pending`, or from `accepted` with a new `finding_revisions` row. Do not relax the unique key. Editing creates a revision; the current row stays the one reviewers see. |
| Audit history | Append-only `audit_events (actor, action, entity, before, after, at)` written in the same transaction as review and edit. Version 1's attempt table is the pattern: history beside the row, not buried in logs. |
| Multiple reviewers and roles | Put `actor_id` on the review update. Add `users` and a role check in one dependency (`submitter`, `reviewer`, `admin`). Unique review update stays as it is, so two reviewers still cannot both accept. |
| Persistent object storage | Add `S3Storage` with the same `put/get/delete`. Store keys already in use. Move the ZIP and documents off the node. Serve review downloads with signed URLs. |
| Higher volume | Stop updating the batch row on every document and let the reconciler own batch status, or shard counter updates. Partition `documents` and `findings` by `batch_id` only if a single table's indexes show it. Put a rate limit per API key on `POST /batches`. |
| Distributed workers | Run more Celery workers. Keep a single beat replica. Move the broker to a managed Redis if the host is no longer the only failure domain. Claims stay correct across workers because they are conditional updates. |
| More formats and rules | Extend the allow-list. Add an optional `rules` object on the variable snapshot (pattern, required, currency) and validate mock or provider output against it before commit. Invalid output fails the document with `error_code = validation_failed` rather than storing a finding the reviewer cannot trust. |

The step that should happen first in a real deployment, after version 1 is stable, is the HTTP extraction client with a concurrency cap and a circuit breaker. That is the change that turns the mock into a system other people depend on, and it is the change that reintroduces the timeout and duplicate risks in the case study if the worker rules are bypassed.

## Production incident case study

The incidents below were reported against a deployment of this kind of pipeline. The causes are the failures version 1 is built to avoid. The "Where version 1 answers it" line points at the control in this design. Investigation and mitigation steps are what an on-call engineer does when a running system still shows the symptom, including a build that pre-dates these controls.

### 1. Large batches take much longer to complete

**Likely causes**

- Every document is dispatched at once and each worker calls the extractor with no global cap, so the extractor slows down and every call waits on the slow path.
- Celery's default prefetch lets a worker reserve more tasks than it can run, so other workers sit idle while one worker holds the rest of the batch.
- The API unpacks the whole ZIP before it returns, so the clock starts long before any document is queued.
- Each completion does a read-modify-write of the batch row, and lock waits dominate once hundreds of documents finish together.
- Missing index on `(batch_id, status)` turns status polls into sequential scans while the batch is busiest.
- Document bytes are loaded from the database large-object store instead of the filesystem.

**How to validate**

- Plot extractor latency and in-flight calls against batch size. A latency climb that tracks concurrency points at the provider. A flat provider latency with a long queue age points at too few workers or prefetch imbalance.
- `celery inspect active` and reserved counts. Reserved tasks far above concurrency means prefetch is holding the batch.
- `pg_stat_statements` and `pg_locks` during a large batch: lock waits on `batches`, sequential scans on `documents`.
- API request logs: time spent inside `POST /batches` versus time until the first document leaves `queued`.

**Immediate mitigation**

- Lower worker concurrency until extractor latency returns to its baseline.
- Set `worker_prefetch_multiplier=1` and restart workers between batches.
- Ask clients to submit the largest jobs off peak and to poll less often.
- Add the `(batch_id, status)` index concurrently if it is missing.

**Permanent remediation**

- Cap concurrency at the worker and, for a real provider, with a client-side limit shared across workers.
- Stream ingestion and enqueue in chunks after the request has committed.
- Keep completion transactions to a single atomic counter update.
- Keep files in object storage.
- Autoscale workers on queue age only when the extractor has spare capacity. Adding workers into an overloaded extractor makes the batch slower.

**Risks**

- Cutting concurrency extends wall-clock time for healthy batches. Record the previous setting and restore it once latency is normal.
- A shared client limit can stall every tenant because one tenant submitted a large batch. Later, make the limit per batch as well as global.

**Assumptions.** The extractor is the scarce resource. The database is sized for 1,000 small transactions and becomes the scarce resource only if the handler holds transactions open across the extract call.

**Where version 1 answers it.** Default concurrency 4, prefetch 1, chunked enqueue, streaming ZIP intake, atomic counter update, files outside Postgres.

### 2. Some documents stay in `processing` indefinitely

**Likely causes**

- The worker sets `processing`, then the process is killed (deploy, OOM, host loss) and nothing sets the row back.
- The task is acknowledged before the work finishes, so the broker will not redeliver, and there is no reaper.
- The extractor call has no timeout and the worker blocks forever.
- An exception path logs and returns without updating status.
- A database session is left `idle in transaction`, the row lock looks like progress, and the request never commits.

**How to validate**

- Query `status = 'processing'` and `started_at` or `locked_until` older than the timeout.
- Match those ids to worker logs and to orchestrator restart events.
- Check broker acknowledgement settings (`acks_late`, visibility timeout) and whether a result exists without a corresponding terminal row.
- `pg_stat_activity` for idle transactions touching `documents`.

**Immediate mitigation**

- Restart workers so in-memory hangs die.
- For rows older than a safe threshold, set `queued` where `attempt_count` is low and `failed` where retries are exhausted. Do this with a conditional update on status and timestamp so a live worker is not clobbered if it is still inside its lease.
- Confirm the extractor client timeout is set, and set it if it is missing.

**Permanent remediation**

- Lease column plus reaper.
- `acks_late` and `reject_on_worker_lost`.
- Hard and soft task time limits above the client timeout.
- Every exit path, including timeout and unexpected exception, writes `queued` or `failed`.
- Alert when any document is `processing` past two lease intervals.

**Risks**

- A reaper interval shorter than real extractor runtime requeues work that is still running. The completion fence prevents the slow worker from writing after it loses the lease, at the cost of a wasted call. Size the lease from the timeout, not from the average.
- Manual SQL that sets `queued` without a token check can create a second live attempt. Prefer the reaper's conditional update.

**Assumptions.** Process death is routine during deploys. A design that needs every worker to exit cleanly will leave stuck rows.

**Where version 1 answers it.** `locked_until`, `processing_token`, reaper, client timeout, Celery late ack and time limits.

### 3. The extraction service times out more often

**Likely causes**

- Retry storms. Timed-out calls are retried immediately, which adds load to a service that is already missing its deadline.
- No jitter, so many documents time out together and retry together.
- Connection pools in the client are larger than the provider can accept.
- Document size grew toward 15 MB and the provider's processing time now exceeds a timeout that was tuned on small files.
- Workers were scaled up after incident 1 without a matching provider scale-up.

**How to validate**

- Timeout rate by minute, by batch, and by file size.
- Provider-side in-flight requests and CPU, if that telemetry exists. Client-side, the count of outstanding `extract` calls.
- Distribution of `attempt_count`. A rising timeout rate with rising attempts is a retry storm.
- Whether timeouts correlate with a deploy of either service.

**Immediate mitigation**

- Reduce worker concurrency.
- Pause the queue (`celery control cancel` / stop consuming) if the provider is unavailable, and resume when a single-document probe succeeds.
- Temporarily raise the client timeout only when the provider is slow and under capacity. Raising it while the provider is overloaded keeps workers occupied longer and deepens the pile-up.

**Permanent remediation**

- Exponential backoff with jitter, and a small attempt budget.
- A circuit breaker in the extraction client: after a threshold of timeouts, fail fast for a cool-down instead of occupying workers.
- Separate connection pool and concurrency limit for extraction.
- Timeout below the Celery soft limit so the failure is recorded by application code.
- Load-test at 1,000 documents before raising concurrency defaults.
- Idempotency key sent to the provider so its retries do not create a second extraction on their side.

**Risks**

- An open circuit fails documents that would have succeeded on a slightly longer wait. Prefer failing the attempt and retrying after cool-down over blocking the worker.
- A longer timeout increases how long a wedged call holds a concurrency slot. Move the timeout with the lease, or the reaper will steal live work.

**Assumptions.** Timeouts here are overload or too-tight deadlines, not a provider bug that returns success slowly and incorrectly. Confirm with one traced call before changing limits.

**Where version 1 answers it.** Attempt budget, jittered backoff, client timeout, concurrency cap. The circuit breaker ships with the first real HTTP client, where it has a failure signal worth tripping on. The mock stays available unless a drill sets `MOCK_TIMEOUT_RATE`.

### 4. Some documents were processed more than once

**Likely causes**

- At-least-once delivery with a handler that always inserts new findings.
- The broker visibility timeout is shorter than processing, so a second worker starts while the first is still extracting.
- The reaper requeues a document whose worker is still alive.
- A manual retry enqueues another task without checking status.
- Retries generate a new random extraction, so the two runs disagree and both are stored.

**How to validate**

- `SELECT document_id, variable_name, count(*) FROM findings GROUP BY 1, 2 HAVING count(*) > 1`.
- Overlapping `extraction_attempts` for one document (two rows with overlapping `started_at`/`finished_at`).
- Worker logs for the same document id on two hosts at the same time.
- Broker redelivery metrics versus `attempt_count`.

**Immediate mitigation**

- Stop the extra consumers.
- For each duplicated variable, keep the row tied to the latest fenced attempt and hide or delete the others after confirming a reviewer has not acted on both. If both were reviewed differently, escalate that document instead of deleting.

**Permanent remediation**

- Conditional claim and completion fence.
- Unique `(document_id, variable_name)` and upsert.
- Acknowledge the task only after the completion transaction commits (`acks_late`).
- Seed or persist provider outputs so a retry does not invent a new value.
- Task id equal to the document id so a duplicate enqueue is ignored.

**Risks**

- A unique constraint without an upsert path turns a harmless retry into a failed task and a stuck document. The handler must catch the conflict and re-read.
- Deleting duplicate findings in production can remove the value a reviewer already accepted. Check `review_status` before any cleanup.

**Assumptions.** "More than once" means overlapping execution or duplicate stored findings, not a legitimate second batch containing the same file. Same content in two batches is two documents.

**Where version 1 answers it.** Claim, token fence, unique findings, seeded mock, task id = document id, late ack.

### 5. The database is under heavier load

**Likely causes**

- The extraction HTTP call runs inside an open transaction, holding a connection and row locks for the whole provider latency.
- Clients poll full document lists several times a second. Each poll runs an unindexed count.
- Status is written repeatedly for the same document ("still processing" heartbeats on the hot row).
- File bytes stored in `bytea` inflate the table and the WAL.
- Connection pools on API and workers sum to more than Postgres `max_connections`.
- Autovacuum cannot keep up with the update rate on `documents`.

**How to validate**

- `pg_stat_statements`: top statements by total time.
- `pg_stat_activity`: sessions `idle in transaction`, and sessions waiting on locks.
- WAL rate and table bloat on `documents` and `findings` during one large batch.
- Access logs: request rate to the batch detail endpoint.

**Immediate mitigation**

- Restart or kill idle-in-transaction sessions that are older than the extraction timeout.
- Ask clients to back off polling.
- Cap pool sizes so API plus workers stay under `max_connections` with headroom for migrations and an operator session.

**Permanent remediation**

- Commit the claim, call the extractor, open a new transaction to finish.
- Paginate every list. Index the filters those lists use.
- Write status on transition only, not on a heartbeat. The lease is a timestamp set once at claim.
- Keep files out of the database.
- Size pools explicitly in configuration.
- Let the reconciler own batch status if the per-document counter update shows up as the top lock in `pg_stat_statements` after the volume grows.

**Risks**

- Killing idle transactions rolls back the claim and causes a retry. That is safe only once completion is idempotent.
- A smaller pool queues requests in the app. Surface pool-timeout errors in the API logs so they are not mistaken for database outages.

**Assumptions.** The load is proportional to batch activity and polling, not to a missing vacuum or a runaway analytical query from another system. Confirm `pg_stat_activity` before changing pool sizes.

**Where version 1 answers it.** Short transactions, no bytea, indexes for status and reaper queries, transition-only writes, paginated reads.

### 6. Batch status does not match the documents

**Likely causes**

- Batch status is set to `completed` when enqueue returns, not when documents finish.
- Two workers finish the last two documents, each reads `remaining = 1`, and each writes a non-terminal status.
- The document update commits and the batch update rolls back, or the reverse.
- The reaper changes a document and never touches the batch counters.
- The UI caches the batch payload.

**How to validate**

- Compare counters to `GROUP BY status` on `documents` for the reported batch ids.
- Read application logs around the moment the batch flipped, and see whether the flip is tied to "enqueue finished" or "last document finished".
- Reproduce with a test that completes two documents in overlapping transactions.

**Immediate mitigation**

- Run the reconciler SQL by hand for the affected batches and correct `status` and counters from document rows.
- Tell reviewers to use the document list, which is authoritative, until the projection is repaired.

**Permanent remediation**

- Treat document rows as the source of truth.
- Update counters with a single `UPDATE batches SET processed_count = processed_count + 1 ...` in the same transaction as the document's terminal transition, and set batch status in that statement when the sum equals `total_documents`.
- Run the periodic reconciler for in-flight batches and for recently finished ones.
- Define the client contract: counters are exact after a commit, and repaired within one reconciler interval after a crash.

**Risks**

- A reconciler that marks a batch complete while a document is still `queued` has a bug in its terminal-status set. Test that `processing` and `queued` are not terminal.
- Recomputing from scratch on a very large table is itself load. Limit the reconciler to open batches and to batches completed inside a recent window.

**Assumptions.** `total_documents` is correct at the end of ingestion. If ingestion under-counts, the batch would complete early. Ingestion sets `total_documents` from the number of rows inserted in the same transaction.

**Where version 1 answers it.** Same-transaction atomic counters, completion predicate in SQL, reconciler, ingestion setting `total_documents` from the insert.

### 7. Reviewers see missing, duplicate, or inconsistent findings

**Likely causes**

- Duplicate processing stored two values, and the reader has no rule for which one wins.
- The worker inserted findings one variable at a time and crashed, so the document is `extracted` with a partial set. Or it inserted findings and crashed before marking `extracted`, and the retry inserted a second partial set.
- The mock or the provider is non-deterministic, so a retry changed the value under a reviewer who had the page open.
- A second run overwrote a finding the reviewer had already accepted.
- The variable list used at extract time differed from the list the reviewer thinks they submitted.
- A read replica served the review screen and lagged the primary.

**How to validate**

- For each reported document, compare `count(findings)` to `jsonb_array_length(batches.variables)`.
- Look for duplicate `(document_id, variable_name)` and for values that differ across attempts.
- Check `review_status` on any row a cleanup would remove.
- Confirm the review API reads the primary.

**Immediate mitigation**

- Stop retries against documents that already have a non-pending finding.
- For unreviewed documents with a partial set, requeue extraction.
- For unreviewed duplicates, collapse to the fenced attempt's value.
- Leave reviewed conflicts for a person to decide.

**Permanent remediation**

- Write every variable's finding and the `extracted` status in one transaction.
- Unique constraint and upsert.
- Immutable variable snapshot on the batch.
- Deterministic mock seed, and store the provider payload on the attempt for a real client.
- Refuse extraction writes once any finding is reviewed.
- Serve review reads from the primary.

**Risks**

- Refusing writes after review means a bad extraction cannot be refreshed until an explicit "reopen" exists. Version 1 accepts that and requires a new batch if the values are wrong.
- Upserting over `pending` findings is safe. The completion fence must also check review status so a delayed transaction does not upsert after a fast reviewer.

**Assumptions.** Inconsistency means disagreement between stored rows, or between stored rows and the requested variable list. It does not mean the mock value is factually wrong about a contract: the mock never read the contract.

**Where version 1 answers it.** Transactional full-set write, unique key, snapshot variables, seeded values, review freeze, primary reads.

### Case-study map

| Symptom | First check | Control in this design |
| --- | --- | --- |
| Slow large batches | Extractor latency vs queue age vs prefetch | Concurrency, prefetch 1, chunked enqueue, short transactions |
| Stuck `processing` | `locked_until` in the past | Lease, reaper, timeouts, late ack |
| Rising extractor timeouts | In-flight calls and attempt counts | Attempt budget, backoff with jitter, concurrency cap |
| Double processing | Duplicate findings, overlapping attempts | Claim, fence, unique key, stable task id |
| Database load | `pg_stat_statements`, idle transactions | I/O outside transactions, indexes, no file bytes in SQL |
| Batch status drift | Counters vs `GROUP BY status` | Atomic counter update and reconciler |
| Bad findings | Finding count vs variable snapshot | One transaction, upsert, snapshot, review freeze |

## Submission contents

When implementation finishes, the archive contains:

- This README (setup, usage, design, assumptions, trade-offs, limitations, evolution, and the case study).
- Source under `app/` and tests under `tests/`.
- `Dockerfile`, `docker-compose.yml`, `.env.example`, Alembic revisions.
- A fixture ZIP used by tests and by the smoke script.

No secrets, no real contracts, and no `.env`.
