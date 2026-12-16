# Acceptance and demonstration

This guide defines repeatable engineering checks for the reusable backend. Passing them provides local evidence only. Client approval, live integrations, deployment and hosted CI results require separate evidence.

## Run the demonstration

Use Windows PowerShell from the repository root with Python 3.13, uv and Docker running Linux containers. [Create the virtual environment](../README.md#1-install-dependencies) and [install the test dependencies](testing.md#install-the-test-dependencies). Have the `postgres:18` image available. Initial package and image downloads may need network access.

The [demo](../tests/test_workload.py) uses FastAPI TestClient, PostgreSQL transactions, actual claim and pipeline functions, and the integration clients with in-memory provider responses. The fixture selects default routing, disables dotenv and creates a unique schema under `lead_automation_pytest`. No running API, worker process, provider account or development database is needed.

**If the [dedicated test database](testing.md#configure-each-powershell-session) is already configured**, run just this command.

```powershell
.\.venv\Scripts\python.exe -m pytest -q -s tests/test_workload.py::test_acceptance_demo
```

**For a fresh disposable database**, run the following block instead. It uses a random loopback port, avoids Compose and removes the temporary container on stop. If interrupted before cleanup, identify the specific demo container before stopping it.

```powershell
$previousUrl = $env:TEST_DATABASE_URL
$previousPassword = $env:POSTGRES_PASSWORD
$container = $null
try {
    $env:POSTGRES_PASSWORD = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(24))"
    if ($LASTEXITCODE -ne 0) { throw 'Check the Python environment' }
    $container = docker run --rm -d -p 127.0.0.1::5432 -e POSTGRES_PASSWORD -e POSTGRES_USER=demo -e POSTGRES_DB=lead_automation_pytest postgres:18
    if ($LASTEXITCODE -ne 0 -or $container -notmatch '^[0-9a-f]{64}$') { throw 'Database launch failed' }
    $address = docker port $container 5432/tcp
    if ($address -notmatch '^127\.0\.0\.1:(\d+)$') { throw 'Unexpected database address' }
    $env:TEST_DATABASE_URL = "postgresql+psycopg://demo:$($env:POSTGRES_PASSWORD)@$address/lead_automation_pytest"
    for ($n = 0; $n -lt 60; $n++) {
        docker exec $container pg_isready -q -h 127.0.0.1 -U demo -d lead_automation_pytest
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 1
    }
    if ($n -eq 60) { throw 'Database did not become ready' }
    .\.venv\Scripts\python.exe -m pytest -q -s tests/test_workload.py::test_acceptance_demo
    if ($LASTEXITCODE -ne 0) { throw 'Demo failed' }
} finally {
    $env:TEST_DATABASE_URL = $previousUrl
    $env:POSTGRES_PASSWORD = $previousPassword
    if ($container -match '^[0-9a-f]{64}$') { docker stop $container | Out-Null }
}
```

## What to look for

Expect seven progress lines followed by one passing test. The six submissions create five rows. Assertions check the following outcomes before the schema is removed.

| Scenario | Observable result |
| --- | --- |
| Normal support request | HTTP 201, initially pending, then completed with a saved draft, a CRM ID and no alert |
| Duplicate with changed message | HTTP 200, same ID and original payload, no new work |
| High urgency | Completed with a contact and acknowledged urgency alert |
| Human review | Low confidence, no CRM, review alert, authenticated resolution and matching action history |
| Spam | Completed with an empty draft, no CRM or Slack delivery |
| Temporary failure and recovery | Mock Slack HTTP 429 after CRM success, pending retry blocked until due, then completed with the original CRM checkpoint |

The test advances only the synthetic retry timestamp. It checks five analysis calls, three CRM lookups, three creates, no CRM updates and three acknowledged notifications. The scripted responses demonstrate routing and persistence. They cannot measure real classification quality or provider latency.

## Acceptance checks

Run the [complete suite](testing.md#run-tests) with the dedicated test URL. Alternatively, replace the Pytest line in the disposable block with `.\.venv\Scripts\python.exe -m pytest -q`. Require a successful exit and investigate failures or unexpected skips. Keep the revision, dependency versions, environment, test summary and sanitized output with the handoff record.

| Local acceptance criterion | Supporting tests |
| --- | --- |
| Authorized, bounded intake deduplicates concurrent events and preserves original data | [API](../tests/test_api.py), [concurrent workload](../tests/test_workload.py) |
| Configuration rejects invalid values and applies review before spam or CRM | [Configuration](../tests/test_config.py), [business rules](../tests/test_rules.py) |
| Unsupported contacts and unsafe drafts go to review before CRM | [AI validation](../tests/test_llm.py), [pipeline](../tests/test_pipeline.py) |
| Contact lookup, conflict handling and Slack acknowledgments follow expected contracts | [CRM](../tests/test_crm.py), [Slack](../tests/test_slack.py) |
| Claim ownership, retry limits and delivery checkpoints survive recovery and policy changes | [Worker](../tests/test_worker.py), [delivery](../tests/test_delivery.py) |
| Protected review actions preserve history and monitoring reports queue state | [Administration](../tests/test_admin.py), [monitoring](../tests/test_monitoring.py) |
| Explicit migrations preserve supported records and roll back on failure | [Schema](../tests/test_schema.py) |

## Before a commercial release

- Agree on the [client checklist](client-onboarding.md). Pytest clears inherited business settings. Verify the chosen policy separately on representative synthetic cases.
- Rehearse [deployment](deployment.md), backup, [restore](recovery.md) and rollback in the target environment. Verify TLS, secret rotation, database privileges, worker supervision, alerts, and access to the review queue.
- Obtain authorization for staging checks of model availability and accuracy, contact permissions, Slack destination, costs and actual delivery. Inspect remote CI for the specific release.
- Review [limitations](limitations.md) including shared credentials, heuristic data protection, uncertain external effects and manual retention. Record exceptions, owners and the release decision. No replies are sent automatically.
