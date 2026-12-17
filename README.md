# Lead Automation Backend

This Python backend turns incoming inquiries into classified records, draft replies and alerts for operators. It supports a shared business policy per deployment. Teams can adjust routing without changing pipeline code. **Replies remain drafts and are never sent automatically.**

[Run the synthetic demo](docs/acceptance.md#run-the-demonstration) · [Plan a client rollout](docs/client-onboarding.md) · [Review limitations](docs/limitations.md)

## Engineering highlights

- **Stack:** Python, FastAPI, PostgreSQL, SQLAlchemy, Pydantic, OpenAI Responses API, HubSpot CRM, Slack Webhooks, HTTPX, Pytest, Docker and GitHub Actions.
- **Reliability:** Durable background processing, concurrent job claiming, bounded retries, duplicate detection and delivery checkpoints.
- **Local verification:** 631 automated tests passed in the final acceptance run, including all six [synthetic demonstration scenarios](docs/acceptance.md).
- **Workload rehearsal:** 100 synthetic inquiries processed with no failed or stranded claims using mocked providers and isolated PostgreSQL data. See [measured local results](docs/testing.md#synthetic-workload).

## Verified CI/CD and staging

GitHub Actions passed on both the [pull request](https://github.com/bcavus7/lead-automation-backend/actions/runs/49909909956) and [merged main branch](https://github.com/bcavus7/lead-automation-backend/actions/runs/49910449389). Each run tested the backend with Python 3.13.5 and disposable PostgreSQL 18 on Ubuntu 24.04, ran the offline rollback tests, and built and inspected the Docker image. Both runs skipped AWS publication and deployment.

An [earlier staging release](https://github.com/bcavus7/lead-automation-backend/actions/runs/49902305582) published an immutable image to Amazon ECR. AWS Systems Manager (SSM) delivered its verified digest to EC2, where Docker Compose ran migrations and checked the API, database, webhook, deduplication and worker. The [rollback drill](https://github.com/bcavus7/lead-automation-backend/actions/runs/49906611357) intentionally failed the candidate. The previous image passed verification again, and CI correctly reported the failed deployment.

Normal CI runs without AWS. A push to `main` can publish only with `ECR_PUBLISH_ENABLED=true`. Staging deployment and manual rollback drills also require `STAGING_DEPLOY_ENABLED=true`. Both switches were reported disabled at handoff. Staging used an internal network and synthetic provider credentials. Production hosting and live provider behavior remain unverified.

See [deployment controls and AWS reactivation](docs/deployment.md#deployment-controls) for the procedure to recreate staging. The rebuild instructions have not been independently rehearsed.

## How it works

1. **Intake.** FastAPI authenticates webhook requests and saves inquiries in PostgreSQL. A repeated source and external ID returns the existing record.
2. **Analysis.** A separate worker leases eligible records, sends selected fields to OpenAI, and checks structured results, contact attribution and draft safety.
3. **Routing.** [Business rules](docs/architecture.md#business-rules) determine human review, spam suppression, HubSpot contact synchronization and Slack notifications. PostgreSQL stores retries and delivery checkpoints.
4. **Operations.** A private administrative API provides review, manual resolution, eligible retries, action history and queue monitoring.

For reliable intake, put the customer's request in `raw_payload.message` and sender details in `raw_payload.contact`. The worker selects recognized fields for OpenAI and leaves the stored payload unchanged. [AI safety checks](docs/architecture.md#ai-input-and-output) can send a valid webhook submission to human review before any CRM update.

**Safe evaluation.** The [demonstration](docs/acceptance.md) uses synthetic inquiries, real PostgreSQL transactions and mocked providers. The local setup below starts actual services. Keep development on loopback. Any webhook key holder can retrieve stored customer data by repeating identifiers. Running the worker can transfer data externally and incur charges.

## Prerequisites and stack

The backend uses Python 3.11+ features, FastAPI and Uvicorn, Pydantic, SQLAlchemy with psycopg, PostgreSQL, python-dotenv, the OpenAI SDK, and HTTPX. The checked development environment uses Python 3.13.5. Runtime versions are pinned in [requirements.txt](requirements.txt).

The instructions below use **Windows PowerShell** from the repository root, `uv` on PATH, Python 3.13, and Docker Desktop with Docker Compose. Compose runs PostgreSQL 18 only. The API and worker run on the host. The shell, virtual environment location, and host ports are local conventions.

## Local setup

### 1. Install dependencies

```powershell
if (-not (Test-Path .\.venv\Scripts\python.exe)) {
    uv venv --python 3.13 .venv
}
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
```

The commands use the virtual environment directly. For development with Pytest, [install the development requirements](docs/testing.md) instead of running the last line.

### 2. Configure the environment

```powershell
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
}
```

Edit the ignored `.env` locally. The [example](.env.example) matches a fresh Compose database. [Configuration](app/config.py) defaults to `development`. Process variables take precedence over local file values, even when set to an empty string. This also applies to `${NAME}` references in the file. Restart the affected process after configuration changes.

| Variable | Used for |
| --- | --- |
| `APP_ENV` | Set in the process environment. Accepts `development` (default) or `production`. Other names prevent startup. |
| `DATABASE_URL` | Required by the API, worker and schema initializer. Use `postgresql+psycopg://<user>:<encoded-password>@127.0.0.1:55432/lead_automation` for this Compose setup. |
| `WEBHOOK_API_KEY` | Shared secret for `POST /webhooks/inquiries`. Send it in the `X-API-Key` header. |
| `ADMIN_API_KEY` | Optional shared operator secret for `/admin/inquiries` and [monitoring](docs/operations.md#monitoring-and-alerts). Send only in `X-Admin-API-Key`. |
| `OPENAI_API_KEY` | Worker analysis when valid results are unavailable. |
| `OPENAI_MODEL` | Defaults to `gpt-4.1-mini` when missing or blank. |
| `HUBSPOT_ACCESS_TOKEN` | Looking up, creating and updating HubSpot contacts. Supply contact read and write access. |
| `SLACK_WEBHOOK_URL` | HTTPS incoming webhook on `hooks.slack.com` or `hooks.slack-gov.com` with a path of the form `/services/<team>/<channel-or-bot>/<secret>`. Treat the whole URL as a secret. |
| `TEST_DATABASE_URL` | Pytest only. Set it in the shell for the separate `lead_automation_pytest` database. |
| `BUSINESS_*` | Optional [routing settings](docs/architecture.md#business-rules) for confidence, review intents, CRM eligibility and ordinary alert urgency. |

#### Generate a webhook key

For local development, run this once after creating `.env`. It writes a URL-safe key generated from 32 random bytes to the ignored file without displaying it. It leaves an existing nonempty value alone.

```powershell
.\.venv\Scripts\python.exe -c "import secrets; from dotenv import dotenv_values, set_key; dotenv_values('.env').get('WEBHOOK_API_KEY') or set_key('.env', 'WEBHOOK_API_KEY', secrets.token_urlsafe(32))"
```

Keys must contain at least 32 printable ASCII characters without spaces. Never commit a key or put it in a URL. Give it only to trusted senders through a secure channel. Restart the API after configuration changes. In development, a missing or invalid server key disables webhook intake with `503`. Health checks remain public.

#### Enable operator access

Leave `ADMIN_API_KEY` empty for intake only. To enable local review, generate a separate key with the same length and character rules. Run this once in the PowerShell window that will launch the API. It supplies a process override without printing it.

```powershell
$env:ADMIN_API_KEY = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

The API rejects identical nonempty keys at startup. A missing or invalid admin key disables administrative requests with `503` while ordinary intake remains available. Use a secret manager to share the operator key only with authorized reviewers. See [manual recovery](docs/operations.md#manual-recovery) before retrying.

The development worker validates each integration when it runs. Missing credentials can send queued inquiries to `needs_review`. See [production configuration](#production-configuration) for stricter startup checks.

### 3. Start PostgreSQL and initialize the schema

```powershell
docker compose up -d db
docker compose exec -T db pg_isready -U lead_automation -d lead_automation
```

Repeat the readiness check until it reports `accepting connections`. [Compose](docker-compose.yml) maps host `127.0.0.1:55432` to container port `5432` and persists data in the `postgres_data` volume.

```powershell
.\.venv\Scripts\python.exe -m app.init_db
```

Run this explicitly for fresh installations and upgrades. Before upgrading, stop all API and worker processes and [back up and verify the database](docs/recovery.md). The initializer upgrades supported legacy layouts and records schema version 1 in `schema_migrations`. Startup never runs migrations. Check [upgrade requirements](docs/operations.md#schema-upgrades) before restarting matching API and worker versions.

### 4. Run the API and worker

Start the API in one PowerShell window.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another window, verify both checks return `status = ok`.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/health/db
```

Start the worker when ready to process **all eligible inquiries** in the configured database.

```powershell
.\.venv\Scripts\python.exe -m app.worker
```

Use `Ctrl+C` in each window to stop the processes. See [safe shutdown](docs/operations.md#start-and-stop).

## Production configuration

Set `APP_ENV=production` in the deployment environment **before launching each process**. This skips the local file entirely. Selecting production solely inside `.env` fails configuration validation. Inject the following variables through the deployment platform's secret manager. Scope access separately for each process and deployment.

| Process | Required at production startup | Optional |
| --- | --- | --- |
| FastAPI | `DATABASE_URL`, `WEBHOOK_API_KEY` | `ADMIN_API_KEY` for review access |
| Worker | `DATABASE_URL`, `OPENAI_API_KEY`, `HUBSPOT_ACCESS_TOKEN`, `SLACK_WEBHOOK_URL` | `OPENAI_MODEL` |
| Schema initializer | `DATABASE_URL` | No service keys needed |

Supply printable ASCII integration tokens without embedded spaces. The model name accepts letters, digits and common identifier punctuation.

Keep FastAPI lifespan enabled for API startup checks. The worker validates before polling. Configuration errors name the affected variable without showing the value. These checks run offline and cannot establish connectivity or verify permissions. See [operations](docs/operations.md#configuration-and-rotation) and [remaining deployment requirements](docs/limitations.md).

### Business policy

Use the same [business settings](docs/architecture.md#business-rules) for the API and all workers. Defaults in [.env.example](.env.example) preserve the original routing. Follow the [policy change procedure](docs/operations.md#changing-business-policy) before changing how pending inquiries are handled.

### Database URL options

Both environments accept `postgresql+psycopg://` and `postgresql://` with a host and database name. Both use psycopg. Put percent-encoded credentials in the URL authority before the host. The local Compose URL needs no query parameters.

Only these optional TLS parameters are accepted in `DATABASE_URL`. Each can appear once.

| Parameter | Accepted value |
| --- | --- |
| `sslmode` | `disable`, `allow`, `prefer`, `require`, `verify-ca` or `verify-full` |
| `sslrootcert`, `sslcert`, `sslkey` | Nonblank printable paths to the CA certificate, client certificate and client key respectively. Encode spaces as `%20`. |

For example, append `?sslmode=verify-full&sslrootcert=/etc/tls/root.crt` to a database URL. Configuration validation does not check certificate files or establish a TLS connection. Unsupported or repeated options fail validation. Query parameters cannot change the host, port, database, credentials or three-second connection timeout. `TEST_DATABASE_URL` continues to disallow all query parameters.

## Repository map

```text
app/
  main.py                       Health, webhook and router registration
  admin.py                      Review queue, inspection, recovery and history
  monitoring.py, events.py      Read-only operational metrics and sanitized JSON events
  config.py                     Environment selection, settings and startup validation
  rules.py                      Deterministic review, CRM and notification decisions
  webhook.py                    Authentication, request limits and safe validation errors
  database.py, models.py        Database sessions, inquiries and action history
  init_db.py                    Explicit migrations and schema version tracking
  schemas.py                    Request, response and analysis validation
  ai_safety.py                  Model input selection, contact evidence and draft checks
  worker.py, pipeline.py        Claiming, processing and recovery
  failures.py                   Controlled worker and operator failure reasons
  llm.py, crm.py, slack.py      External service clients
  integrations.py               Shared integration errors and logging safeguards
tests/                          Pytest fixtures and thirteen test modules
docs/                           Developer and operator guides
docker-compose.yml              Local PostgreSQL service
Dockerfile, .dockerignore       Shared runtime image and build context rules
compose.production.yml          Migration, API and worker services
compose.staging.yml             Isolated staging stack with PostgreSQL 18
deploy/                         SSM document, staging script and offline rollback tests
.github/workflows/ci.yml        Tests, Docker builds, optional ECR publishing and staging
.env.example                    Sample application settings
requirements.txt                Runtime pins
requirements-dev.txt            Runtime requirements plus Pytest
```

## Guides

- [Acceptance and demo](docs/acceptance.md) gives reproducible scenarios and the evidence required before release.
- [Client onboarding](docs/client-onboarding.md) covers requirements, policy choices, permissions, data handling and handoff.
- [Container deployment](docs/deployment.md) covers the shared image, migration gate, HTTPS, shutdown and rollback.
- [Architecture](docs/architecture.md) covers processing decisions, ownership and checkpoints.
- [API](docs/api.md) includes a synthetic webhook request, responses and duplicate handling.
- [Operations](docs/operations.md) covers service control, monitoring, alert thresholds, queue inspection, recovery and troubleshooting.
- [Backup and recovery](docs/recovery.md) includes PowerShell commands for a custom PostgreSQL archive and a separate verification database.
- [Testing](docs/testing.md) explains database isolation and the test commands. See the [100-inquiry rehearsal](docs/testing.md#synthetic-workload) for measured local results.
- [Limitations](docs/limitations.md) lists deployment gaps and decisions to confirm with clients.
