# Operations

## Start and stop

Follow the [setup and launch commands](../README.md#local-setup) from the repository root. Start `db` first, wait for readiness and initialize the schema when needed. Start the API and check both health routes. Inspect the queue and confirm the integration settings before starting the worker in a separate PowerShell window.

The API accepts submissions while the worker is offline. The worker can process existing rows without the API. Each worker processes one row at a time and waits five seconds when idle or after a database error during claiming. There is no dry-run mode.

For a planned stop, press `Ctrl+C` in the API window to stop intake. Press `Ctrl+C` in each worker window and wait for `Inquiry worker stopped`. The worker finishes its current attempt before exiting. Then stop PostgreSQL.

```powershell
docker compose stop db
```

The named volume retains the data. Use `docker compose up -d db` to start it again. Keep the volume when troubleshooting.

## Schema upgrades

Stop application processes and back up the target database before upgrading. Confirm the effective `DATABASE_URL` targets the intended database. With PostgreSQL running, use the same command as for a fresh installation.

```powershell
.\.venv\Scripts\python.exe -m app.init_db
docker compose exec -T db psql -U lead_automation -d lead_automation -c "\d inquiries"
docker compose exec -T db psql -U lead_automation -d lead_automation -c "\d inquiry_actions"
```

[app/init_db.py](../app/init_db.py) runs SQLAlchemy `create_all` and explicit conditional DDL in a transaction. Check for nullable `processing_token UUID`, `lease_expires_at TIMESTAMPTZ` and `slack_notified_at TIMESTAMPTZ`, plus the unique `ix_inquiries_processing_token` index. The command can be repeated. Startup does not upgrade the schema. Old `processing` rows with no lease become eligible for recovery when workers restart.

For a P3 upgrade, allow time for a table lock, index creation and status constraint validation. Verify that `ck_inquiries_status` includes `resolved`, that `ix_inquiries_status_created_id` exists and that `inquiry_actions` has its inquiry foreign key and `ix_inquiry_actions_inquiry_id_id` index. Existing rows keep their statuses. Restart only matching API and worker versions after the transaction succeeds. Older code cannot reliably decode `resolved`. Avoid mixed versions and plan a backup-based rollback before upgrading.

## Inspect the queue

These read-only commands target the local Compose development database. They omit payloads, contact details, drafts and claim tokens.

```powershell
docker compose ps db
docker compose exec -T db psql -U lead_automation -d lead_automation -c "SELECT status, count(*) FROM inquiries GROUP BY status ORDER BY status;"
docker compose exec -T db psql -U lead_automation -d lead_automation -c "SELECT id, status, retry_count, next_retry_at, lease_expires_at, slack_notified_at, last_error, updated_at FROM inquiries ORDER BY updated_at DESC, id DESC LIMIT 20;"
```

Compare due times to PostgreSQL time using `SELECT now();`. Lease renewals also advance `updated_at`. Inspect `needs_review` and `failed` even if no Slack alert arrived.

## Retries and recovery

The [worker](../app/worker.py) picks the oldest eligible row by creation time and then ID, skipping locked rows. A `pending` inquiry is eligible when `next_retry_at` is null or due. The [pipeline](../app/pipeline.py) shares one retry budget across processing stages and abandoned attempts.

| Failure | Result |
| --- | --- |
| Connection errors, timeouts, HTTP 429 or 5xx, or selected transient OpenAI errors | Return to `pending`, increment `retry_count` and set `next_retry_at`. Retry 1 waits 30 seconds, retry 2 waits 60 seconds and retry 3 waits 120 seconds. |
| Another temporary failure after three retries | `needs_review` with a retry-limit reason. |
| Missing credentials, denied access, other non-retryable requests, refusal or invalid analysis | `needs_review` immediately. |
| Unexpected internal exception | Attempt to save `failed` with a generic reason. A database outage can prevent this write. |

The delays are minimums. Polling and queue depth can add time. A five-minute lease protects active work. A heartbeat renews it every 60 seconds and ownership is checked again before external requests. If renewals stop, another worker can claim the row after expiry. Recovery treats the abandoned attempt as a temporary failure and schedules a retry or sends it to review. It does not immediately rerun the integrations. Leave active claims alone.

On retry, saved [checkpoints](architecture.md#concurrency-and-resumption) determine which stages can be skipped. Repeated submissions do not reset retry counts.

### AI review

The worker records a fixed category in `last_error`, for example `Inquiry analysis failed (unsafe_draft).`. The same reason appears in the best-effort Slack review alert. Error text from the provider and customer content are excluded.

| Category | Meaning |
| --- | --- |
| `sensitive_input` | Selected text appears to contain a secret or sensitive identifier. |
| `suspected_prompt_injection` | Selected text appears to direct the model or override its instructions. |
| `oversized_input` | Selected JSON exceeded 8,192 UTF-8 bytes. |
| `ambiguous_content` | Missing text, conflicting fields or unsupported structure in recognized fields. |
| `unverified_contact` | Invalid, ambiguous or insufficiently attributed sender details. |
| `unsafe_draft` | A draft failed local content or length checks. |
| `invalid_model_response` | Refusal, incomplete generation, output limit or malformed structured answer. |
| `provider_failure` | Service configuration, transport or provider error. Temporary failures follow the usual retry schedule. |

Permanent failures and exhausted retries move to `needs_review`. The worker skips CRM and does not save rejected new results. Previously saved fields and delivery checkpoints remain in place. A high confidence score cannot override these checks.

For these rows, use an authorized environment to compare the original submission with the [input and output rules](architecture.md#ai-input-and-output). Check for unrecognized field names, missing text, oversize messages or conflicting contacts. Avoid copying customer data into logs, Slack or another AI request. The sanitized error intentionally omits the underlying content. Temporary provider failures still use the normal retry budget.

### Slack and review

- Low-confidence, unknown-intent and high-urgency alerts use the normal retry budget for temporary Slack failures.
- A permanent or exhausted Slack failure ends in `needs_review` without a second Slack attempt for that failure.
- For a terminal analysis or CRM failure, or exhausted lease recovery, the worker tries a review alert if none was saved. A Slack error during this best-effort alert adds a note to `last_error` and ends in `needs_review`. It never starts a new retry cycle.

## Manual recovery

Use a private operator environment with the admin key injected separately. For example, use these PowerShell commands on loopback with a synthetic inquiry. Replace 42 with an ID from the queue. Inspect details privately without printing customer data into a terminal transcript.

```powershell
$base = 'http://127.0.0.1:8000/admin/inquiries'
$headers = @{ 'X-Admin-API-Key' = $env:ADMIN_API_KEY }
$queue = Invoke-RestMethod -Uri "${base}?limit=25&offset=0" -Headers $headers
$queue.items
$id = 42
$record = Invoke-RestMethod -Uri "$base/$id" -Headers $headers
$history = Invoke-RestMethod -Uri "$base/$id/actions" -Headers $headers
```

Confirm the current status, failure, prior actions and delivery checkpoints. Only `needs_review` and `failed` qualify. Choose **one** action. The reason is permanent operator-visible text. Exclude customer information, secrets and other confidential details.

- **Resolve** closes the case as `resolved` without calling providers. It retains the failure, original data, analysis, retry count and delivery checkpoints. It makes no claim of successful automation and cannot be reopened by this API.
- **Retry** is appropriate only after investigating the cause and checking for possible prior delivery. The following allowlist matches complete recorded reasons.

| Recorded failure | Retry behavior |
| --- | --- |
| `Inquiry analysis failed (provider_failure). Retry limit reached.` | Retry an exhausted temporary provider failure. The bare provider failure is blocked. |
| `CRM sync failed.` or `Slack notification failed.` | Retry with saved results, with or without the exact suffix ` Retry limit reached.`. |
| `Inquiry analysis failed (invalid_model_response).`, `Inquiry analysis failed (unsafe_draft).` or `Inquiry analysis failed (unverified_contact).` | Clear intent, urgency, confidence, extracted data and draft together. The worker must analyze again. |

The exact final suffix ` Review notification failed.` is accepted for analysis and CRM failures above, including after exhaustion. A Slack failure has no second review alert. Low confidence (below 0.7) or unknown intent blocks retry even when a delivery failure masks the review decision. Sensitive, injection-suspect, oversized and ambiguous inputs, expired leases, internal failures, missing reasons and all other strings are ineligible. A saved CRM ID prevents reanalysis, including when the stored analysis is incomplete or malformed.

To close a case manually, use an accurate nonconfidential reason.

```powershell
$body = @{ reason = 'Handled through the support desk' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$base/$id/resolve" -Headers $headers -ContentType 'application/json' -Body $body
```

For an eligible retry, use the following alternative. **A running worker may immediately make external requests and incur charges.**

```powershell
$body = @{ reason = 'Verified delivery configuration' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$base/$id/retry" -Headers $headers -ContentType 'application/json' -Body $body
```

Retry stores the previous error in history, clears the current error, schedule, token and lease, resets the automatic retry budget and returns the inquiry to `pending`. Original payload and CRM and Slack checkpoints stay intact. Saved analysis must pass normal safety checks. Checkpoints reduce duplicates without guaranteeing exactly-once delivery. A saved Slack timestamp also suppresses a later notification. Review generated replies manually. After a timeout or conflict, read the inquiry and history again before deciding whether to act.

## Configuration and rotation

Check the [startup requirements](../README.md#production-configuration) for the process you are launching. In development the repository-root `.env` supplies defaults unless `PYTHON_DOTENV_DISABLED=1` is set. In production inject `APP_ENV=production` alongside the required variables through the service manager. Do not package `.env`, pass secrets on the command line, print environment dumps or use the sample database credentials in production.

Rotate secrets through the deployment secret store and restart the processes that use them. Database connections use the URL selected at import. Stop workers cleanly before replacing their credentials. Verify access through normal service monitoring without logging secrets.

Only one key per role is active per API process. Rotate admin and webhook keys independently. Coordinate with the affected operators or senders, replace the relevant deployment secret and restart every API process. Revoke admin access by removing its key and restarting the API. Neither health check confirms key configuration.

## Logs and troubleshooting

The worker uses Python logging at INFO level for startup, shutdown and final statuses. Warnings include scheduled retries, failed renewals and lost ownership. The webhook logs the database exception class on persistence failures. The application suppresses HTTPX INFO logs to avoid exposing URLs. Keep logs private and avoid sharing environment values, payloads or raw provider errors.

| Symptom | Check |
| --- | --- |
| Startup fails with `ConfigError` | Check `APP_ENV`, the setting named in the error and any process overrides. Production ignores local files. A URL error can occur at import before role validation. |
| Webhook returns 401 | Supply exactly one `X-API-Key` header matching the server secret. Check for stale configuration without printing the header. |
| Webhook returns 503 with `Webhook authentication unavailable` | Check the [key requirements](../README.md#generate-a-webhook-key) and environment overrides, then restart the API. |
| Webhook returns 400, 413, 415 or 422 | Check framing, byte size, media type, encoding and [input constraints](api.md#post-webhooksinquiries). |
| `/health/db` returns 503 | Run `docker compose ps db` and `docker compose logs --tail 50 db`. Check readiness, credentials and host port `55432`. Inside the container PostgreSQL uses `5432`. |
| Database check succeeds but submissions return 503 or claiming fails | `SELECT 1` does not check the table, columns or write privileges. Inspect `\d inquiries` and follow the upgrade steps. |
| Pending rows stay pending | Confirm the worker is running against the same database, inspect due times and check for claim errors. |
| Processing appears stuck | Compare lease expiry with database time. Check worker logs and PostgreSQL connectivity. Restore a worker and allow expired claims to recover. |
| Review or failure with no Slack message | Inspect `last_error`, delivery timestamp, service credentials and permissions. A terminal row needs [manual investigation](limitations.md#human-review). Fixing configuration alone will not requeue it. |
