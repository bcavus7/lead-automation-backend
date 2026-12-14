# HTTP API

[Start the API](../README.md#4-run-the-api-and-worker) on `http://127.0.0.1:8000`. These are the three [application routes](../app/main.py). FastAPI also serves interactive documentation at `/docs` and `/redoc` and the schema at `/openapi.json`.

**Keep this API private.** There is no authentication or webhook signature verification. Anyone who can reach the webhook and supply an existing key can retrieve the stored inquiry, including its payload and processing results.

## Health checks

Neither GET requires a request body.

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

Send `Content-Type: application/json`. All three fields are required by [InquiryCreate](../app/schemas.py).

```json
{
  "source": "form",
  "external_id": "demo-001",
  "raw_payload": {"message": "Could I book a demo?"}
}
```

- `source` and `external_id` must be strings. Blank strings pass validation and whitespace is preserved. Use stable, nonempty identifiers.
- `raw_payload` must be a JSON object. It can be empty or include nested JSON values. No specific contact or message key is required.
- Extra top-level fields are ignored. Callers cannot set the processing status.

### Example submission

Use a fresh synthetic key and a disposable development database. Stop all workers first. This creates a real pending row that a worker can process later. Use [automated tests](testing.md) for an isolated exercise.

```powershell
$request = @{
    Uri = 'http://127.0.0.1:8000/webhooks/inquiries'
    Method = 'Post'
    ContentType = 'application/json'
    Body = '{"source":"form","external_id":"demo-001","raw_payload":{"message":"Could I book a demo?"}}'
    UseBasicParsing = $true
}
$first = Invoke-WebRequest @request
$first.StatusCode
$first.Content
$request.Body = '{"source":"form","external_id":"demo-001","raw_payload":{"message":"Changed"}}'
$duplicate = Invoke-WebRequest @request
$duplicate.StatusCode
$duplicate.Content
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

**422 Unprocessable Entity** indicates a request validation error. For example, omitting `raw_payload` produces a response like this. Validation details may echo user input.

```json
{
  "detail": [
    {
      "type": "missing",
      "loc": ["body", "raw_payload"],
      "msg": "Field required",
      "input": {"source": "form", "external_id": "demo-001"}
    }
  ]
}
```

**503 Service Unavailable** uses the database error body above. The webhook transaction rolls back on database errors. After restoring connectivity, resubmit with the same key to avoid inserting a second inquiry.
