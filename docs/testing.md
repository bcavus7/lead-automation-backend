# Testing

Run from the repository root in Windows PowerShell. The suite uses a real local PostgreSQL database and mocked external services. Leave the API and worker stopped. No provider credentials are needed.

## Install the test dependencies

Create `.venv` as described in [local setup](../README.md#1-install-dependencies), then install [requirements-dev.txt](../requirements-dev.txt). It includes the runtime requirements and `pytest==9.2.0`.

```powershell
uv pip install --python .\.venv\Scripts\python.exe -r requirements-dev.txt
```

## Prepare PostgreSQL

Start the [Compose service](../docker-compose.yml) and repeat the readiness check until PostgreSQL accepts connections.

```powershell
docker compose up -d db
docker compose exec -T db pg_isready -U lead_automation -d postgres
```

Create the dedicated database once. Skip the creation command if `lead_automation_pytest` already exists. Never point the suite at `lead_automation` or `lead_automation_test`.

```powershell
docker compose exec -T db createdb -U lead_automation --maintenance-db=postgres lead_automation_pytest
docker compose exec -T db psql -U lead_automation -d lead_automation_pytest -c "SELECT current_database();"
```

Confirm the result is `lead_automation_pytest`. The test role needs permission to connect and create schemas. Pytest initializes its own tables. No `app.init_db` step is needed.

## Configure each PowerShell session

Set `TEST_DATABASE_URL` before running **any** module or collecting tests. Pytest disables dotenv loading. For the unmodified local Compose defaults, derive the test URL from the checked-in sample without printing credentials.

```powershell
$sample = Get-Content .env.example | Where-Object { $_ -like 'DATABASE_URL=*' }
$env:TEST_DATABASE_URL = ($sample -replace '^DATABASE_URL=', '') -replace '/lead_automation$', '/lead_automation_pytest'
```

For custom credentials, set the variable to a URL of the form `postgresql+psycopg://<user>:<encoded-password>@127.0.0.1:55432/lead_automation_pytest`. The port belongs to this Compose setup. Use the actual local server port if different.

## Run tests

Run the complete suite, or list the collected cases without executing them.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest --collect-only -q
```

Choose one line to run an individual module. Replace `-q` with `-vv -x` to show case names and stop at the first failure.

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_api.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_admin.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_monitoring.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_delivery.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_schema.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_config.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_llm.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_crm.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_slack.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_pipeline.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_worker.py
```

## Current coverage

The **584 collected cases** include parameterized examples. These counts describe tested behaviors and do not measure line coverage.

| Module | Cases | Behaviors |
| --- | ---: | --- |
| [Administration](../tests/test_admin.py) | 104 | Separate keys, request safeguards, inspection, password masking, credential rotation, pagination, resolution, retry eligibility, safety checks, CRM and Slack recovery, history, rollback and competing operators |
| [Monitoring](../tests/test_monitoring.py) | 16 | Admin access, empty and mixed queues, retries, leases, notification counts, schema incompatibility, sanitized failures and structured event logs |
| [Schema](../tests/test_schema.py) | 19 | Fresh, pre-lease, P3, P5 and P6 layouts, history and record preservation, unsupported versions, rollback, concurrent migration exclusion, schema isolation and action constraints |
| [Delivery](../tests/test_delivery.py) | 44 | CRM reconciliation, Slack outcomes, checkpoint failures, lease recovery, operator races, independent alerts and legacy suppression |
| [API](../tests/test_api.py) | 62 | Public health checks, key enforcement, streamed byte limits, media types, identifier bounds, legacy response compatibility, sanitized errors, persistence, duplicate races and rollback |
| [Configuration](../tests/test_config.py) | 72 | Environment selection, development defaults, process precedence, role checks, database TLS options, rejected connection overrides and secret redaction |
| [OpenAI](../tests/test_llm.py) | 175 | SDK parsing, prompt separation, normalized fields, sensitive content, byte and token limits, conflicting sender claims, neutral questions, implied benefits, short-name greetings, refusals and error classification |
| [HubSpot](../tests/test_crm.py) | 21 | Create, update, conflict recovery, omitted fields, missing email, ownership loss and errors |
| [Slack](../tests/test_slack.py) | 16 | Plain text, preview flags, blank messages, credentials, acknowledgments and errors |
| [Pipeline](../tests/test_pipeline.py) | 43 | Rule order, sanitized review categories, retry limits, checkpoint reuse, rejection of unsafe drafts and conflicting sender details before CRM, ownership and saved results |
| [Worker](../tests/test_worker.py) | 12 | Polling, due times, locking, concurrent claims, heartbeat, recovery and stale workers |

## Isolation and limits

[tests/conftest.py](../tests/conftest.py) accepts `postgresql` or `postgresql+psycopg` URLs for `localhost`, `127.0.0.1` or `::1`, the exact database name above and no query parameters. It overrides `DATABASE_URL` inside Pytest before application imports. Database tests verify the engine URL and `current_database()` before creating a unique `pytest_<uuid>` schema for each test. Real commits allow multiple sessions to see the same rows. Teardown drops that schema. A hard interruption can leave a test schema behind.

The fixtures select development, disable local file loading, remove model overrides and clear service credentials and both API keys. Configuration tests use temporary files and synthetic values to exercise both environments. API tests use synthetic keys and in-process requests. Fixtures block real HTTPX transports and restrict Python socket access while allowing PostgreSQL and local event-loop socket pairs. Integration tests use synthetic requests and mocked responses. Pipeline tests substitute service functions. Tests control retry times and lease conditions without waiting minutes.

Migration tests scope raw SQL and ORM operations to disposable schemas. They verify saved statuses, history, checkpoints, version timestamps and rollback, and use separate sessions to exercise the migration lock. The [backup and restore rehearsal](recovery.md) is a separate operational check outside Pytest. The suite does not verify live provider permissions, model accuracy, real delivery, production load or arbitrary schema drift.
