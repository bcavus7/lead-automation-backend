# Lead Automation

Lead Automation accepts inquiries through a FastAPI webhook and stores them in PostgreSQL. A separate worker classifies each inquiry with OpenAI, extracts contact details, prepares a draft reply, and applies rules for HubSpot contact updates and Slack alerts. The worker saves drafts in the database and never sends them to customers.

**Local development only.** The webhook requires a shared API key and can return stored customer data to any key holder. Keep the API on loopback. Starting the worker can send data to external services and incur charges. For an offline walkthrough, use the [test suite](docs/testing.md).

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

Edit the ignored `.env` locally. The [example](.env.example) matches a fresh Compose database. Existing PowerShell environment variables take precedence over the file. Restart the affected process after configuration changes.

| Variable | Used for |
| --- | --- |
| `DATABASE_URL` | Required when importing the database configuration. Use `postgresql+psycopg://<user>:<encoded-password>@127.0.0.1:55432/lead_automation` for this Compose setup. |
| `WEBHOOK_API_KEY` | Shared secret for `POST /webhooks/inquiries`. Send it in the `X-API-Key` header. |
| `OPENAI_API_KEY` | Worker analysis when valid results are unavailable. |
| `OPENAI_MODEL` | Defaults to `gpt-4.1-mini` when missing or blank. |
| `HUBSPOT_ACCESS_TOKEN` | Looking up, creating and updating HubSpot contacts. Supply contact read and write access. |
| `SLACK_WEBHOOK_URL` | Incoming webhook for the destination Slack channel. Treat the URL as a secret. |
| `TEST_DATABASE_URL` | Pytest only. Set it in the shell for the separate `lead_automation_pytest` database. |

#### Generate a webhook key

For local development, run this once after creating `.env`. It writes a URL-safe key generated from 32 random bytes to the ignored file without displaying it. It leaves an existing nonempty value alone.

```powershell
.\.venv\Scripts\python.exe -c "import secrets; from dotenv import dotenv_values, set_key; dotenv_values('.env').get('WEBHOOK_API_KEY') or set_key('.env', 'WEBHOOK_API_KEY', secrets.token_urlsafe(32))"
```

For a managed environment, inject a separate random secret per deployment through a secret manager. Keys must contain at least 32 printable ASCII characters without spaces. Never commit a key or put it in a URL. Give it only to trusted senders through a secure channel. Restart the API after configuration changes. A missing or invalid server key disables webhook intake with `503`. Health checks remain public.

The worker uses separate service credentials. Configure them before starting a worker. Missing credentials can send queued inquiries to `needs_review`.

### 3. Start PostgreSQL and initialize the schema

```powershell
docker compose up -d db
docker compose exec -T db pg_isready -U lead_automation -d lead_automation
```

Repeat the readiness check until it reports `accepting connections`. [Compose](docker-compose.yml) maps host `127.0.0.1:55432` to container port `5432` and persists data in the `postgres_data` volume.

```powershell
.\.venv\Scripts\python.exe -m app.init_db
```

Run this explicitly on a fresh database and when upgrading an existing installation. For upgrades, stop the API and workers first and confirm `DATABASE_URL` points to the intended database. The command creates missing tables and adds the three reliability columns and unique token index if absent. It is repeatable. See [upgrade details](docs/operations.md#schema-upgrades).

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

## Repository map

```text
app/
  main.py                       HTTP routes
  webhook.py                    Authentication, request limits and safe validation errors
  database.py, models.py        Database sessions and Inquiry model
  init_db.py                    Explicit schema setup and upgrades
  schemas.py                    Request, response and analysis validation
  worker.py, pipeline.py        Claiming, processing and recovery
  llm.py, crm.py, slack.py      External service clients
  integrations.py               Shared integration errors and logging safeguards
tests/                          Pytest fixtures and six test modules
docs/                           Developer and operator guides
docker-compose.yml              Local PostgreSQL service
.env.example                    Sample application settings
requirements.txt                Runtime pins
requirements-dev.txt            Runtime requirements plus Pytest
```

## Guides

- [Architecture](docs/architecture.md) covers processing decisions, ownership and checkpoints.
- [API](docs/api.md) includes a synthetic webhook request, responses and duplicate handling.
- [Operations](docs/operations.md) covers service control, queue inspection, recovery and troubleshooting.
- [Testing](docs/testing.md) explains database isolation and the test commands.
- [Limitations](docs/limitations.md) lists deployment gaps and decisions to confirm with clients.
