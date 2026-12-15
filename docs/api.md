# HTTP API

[Start the API](../README.md#4-run-the-api-and-worker) on `http://127.0.0.1:8000`. These are the three [application routes](../app/main.py). FastAPI also serves interactive documentation at `/docs` and `/redoc` and the schema at `/openapi.json`.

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
- Extra top-level fields are ignored. Callers cannot set the processing status.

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

Both responses omit `processing_token`, `lease_expires_at` and `slack_notified_at`. There is no dedicated inquiry lookup, update or replay endpoint.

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
