# HTTP API

[Start the API](../README.md#4-run-the-api-and-worker) on `http://127.0.0.1:8000`. [FastAPI](../app/main.py) also serves interactive documentation at `/docs` and `/redoc` and the schema at `/openapi.json`.

**Keep this API private.** The webhook requires a shared secret. Any holder who supplies an existing identifier pair can retrieve the stored inquiry, including its payload and processing results. Use HTTPS beyond loopback and review the [security limitations](limitations.md#intake-and-data-protection).

## Health checks

Neither GET requires authentication or a request body.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/health/db
```

| Request | Success | Failure |
| --- | --- | --- |
| `GET /health` | `200` if the API responds | No database or worker check |
| `GET /health/db` | `200` after PostgreSQL answers `SELECT 1` | `503` on a database error |

Both successful responses use the same JSON.

```json
{"status":"ok"}
```

Database errors on either the database check or the webhook return `503` with this body.

```json
{"detail":"Database unavailable"}
```

## POST /webhooks/inquiries

Send exactly one `X-API-Key` header containing the [configured secret](../README.md#generate-a-webhook-key). Authentication runs before reading the body or opening a database session. Never pass the key in the URL or JSON. Production API startup requires a valid server key. Development can start without one and returns `503` on webhook requests until configured.

Send UTF-8 JSON with `Content-Type: application/json`. The optional `charset=utf-8` parameter is supported. Omit `Content-Encoding` or use `identity`. The limit is **256 KiB (262,144 bytes)** for the entire encoded body. A declared length above the limit is rejected immediately. The server also counts received bytes, including when `Content-Length` is missing or too small.

All three fields are required by [InquiryCreate](../app/schemas.py).

```json
{
  "source": "form",
  "external_id": "demo-001",
  "raw_payload": {"message": "Could I book a demo?"}
}
```

- `source` and `external_id` must be nonblank strings of at most 100 and 255 characters respectively. Whitespace counts toward the limits and is preserved for duplicate matching.
- `raw_payload` must be a JSON object. It can be empty or include nested JSON values. No specific contact or message key is required. Avoid NUL characters, unpaired Unicode surrogates and non-finite numbers.
- Extra top-level fields are ignored. Callers cannot set the processing status. Repeated JSON keys at any nesting level return `422`, including keys that become identical after escape decoding. Separate requests with the same source and external ID retain the usual duplicate behavior.

Webhook acceptance only confirms storage. For later [AI analysis](architecture.md#ai-input-and-output), prefer a plain-text `raw_payload.message` and put sender fields under `raw_payload.contact`. Omit credentials, payment details and unrelated metadata at the source. The original payload is stored and returned even when the worker excludes fields from the model request.

### Example submission

Use a fresh synthetic inquiry ID and a disposable development database. Stop all workers first. This creates a real pending row that a worker can process later. Use [automated tests](testing.md) for an isolated exercise.

Run this PowerShell block from the repository root with the same development configuration as the API. The client reads the key through the application settings and sends it directly in the header. Avoid logging headers or real customer responses.

```powershell
@'
import httpx
from app.config import get_settings

headers = {"X-API-Key": get_settings().webhook_key()}
with httpx.Client(base_url="http://127.0.0.1:8000", headers=headers, trust_env=False) as client:
    for message in ("Could I book a demo?", "Changed"):
        body = {"source": "form", "external_id": "demo-001", "raw_payload": {"message": message}}
        response = client.post("/webhooks/inquiries", json=body)
        print(response.status_code, response.json())
'@ | .\.venv\Scripts\python.exe -
```

### Responses

**201 Created** returns the saved inquiry immediately. IDs and timestamps vary.

```json
{
  "source": "form",
  "external_id": "demo-001",
  "raw_payload": {"message": "Could I book a demo?"},
  "id": 42,
  "status": "pending",
  "intent": null,
  "urgency": null,
  "confidence": null,
  "extracted_data": null,
  "draft_reply": null,
  "crm_id": null,
  "retry_count": 0,
  "next_retry_at": null,
  "last_error": null,
  "created_at": "2026-01-15T12:00:00Z",
  "updated_at": "2026-01-15T12:00:00Z"
}
```

**200 OK** returns the existing record in the same shape. In the example the ID stays the same and the message remains `Could I book a demo?`. The database enforces uniqueness on `(source, external_id)`. Even with concurrent submissions, only one insert wins. The other requests read the stored row after the conflict. A duplicate never overwrites the original or restarts processing. Results may have changed since the first response if a worker ran. Different sources can reuse an external ID.

Webhook responses omit internal lease and Slack delivery fields. Use the protected review API for inspection and eligible manual retries.

### Errors

| HTTP status | Cause |
| --- | --- |
| `400` | Malformed, repeated or mismatched `Content-Length` within the limit. The HTTP server can also reject invalid framing before FastAPI runs. |
| `401` | Missing, incorrect or repeated `X-API-Key`. |
| `413` | Declared or received body exceeds 256 KiB. |
| `415` | Missing or unsupported media type, charset or content encoding. |
| `422` | Invalid UTF-8, malformed JSON or invalid inquiry fields. |
| `503` | Missing or invalid server key (`Webhook authentication unavailable`) or database failure (`Database unavailable`). |

For example, omitting `raw_payload` returns `422` with this fixed body. Validation responses omit submitted values and exception details.

```json
{"detail":"Invalid inquiry"}
```

The webhook transaction rolls back on database errors. After restoring connectivity, resubmit with the same `source` and `external_id` to avoid inserting a second inquiry.


## GET /admin/monitoring

Send exactly one `X-Admin-API-Key` header. This admin-only endpoint uses `Cache-Control: no-store`. It reads PostgreSQL without changing the schema, claiming work or contacting providers. The two public health endpoints remain independent.

Example for an empty queue

```json
{
  "schema_compatible": true,
  "expected_schema_version": 1,
  "metrics": {
    "status_counts": {"pending": 0, "processing": 0, "completed": 0, "failed": 0, "needs_review": 0, "resolved": 0},
    "pending_backlog": 0,
    "ready_pending": 0,
    "oldest_pending_age_seconds": null,
    "scheduled_retries": 0,
    "scheduled_review_retries": 0,
    "due_retries": 0,
    "expired_processing_leases": 0,
    "expired_review_leases": 0,
    "failed_notifications": 0,
    "uncertain_notifications": 0
  }
}
```

- `200` means the tracked migration history and current P7 layout checks passed. The expected version comes from the running code.
- `401` means missing, incorrect or duplicate credentials.
- `503` with `schema_compatible: false` and `metrics: null` means a missing, incompatible or incomplete schema. Authentication configuration and database failures use the existing sanitized admin error responses.

The snapshot contains aggregate counts only. It gives no worker heartbeat or provider health signal. See [metric definitions and alert thresholds](operations.md#monitoring-and-alerts).

## Administrative review

[Configure an independent admin key](../README.md#enable-operator-access). Send exactly one `X-Admin-API-Key` header on each request. The server compares it in constant time before body parsing or database work. OpenAPI calls this scheme `AdminAPIKey`. The webhook uses a different header and key. Never put credentials in URLs or request bodies.

All five operations return JSON and `Cache-Control: no-store`. Use positive integer inquiry IDs. Success returns `200`.

| Method and path | Result |
| --- | --- |
| `GET /admin/inquiries` | Oldest first by creation time, then ID. Each summary has `id`, `status`, `last_error`, `retry_count`, `created_at` and `updated_at`. Defaults to both `needs_review` and `failed`. Supply one `status` to select any single state, including `resolved`. |
| `GET /admin/inquiries/{id}` | Stored inquiry in the webhook response shape plus `lease_expires_at`, `slack_notified_at`, `urgency_delivery`, `review_delivery`, `review_retry_count` and `review_next_retry_at`. Includes the original payload, analysis and CRM ID. Omits the processing token and masks recognizable credentials in the response copy. |
| `GET /admin/inquiries/{id}/actions` | Administrative action records for this inquiry, highest action ID first. An existing inquiry can have an empty history. |
| `POST /admin/inquiries/{id}/resolve` | Records manual resolution and returns the action. |
| `POST /admin/inquiries/{id}/retry` | Makes an eligible inquiry pending and returns the action. The worker handles subsequent processing. |

Credential checks include the configured database URL and its decoded password, when present. The API rejects a new reason containing a recognized credential. Each history request checks stored reasons against current credentials, so a previously accepted reason can appear as `[redacted]` after rotation. Masking only changes the response copy. The stored reason, sanitized previous error and original inquiry remain unchanged.

[Delivery states](operations.md#slack-and-review) distinguish urgency from review. An alert-only claim stays in `needs_review`. During that claim both mutations return `409`. Acting on an unclaimed scheduled review cancels that schedule. An uncertain urgency delivery blocks manual retry. Resolving a case never sends a notification. The [active review policy](architecture.md#business-rules) can block a retry even when the stored failure would otherwise qualify. See [manual recovery](operations.md#manual-recovery).

Both lists return `{"items":[],"limit":25,"offset":0,"has_more":false}` for an empty first page. Use `limit` from 1 to 100 and a nonnegative `offset` up to 2147483647. Increase offset by limit while `has_more` is true. Concurrent changes can shift pages.

Both POSTs require UTF-8 JSON such as `{"reason":"Verified delivery configuration"}` with exactly one `reason` field and no other fields. Use 1–500 printable characters before trimming. Whitespace-only reasons, controls and detected credentials are rejected. The webhook's 256 KiB size and media restrictions apply. Reasons persist in history. **Never include confidential data.**

Example retry response

```json
{
  "id": 12, "inquiry_id": 42, "action": "retry",
  "previous_status": "needs_review", "new_status": "pending",
  "reason": "Verified delivery configuration",
  "previous_error": "CRM sync failed.", "created_at": "2026-12-15T14:00:00Z"
}
```

For resolution, `action` is `resolve` and `new_status` is `resolved`. Missing previous errors remain null and unrecognized text appears as `Unrecognized failure.`. See [eligibility and recovery](operations.md#manual-recovery).

| Code | Meaning |
| --- | --- |
| 400 / 413 / 415 | Invalid body length, oversized request or unsupported media type/encoding |
| 401 | Missing, incorrect or duplicate admin header |
| 404 | Inquiry does not exist |
| 409 | Invalid transition or blocked retry. Refresh the record and action history. |
| 422 | Invalid ID, status, pagination, JSON or reason |
| 500 / 503 | Internal failure, unavailable admin configuration or database failure |

Detail responses may contain sensitive customer data. Treat all submitted content and generated drafts as untrusted text. Never execute it, render it as HTML or forward it automatically.
