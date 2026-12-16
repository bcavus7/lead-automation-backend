# Architecture

[Setup](../README.md) · [API contract](api.md) · [Worker operations](operations.md)

PostgreSQL holds both the queue and the processing results. The API and worker are separate Python processes sharing one `inquiries` table. A successful webhook response confirms persistence. Processing can finish later, even after the API stops.

[Configuration](../app/config.py) selects development or production before loading settings. The database module builds its engine at import. The API validates its role during FastAPI lifespan startup, and the worker validates before its polling loop. Each integration uses the same validators on demand. See [required variables](../README.md#production-configuration).

## Processing flow

1. The [webhook route](../app/webhook.py) checks the shared key before reading the request body, restricts the representation to UTF-8 JSON and counts incoming bytes up to 256 KiB. [FastAPI](../app/main.py) validates `InquiryCreate` and inserts a `pending` row. A conflict on `(source, external_id)` returns the stored row without scheduling new work.
2. The [worker](../app/worker.py) locks one eligible row, assigns a fresh UUID token and a five-minute lease, then commits. Ordinary claims enter `processing` and clear their due time. Terminal alert retries retain `needs_review` and their due time until the attempt finishes. The pipeline receives a detached inquiry.
3. The [pipeline](../app/pipeline.py) handles an abandoned claim through the [retry policy](operations.md#retries-and-recovery). For ordinary work it validates saved fields as `InquiryAnalysis`. Missing or structurally invalid results require fresh analysis. The worker checks the selected input and validates the result before saving it. It also checks existing analysis against the selected fields before reuse.
4. The first matching business rule determines which external actions to take. When both apply, the worker saves the HubSpot contact ID before contacting Slack.
5. Before a Slack POST the worker commits a `sending` marker for the specific alert. After an acknowledgment it commits `sent` and the latest `slack_notified_at`. For review alerts this also finalizes the review in the same transaction.

## Business rules

[Configuration](../app/config.py) validates an immutable policy. The [rules](../app/rules.py) evaluate safety-checked analysis without making requests or writing to the database. The pipeline applies the decision subject to ownership and delivery checkpoints. The table below shows the default behavior.

| First matching condition | HubSpot | Slack reason | Status after successful actions |
| --- | --- | --- | --- |
| Confidence below `0.7` | Skip | Low confidence | `needs_review` |
| Intent `unknown` | Skip | Unknown intent | `needs_review` |
| Intent `spam` | Skip | None | `completed` |
| High urgency | Sync with a usable sender email | High urgency | `completed` |
| Everything else | Sync with a usable sender email | None | `completed` |

At exactly `0.7`, the remaining rules apply. Low-confidence spam goes to review. A high-urgency inquiry without an email still triggers Slack. The worker never sends a draft to the customer.

| Variable | Default | Accepted values and effect |
| --- | --- | --- |
| `BUSINESS_MIN_AI_CONFIDENCE` | `0.70` | Finite number from 0 through 1. Lower scores require review. Even zero leaves AI safety checks in force. |
| `BUSINESS_REVIEW_INTENTS` | `unknown` | Any recognized intents, including spam. Unknown always requires review even if omitted. Additional matches use the reason `Intent requires review`. |
| `BUSINESS_CRM_ENABLED` | `true` | Only `true` or `false`. Disabling skips CRM calls. |
| `BUSINESS_CRM_INTENTS` | `sales,support,billing,general` | A subset of these four intents. CRM also requires a usable sender email that passed attribution checks. |
| `BUSINESS_NOTIFICATION_MIN_URGENCY` | `high` | `low`, `medium`, `high` (inclusive) or `off`. Ordinary alerts report actual urgency. Review alerts are independent. |

Use lowercase, nonempty comma-separated lists without duplicate or empty entries. Spaces around entries are ignored. Review takes precedence over spam suppression and CRM eligibility. Otherwise spam skips both deliveries. For remaining inquiries, CRM and ordinary notifications are independent. Configuration errors identify the setting and block startup. Model confidence is self-reported.

## AI input and output

[Local checks](../app/ai_safety.py) build a new JSON object without changing the stored `raw_payload`. The model receives only recognized fields. Senders should supply at least one nonblank inquiry text field.

| Input | Selection |
| --- | --- |
| Inquiry text | `subject`, `message`, `body`, `text`, `description`, `question`, `comment`, `comments`, `inquiry`, `details`, `content`, `request` |
| Sender details | `name` or `first_name` and `last_name`, `email`, `phone`, `company` and `job_title`. Sender and contact prefixes are accepted, for example `senderFirstName` or `contact-email`. |
| Containers | The root object and up to four nested levels of `contact`, `contact_info`, `contact_details`, `sender`, `sender_details`, `customer`, `lead`, `data`, `fields`, `form`, `inquiry` or `payload` objects |

The selector ignores case, spaces, underscores and hyphens in recognized keys. For example, `firstName`, `first-name` and `first_name` all map to `first_name`. Both name parts are retained. Other aliases include `fullName`, `emailAddress`, `phoneNumber`, `companyName`, `subjectLine` and `messageText`. Conflicting aliases go to review. The byte limit applies after selection and normalization.

Other keys, including metadata, headers, attachments, payment objects and credential fields, are excluded. Conflicting recognized values, unsupported field shapes, missing text, suspected instruction overrides or recognizable secrets in selected text stop analysis before the API call. Examples include bearer tokens, password assignments, private keys and payment-card-like numbers.

The compact JSON record goes in one user message, separate from fixed instructions. All customer content is treated as untrusted. Tools and automatic truncation are disabled. The input budget is **8,192 UTF-8 bytes** for the selected record, excluding fixed instructions and the output schema. This accommodates a short inquiry and sender details while bounding variable input cost. **800 output tokens** allow room for the five analysis fields and a short draft. Oversized or incomplete results go to review without using partial content.

The worker accepts one completed structured answer. Missing contact fields should be `null`. Non-null details must be printable, nonblank and at most 254 characters. Dedicated sender fields take precedence. The worker checks email syntax and compares phone numbers using 7–15 digits, allowing formatting differences.

Without a dedicated field, each extracted value needs a direct first-person statement such as “My email is…” or “I work at…”. A signature, a bare address or a third-party reference alone cannot authorize CRM synchronization. Contradictory sender addresses and ambiguous free-text candidates go to review.

The worker also compares explicit names, companies and job titles with direct statements such as “My name is…”, “I work for…” and “My role is…”, even if the model omitted the disputed field. A matching first-name introduction is acceptable. A conflict routes the inquiry to review with `unverified_contact` before CRM synchronization. The same checks apply to saved analysis. Attribution does not prove ownership. Model confidence remains a routing signal.

Non-spam drafts must contain letters and fit **600 characters**. Neutral questions such as “Which pricing plan interests you?” or “What deadline are you working toward?” can pass. A question that assumes an offering such as “our lifetime warranty” or “your automatic refund” triggers `unsafe_draft`. The worker also screens for commitments, sensitive information and prices. It checks one- and two-character name parts in direct greetings and thanks, such as “Hi Li,” or “Thanks, Wu.” Spam requires an empty draft. See [review behavior](operations.md#ai-review) and [known detection gaps](limitations.md#drafts-and-contact-accuracy).

## Stored state

The [SQLAlchemy model](../app/models.py) uses a generated integer primary key, PostgreSQL JSONB and timezone-aware timestamps. The [Pydantic schemas](../app/schemas.py) define the public and analysis fields.

| Fields | Meaning |
| --- | --- |
| `id`, `source`, `external_id`, `raw_payload` | Internal identifier, unique source/key pair and original JSON object. |
| `intent`, `urgency`, `confidence`, `extracted_data`, `draft_reply` | Nullable analysis fields. Contact data is a JSONB object. |
| `crm_id`, `slack_notified_at` | Saved contact ID and time of the latest confirmed Slack acknowledgment. |
| `urgency_delivery`, `review_delivery` | Independent Slack outcomes. A legacy timestamp with both states null suppresses both sends conservatively. |
| `review_retry_count`, `review_next_retry_at` | Separate retry budget and due time for alerts about terminal failures. |
| `status`, `retry_count`, `next_retry_at`, `last_error` | Lifecycle state, retries scheduled so far, next eligible time and sanitized failure or review reason. |
| `processing_token`, `lease_expires_at` | Unique claim identifier and expiry. Only a current owner can persist progress. |
| `created_at`, `updated_at` | Creation and latest SQLAlchemy update, including lease renewals. |

`pending` covers new, manually retried and delayed work. `processing` indicates an ordinary claim. The worker can lease a due notification on a `needs_review` row without changing its status. It never claims `completed`, `failed` or `resolved`. A successful automated completion clears the previous error and schedule and retains the retry count. The worker leaves earlier checkpoints in place on failure.

## Human intervention

The [administrative router](../app/admin.py) authenticates before body parsing and uses a separate OpenAPI security scheme. Only `needs_review` and `failed` can transition to `resolved` or back to `pending` under the [retry rules](operations.md#manual-recovery). Each mutation reads the inquiry under PostgreSQL `FOR UPDATE`, checks the locked row and commits the transition and action together. A waiting request sees the committed state. Any insert or commit failure rolls back the transaction.

The `inquiry_actions` table stores the inquiry foreign key, action, old and new statuses, operator reason, sanitized previous error and timestamp. An index on `(inquiry_id, id)` supports newest-first history. The API has no history edit or delete operation. No operator request performs delivery. The worker applies normal input, analysis, ownership and checkpoint checks on resumption.

## Integration boundaries

- [OpenAI](../app/llm.py) makes one Responses API `responses.parse` call per analysis attempt with `store=False` and a 30-second timeout. Intent is one of `sales`, `support`, `billing`, `general`, `spam` or `unknown`. Urgency is `low`, `medium` or `high`. Confidence is a number from 0 through 1. Missing name, email, phone, company and job title should be `null`. Spam requires an empty draft.
- [HubSpot](../app/crm.py) looks up an encoded email through CRM v3 Contacts using `idProperty=email`. It patches by ID, creates on lookup `404`, and resolves a create `409` with another lookup and update. It splits a name at the first space, maps `job_title` to `jobtitle` and omits blank or null properties. The timeout is 15 seconds per request. A second `404` after a conflict schedules reconciliation. Each retry starts with an email lookup. A mismatched update ID goes to review.
- [Slack](../app/slack.py) posts plain text with markdown and link previews disabled. The message contains the inquiry ID, intent, urgency, confidence and reason. Missing analysis values appear as `unknown`. A successful HTTP status and a trimmed `ok` body are both required. Timeout is 15 seconds.

Each client disables automatic retries. Ordinary processing shares one retry budget. [Terminal review alerts](operations.md#slack-and-review) have a separate budget on the same row and use the same worker.

## Concurrency and resumption

Workers order eligible rows by `created_at` then `id`. PostgreSQL `FOR UPDATE SKIP LOCKED` lets other workers move past a locked candidate. Each claim, renewal and progress update uses a short transaction. External calls happen outside those transactions.

The worker renews the lease every 60 seconds and checks ownership before external calls, including each HubSpot request. Each progress write requires the claimed status (`processing` or `needs_review`), the matching token and an unexpired lease. A stale worker stops when that check fails.

On resumption, validated analysis avoids another model call and `crm_id` skips HubSpot. A failed local contact checkpoint can lead to another lookup and update. A durable `sending` marker surviving lease expiry becomes `uncertain` without another Slack request. A scheduled terminal review resumes only its alert, using a controlled reason and saved classification metadata. No transaction spans a provider call. See [delivery risks](limitations.md#delivery-and-recovery).
