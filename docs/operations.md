# Operations

## Changing business policy

1. Review [the five variables](architecture.md#business-rules) against synthetic examples. Inspect the pending backlog, scheduled retries and uncertain deliveries before lowering thresholds or enabling new CRM intents.
2. Drain intake and administrative changes. Stop all workers gracefully and wait for current attempts to finish. Update the same settings on the API and every worker. Restart both roles or recreate their containers. Avoid editing a development file during processing.
3. Verify startup, monitor review volume and delivery failures, then restore traffic. To revert, repeat these steps with the previous settings.

There is one deployment-wide policy with no per-inquiry policy history. Due pending work, including approved retries, uses current rules. A scheduled alert can be cancelled if no longer applicable. Completed CRM checkpoints, sent and uncertain alerts and untyped legacy timestamps retain their existing protection. Review and urgency are distinct alert types. A policy change cannot undo deliveries or reopen terminal records. Terminal review notification retries remain alert-only.

## Start and stop

For containers, follow the [deployment guide](deployment.md). The worker handles SIGTERM like Ctrl+C and stops polling after its current attempt.

Follow the [setup and launch commands](../README.md#local-setup) from the repository root. Start `db` first, wait for readiness and initialize the schema when needed. Start the API and check both health routes. Inspect the queue and confirm the integration settings before starting the worker in a separate PowerShell window.

The API accepts submissions while the worker is offline. The worker can process existing rows without the API. Each worker processes one row at a time and waits five seconds when idle or after a database error during claiming. There is no dry-run mode.

For a planned stop, press `Ctrl+C` in the API window to stop intake. Press `Ctrl+C` in each worker window and wait for the `worker_stopped` event. The worker finishes its current attempt before exiting. Then stop PostgreSQL.

```powershell
docker compose stop db
```

The named volume retains the data. Use `docker compose up -d db` to start it again. Keep the volume when troubleshooting.

## Schema upgrades

Stop every API and worker, pause other writers and [create and verify a backup](recovery.md). Confirm the effective `DATABASE_URL`, target schema and application version without printing credentials. Use the same command for a fresh installation. The Compose inspection commands below target the local development database.

```powershell
.\.venv\Scripts\python.exe -m app.init_db
if ($LASTEXITCODE -ne 0) { throw 'Migration failed. Keep services stopped.' }
docker compose exec -T db psql -U lead_automation -d lead_automation -c "SELECT version, applied_at FROM schema_migrations ORDER BY version;"
docker compose exec -T db psql -U lead_automation -d lead_automation -c "\d inquiries"
docker compose exec -T db psql -U lead_automation -d lead_automation -c "\d inquiry_actions"
```

[app/init_db.py](../app/init_db.py) takes a transaction-level advisory lock for the selected schema, checks the layout and applies pending steps in order. A second initializer targeting the same schema fails promptly. Wait for the owner to finish before retrying. PostgreSQL commits the changes and history together. A failed step rolls back the batch. Reconnect and inspect the version if the commit acknowledgment was lost.

Version **1** is the first tracked baseline. An empty schema or an unversioned project layout from before leases, P3, P5 or P6 can reach it directly. The command adds missing tables, reliability fields, indexes and the expanded status constraint as needed. It retains existing rows, including untyped Slack timestamps. Repeating the command validates the current layout and leaves the original history timestamp intact. Startup never migrates. Old processing rows with no lease become eligible for recovery when workers restart.

For a P3 upgrade, allow time for a table lock, index creation and status constraint validation. Verify that `ck_inquiries_status` includes `resolved`, that `ix_inquiries_status_created_id` exists and that `inquiry_actions` has its inquiry foreign key and `ix_inquiry_actions_inquiry_id_id` index. Existing rows keep their statuses. Restart only matching API and worker versions after the transaction succeeds. Older code cannot reliably decode `resolved`. Avoid mixed versions and plan a backup-based rollback before upgrading.

Verify `urgency_delivery` and `review_delivery` (nullable text), `review_retry_count` (integer default 0) and `review_next_retry_at` (nullable timezone-aware timestamp). Migration leaves existing action history and delivery checkpoints intact. It never queues old failed alerts automatically.

On an unknown version, a history gap or an unsupported layout, keep services stopped. Check that the database, schema and application revision match. Do not edit version rows or force an older initializer. Investigate a disposable restore first. If rollback is needed, [recover the verified backup separately](recovery.md#verify-and-recover) with compatible code.

## Inspect the queue

These read-only commands target the local Compose development database. They omit payloads, contact details, drafts and claim tokens.

```powershell
docker compose ps db
docker compose exec -T db psql -U lead_automation -d lead_automation -c "SELECT status, count(*) FROM inquiries GROUP BY status ORDER BY status;"
docker compose exec -T db psql -U lead_automation -d lead_automation -c "SELECT id, status, retry_count, next_retry_at, lease_expires_at, slack_notified_at, urgency_delivery, review_delivery, review_retry_count, review_next_retry_at, last_error, updated_at FROM inquiries ORDER BY updated_at DESC, id DESC LIMIT 20;"
```

Compare due times to PostgreSQL time using `SELECT now();`. Lease renewals also advance `updated_at`. Inspect `needs_review` and `failed` even if no Slack alert arrived.

## Retries and recovery

The [worker](../app/worker.py) picks the oldest eligible row by creation time and then ID, skipping locked rows. A `pending` inquiry is eligible when `next_retry_at` is null or due. The [pipeline](../app/pipeline.py) shares one retry budget across processing stages and abandoned attempts.

| Failure | Result |
| --- | --- |
| OpenAI or HubSpot connection failures, timeouts, HTTP 429 or 5xx, selected transient OpenAI errors, or safely retryable Slack failures | Return to `pending`, increment `retry_count` and set `next_retry_at`. Retry 1 waits 30 seconds, retry 2 waits 60 seconds and retry 3 waits 120 seconds. |
| Another temporary failure after three retries | `needs_review` with a retry-limit reason. |
| Missing credentials, denied access, other non-retryable requests, refusal or invalid analysis | `needs_review` immediately. |
| Unexpected internal exception | Attempt to save `failed` with a generic reason. A database outage can prevent this write. |

The delays are minimums. Polling and queue depth can add time. A five-minute lease protects active work. A heartbeat renews it every 60 seconds and ownership is checked again before external requests. If renewals stop, another worker can claim the row after expiry. Except for in-flight Slack sends, recovery treats the abandoned attempt as a temporary failure and schedules a retry or sends it to review. It does not immediately rerun the integrations. Leave active claims alone.

On retry, saved [checkpoints](architecture.md#concurrency-and-resumption) determine which stages can be skipped. Repeated submissions do not reset retry counts.

A HubSpot write can succeed before its checkpoint commits. The worker stops downstream delivery on a checkpoint error, then reads the persisted CRM ID on the next attempt. If missing, it looks up the email before creating anything. A creation conflict triggers another lookup. If the contact is still invisible, the worker backs off. Check HubSpot for prior changes and verify the email before authorizing manual recovery.

### AI review

The worker records a fixed category in `last_error`, for example `Inquiry analysis failed (unsafe_draft).`. The same reason appears in the Slack review alert. Error text from the provider and customer content are excluded.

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

Read both delivery states in the protected detail response. `null` means no typed outcome. `sent` suppresses repeat sends of that type. A timestamp with two null states is legacy evidence of an unknown alert and suppresses both. `slack_notified_at` alone cannot identify the alert.

| State | Meaning and operator action |
| --- | --- |
| `sending` | A worker committed its intent. Leave the lease alone. If it expires without a recorded result, recovery marks delivery uncertain. |
| `scheduled` | Connection establishment failed, the connection pool timed out or Slack returned 429. Wait for the due time. |
| `uncertain` | A read/write failure, ambiguous transport error, HTTP 408 or 5xx, unexpected success body or interrupted checkpoint may conceal delivery. Check the channel by inquiry ID and reason. No automatic resend. |
| `failed` / `exhausted` | Permanent rejection or no retries left. Check webhook configuration, permissions and channel availability. Handle missed review notices privately. |
| `cancelled` | Manual resolution cancelled queued review work or a scheduled alert no longer matched policy. |

Business review and ordinary urgency notifications use the pending schedule for safe transient failures. The next ordinary claim rechecks saved analysis and applies the active policy. An uncertain urgency alert enters `needs_review` with `Slack delivery uncertain.` and cannot be retried via the API.

For terminal AI, CRM or exhausted lease failures, the inquiry remains in `needs_review`. A failed alert retains the original reason with ` Review notification failed.` appended. Safe failures get up to three separate retries after 30, 60 and 120 seconds. Check `review_retry_count` and `review_next_retry_at`. Expiry before dispatch consumes a retry. Success removes only the alert suffix. No alert recovery calls AI or CRM. Keep monitoring the queue even when Slack is unavailable.

A claimed review alert blocks manual actions. An unclaimed queued alert can be cancelled by resolving or superseded by an eligible manual retry. Do not retry the underlying processing just to resend a review alert. Verify external effects first.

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

The exact final suffix ` Review notification failed.` is accepted for analysis and CRM failures above, including after exhaustion. A Slack failure has no second review alert. A review decision under the current confidence or intent policy blocks retry even when a delivery failure masks the review decision. Sensitive, injection-suspect, oversized and ambiguous inputs, expired leases, internal failures, missing reasons and all other strings are ineligible. A saved CRM ID prevents reanalysis, including when the stored analysis is incomplete or malformed.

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

Retry stores the previous error in history, clears the current error, schedule, token and lease, resets the automatic retry budget and returns the inquiry to `pending`. Original payload and CRM and Slack checkpoints stay intact. Saved analysis must pass normal safety checks. Checkpoints reduce duplicates without guaranteeing exactly-once delivery. Confirmed or uncertain review delivery stays suppressed across manual retries. A fresh processing cycle gets a new review budget for other outcomes. Review generated replies manually. After a timeout or conflict, read the inquiry and history again before deciding whether to act.

## Configuration and rotation

Check the [startup requirements](../README.md#production-configuration) for the process you are launching. In development the repository-root `.env` supplies defaults unless `PYTHON_DOTENV_DISABLED=1` is set. In production inject `APP_ENV=production` alongside the required variables through the service manager. Do not package `.env`, pass secrets on the command line, print environment dumps or use the sample database credentials in production.

Rotate secrets through the deployment secret store and restart the processes that use them. Database connections use the URL selected at import. Stop workers cleanly before replacing their credentials. Verify access through normal service monitoring without logging secrets.

Only one key per role is active per API process. Rotate admin and webhook keys independently. Coordinate with the affected operators or senders, replace the relevant deployment secret and restart every API process. Revoke admin access by removing its key and restarting the API. Neither health check confirms key configuration.

## Monitoring and alerts

Start with a one-minute polling interval. From an authorized PowerShell session with the operator key injected, read the [snapshot](api.md#get-adminmonitoring) on loopback.

```powershell
$headers = @{ 'X-Admin-API-Key' = $env:ADMIN_API_KEY }
$snapshot = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/admin/monitoring' -Headers $headers
$snapshot.metrics
$snapshot.metrics.status_counts
```

Use HTTPS and private networking beyond loopback. This key also authorizes mutations. Restrict access to the poller and redact headers. Choose a monitoring platform and configure actual alerts at deployment. The following starting points assume a small installation. Tune them to measured throughput, expected bursts and response targets.

| Signal | Suggested trigger and investigation |
| --- | --- |
| Public health | Two consecutive failures. Check API process and networking for `/health`, then PostgreSQL availability for `/health/db`. Neither route contacts providers. |
| Protected snapshot | Investigate a schema mismatch immediately. Check deployment versions and [upgrade instructions](#schema-upgrades). For `401` or an authentication `503`, check operator key injection. |
| Pending backlog | Investigate if `ready_pending` grows for five minutes or exceeds 25 for five minutes. `pending_backlog` includes delayed retries. `oldest_pending_age_seconds` uses original creation time for all pending rows and is null when empty. Above 300 seconds, check due times and worker capacity. A manual retry may already be older. |
| Retries | `scheduled_retries` counts pending rows with a schedule plus unclaimed scheduled terminal alerts (`scheduled_review_retries`). `due_retries` counts schedules due now. If due retries persist for five minutes, inspect worker logs, provider rejection events and backoff. |
| Leases | Investigate any expired count persisting across two polls. Processing rows with missing or elapsed leases count toward `expired_processing_leases`. Claimed review alerts with missing or elapsed leases count separately toward `expired_review_leases`. Check stalled processes, database reachability and renewal failures. |
| Notifications | Investigate any increase in `uncertain_notifications` immediately. Investigate new `failed_notifications` (failed or exhausted) within five minutes. Count urgency and review outcomes separately across all rows, including resolved cases. One row can contribute twice. Legacy timestamps alone contribute neither. Follow [Slack recovery](#slack-and-review) before resending. |
| Review queue | Check new `failed` rows immediately and triage `needs_review` at least every 15 minutes during staffed hours. Use the review queue for individual cases. |

Counts describe current state and can decrease. An idle or moving queue cannot establish worker liveness. Monitor each worker process independently through the deployment supervisor, including exits and restart loops. Check database load before shortening the interval because each snapshot checks the schema and scans the inquiry table.

## Logs and troubleshooting

The API and worker emit JSON messages through the Python logger `app.events`. Each has a UTC timestamp, level and event name. Filter by numeric `inquiry_id` to follow a submission from `inquiry_received` or `inquiry_duplicate` through claims, checkpoints and `processing_finished`. Retry events include `retry_count`, `delay_seconds`, status and a controlled reason. Look for `claim_failed`, `claim_lost`, `lease_renewal_failed` and `checkpoint_failed` when progress stalls.

Application events omit headers, operator reasons, payloads, drafts, provider IDs, exception text and claim tokens. Keep logs private and set retention at deployment. Server access logs, proxies and third-party handlers have separate settings. Avoid request bodies, query-string secrets, debug logging and attached exception locals.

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
