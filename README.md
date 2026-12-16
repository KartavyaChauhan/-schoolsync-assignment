# SchoolSync: Schema Registry & Clean-Table Service

SchoolSync validates AI-generated schema suggestions against raw JSONB rows, stores approved schemas as immutable versions, materializes typed clean tables in PostgreSQL 16, checks join safety against double-counting, and supports zero-downtime version activation and rollback.

## Prerequisites

- Python 3.11+
- PostgreSQL 16 (running locally with an application database and a test database)
- No Docker required

## Configuration

Copy `.env.example` to `.env` and adjust if needed:

```bash
cp .env.example .env
```

Environment variables:

- `DATABASE_URL` — PostgreSQL connection string for the service and `seed/load_seed.py`
- `TEST_DATABASE_URL` — PostgreSQL connection string for integration tests
- `BASE_URL` — Base URL where the running service is reachable (default `http://localhost:8000`)

Tenant API keys are loaded from `seed/tenants.json` (override with `TENANTS_FILE`).

## Quick Start

```bash
make setup
make migrate
make seed
make run
```

In another terminal, run all tests (unit, DB integration, and the 22 public tests):

```bash
make test
```

On Windows without `make`, run the equivalent commands using `.venv\Scripts\python.exe`:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -e .
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe seed\load_seed.py
.\.venv\Scripts\python.exe -m uvicorn schoolsync.main:app --host 0.0.0.0 --port 8000
```

### Term 2 Workflow

After Term 1 tests pass, load Term 2 raw rows and run the test suite again:

```bash
python seed/load_seed.py --term 2
make test
```

## Architecture Overview

```text
src/schoolsync/
├── config.py              # Pydantic settings from env / .env
├── logging.py             # Structured JSON logging with request_id & tenant_id
├── main.py                # FastAPI app factory & lifespan pool/worker management
├── api/
│   ├── deps.py            # Request context middleware, DB pool dependency, X-Api-Key tenant isolation
│   ├── problems.py        # RFC 9457 application/problem+json handlers
│   └── routes.py          # Versioned HTTP endpoints (/v1/tenants/{tenant}/...)
├── domain/                # Pure Python business rules (no DB dependency)
│   ├── models.py          # Schemas, enums, ColumnSpec & Approval override validation
│   ├── casting.py         # Trimming, empty_values, strict integer/decimal/boolean/date casting
│   ├── checks.py          # Column & table validation checks + decision policy
│   └── versioning.py      # Immutable version equality & change_type classification
└── db/                    # PostgreSQL persistence & bulk execution
    ├── pool.py            # psycopg3 ConnectionPool
    ├── repository.py      # Metadata queries, advisory-locked version saves, keyset pagination
    ├── builder.py         # Background build worker using psycopg COPY + atomic pointer swap
    ├── joins.py           # Set-based SQL join safety & cardinality analysis
    └── bonus.py           # Zero-downtime activate & rollback with row-loss & sum invariants
```

## API Endpoints

All endpoints require `X-Api-Key` and live under `/v1/tenants/{tenant}`:

- `POST /suggestions` — Evaluate an AI suggestion against raw rows; auto-save if `approved`
- `GET /suggestions/{suggestion_id}` — Fetch suggestion status and check results
- `POST /suggestions/{suggestion_id}/approve` — Apply human overrides, re-verify data checks, and save version
- `GET /datasets/{dataset}/versions` & `.../versions/{version}` — Inspect immutable versions and diffs
- `POST /datasets/{dataset}/builds` & `GET /jobs/{job_id}` — Enqueue (`202`) and monitor clean-table builds
- `GET /datasets/{dataset}/rows` & `.../rejected` — Keyset-paginated clean rows and rejected values
- `POST /joins/check` — Evaluate join uniqueness, match rate, and double-counting risk
- `POST /datasets/{dataset}/versions/{version}/activate` & `.../rollback` — Zero-downtime active version switching
