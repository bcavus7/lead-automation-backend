# Architecture

[Setup](../README.md) · [API contract](api.md) · [Worker operations](operations.md)

PostgreSQL holds both the queue and the processing results. The API and worker are separate Python processes sharing one `inquiries` table. A successful webhook response confirms persistence. Processing can finish later, even after the API stops.

[Configuration](../app/config.py) selects development or production before loading settings. The database module builds its engine at import. The API validates its role during FastAPI lifespan startup, and the worker validates before its polling loop. Each integration uses the same validators on demand. See [required variables](../README.md#production-configuration).

## Processing flow

1. The [webhook route](../app/webhook.py) checks the shared key before reading the request body, restricts the representation to UTF-8 JSON and counts incoming bytes up to 256 KiB. [FastAPI](../app/main.py) validates `InquiryCreate` and inserts a `pending` row. A conflict on `(source, external_id)` returns the stored row without scheduling new work.
2. The [worker](../app/worker.py) locks one eligible row, assigns a fresh UUID token and a five-minute lease, sets `processing`, clears the due time and commits. It passes the detached inquiry to the pipeline.
3. The [pipeline](../app/pipeline.py) handles an abandoned claim through the [retry policy](operations.md#retries-and-recovery). For ordinary work it validates saved fields as `InquiryAnalysis`. If validation fails, it calls OpenAI with `raw_payload` and commits the resulting five analysis fields.
4. The first matching business rule determines which external actions to take. When both apply, the worker saves the HubSpot contact ID before contacting Slack.
5. After a successful Slack acknowledgment, the worker immediately saves `slack_notified_at`. It then writes the final status and releases the claim.

## Business rules

| First matching condition | HubSpot | Slack reason | Status after successful actions |
| --- | --- | --- | --- |
| Confidence below `0.7` | Skip | Low confidence | `needs_review` |
| Intent `unknown` | Skip | Unknown intent | `needs_review` |
| Intent `spam` | Skip | None | `completed` |
| High urgency | Sync if email is nonblank | High urgency | `completed` |
| Everything else | Sync if email is nonblank | None | `completed` |

At exactly `0.7`, the remaining rules apply. Low-confidence spam goes to review. A high-urgency inquiry without an email still triggers Slack. The worker never sends a draft to the customer.

## Stored state

The [SQLAlchemy model](../app/models.py) uses a generated integer primary key, PostgreSQL JSONB and timezone-aware timestamps. The [Pydantic schemas](../app/schemas.py) define the public and analysis fields.

| Fields | Meaning |
| --- | --- |
| `id`, `source`, `external_id`, `raw_payload` | Internal identifier, unique source/key pair and original JSON object. |
| `intent`, `urgency`, `confidence`, `extracted_data`, `draft_reply` | Nullable analysis fields. Contact data is a JSONB object. |
| `crm_id`, `slack_notified_at` | Checkpoints for successful external actions. |
| `status`, `retry_count`, `next_retry_at`, `last_error` | Lifecycle state, retries scheduled so far, next eligible time and sanitized failure or review reason. |
| `processing_token`, `lease_expires_at` | Unique claim identifier and expiry. Only a current owner can persist progress. |
| `created_at`, `updated_at` | Creation and latest SQLAlchemy update, including lease renewals. |

`pending` covers both new and delayed work. `processing` indicates a claim. `completed`, `needs_review` and `failed` are terminal for the worker. A successful completion clears the previous error and schedule and retains the retry count. The worker leaves earlier checkpoints in place on failure.

## Integration boundaries

- [OpenAI](../app/llm.py) makes one Responses API `responses.parse` call per analysis attempt with `store=False` and a 30-second timeout. Intent is one of `sales`, `support`, `billing`, `general`, `spam` or `unknown`. Urgency is `low`, `medium` or `high`. Confidence is a number from 0 through 1. Missing name, email, phone, company and job title should be `null`. Spam requires an empty draft.
- [HubSpot](../app/crm.py) looks up an encoded email through CRM v3 Contacts using `idProperty=email`. It patches by ID, creates on lookup `404`, and resolves a create `409` with another lookup and update. It splits a name at the first space, maps `job_title` to `jobtitle` and omits blank or null properties. The timeout is 15 seconds per request.
- [Slack](../app/slack.py) posts plain text with markdown and link previews disabled. The message contains the inquiry ID, intent, urgency, confidence and reason. Missing analysis values appear as `unknown`. A successful HTTP status and a trimmed `ok` body are both required. Timeout is 15 seconds.

Each client disables automatic retries. The pipeline manages one shared retry budget per inquiry.

## Concurrency and resumption

Workers order eligible rows by `created_at` then `id`. PostgreSQL `FOR UPDATE SKIP LOCKED` lets other workers move past a locked candidate. Each claim, renewal and progress update uses a short transaction. External calls happen outside those transactions.

The worker renews the lease every 60 seconds and checks ownership before external calls, including each HubSpot request. Each progress write requires `processing`, the matching token and an unexpired lease. A stale worker stops when that check fails.

On resumption, valid saved analysis avoids another model call, a populated `crm_id` skips HubSpot, and a set `slack_notified_at` skips Slack. An external action can succeed before its checkpoint commits. See [delivery risks](limitations.md#delivery-and-recovery).
