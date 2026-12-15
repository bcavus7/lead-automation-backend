# Limitations and open decisions

This is a local development backend. The following gaps need decisions or additional work before deployment.

## Intake and data protection

The [webhook](api.md) checks one shared key for the deployment. Any holder can submit any source and retrieve an existing payload and results by repeating its identifiers. There is no per-sender authorization, tenant isolation, provider signature, replay window or automatic key rotation. Duplicate handling prevents a second insert but cannot prove who submitted a request.

The application caps each webhook body at 256 KiB and sanitizes validation errors. It does not enforce rate limits, connection timeouts at the edge or TLS. Health and API documentation routes remain public. Keep development on loopback. Require HTTPS beyond loopback, redact the key header in proxies and tracing systems, and avoid logging request and response bodies.

Raw payloads, extracted contacts and drafts are stored in PostgreSQL. OpenAI receives [selected text and sender fields](architecture.md#ai-input-and-output), which can still include personal information. HubSpot receives extracted properties and Slack receives limited inquiry metadata. Confirm consent, permitted destinations, retention, deletion and access controls. OpenAI `store=False` alone does not establish a data governance policy.

Intake accepts arbitrary JSON objects. The AI selector only follows [recognized fields and containers](architecture.md#ai-input-and-output). Arrays of form entries, arbitrary nested objects, attachments and provider-specific field IDs need upstream mapping. Unsupported structures under recognized keys go to review. Unrecognized keys are omitted and may contain relevant context. Pattern checks can miss secrets in free text, obscure formats, encoded material or other languages. They can also flag benign content. Remove unnecessary data upstream. The original record remains accessible through authenticated duplicate submissions.

## Delivery and recovery

A lease and token protect database writes. They cannot cancel an in-flight request. A timeout, crash or lost lease after an external service acts but before a checkpoint commits can cause a repeated analysis charge, contact update or Slack message. HubSpot email lookup and conflict handling reduce duplicate creation. There is no exactly-once delivery guarantee.

The retry budget is shared and bounded. There is no automatic replay for terminal rows. Before any manual recovery, reconcile external effects against saved results and check whether another worker owns the inquiry.

## Drafts and contact accuracy

Separate instructions, local screening and disabled tools reduce prompt injection risk. A persuasive or obfuscated instruction can still influence classification, urgency or extraction. Structured output and source matching cannot rule out hallucinations, misleading context or deliberately false sender information. Model confidence is self-reported.

Draft checks use English wording and nearby words to flag implied benefits. They can reject a neutral phrase or miss a paraphrase, a distant qualifier or an invented fact. Short names also occur as ordinary words. The targeted check looks for them after common greetings or thanks with punctuation, a line break or the end of the draft. It can miss other uses and unusual formatting. Review every draft before use. The application never sends replies.

Explicit sender fields and recognizable first-person statements provide attribution only. The worker avoids treating “I am…” alone as a contradiction because it often describes a need or interest. This can miss an introduction using that wording. Quoted statements, aliases, unusual phrasing and other languages can also lead to missed conflicts or unnecessary review. No email or phone ownership check is performed. Splitting a name at its first space is approximate. Nonempty extracted properties can overwrite existing contact values.

## Human review

`needs_review` records a reason in PostgreSQL. A Slack alert can fail, and `failed` rows may have no alert. Operators must [inspect both states](operations.md#inspect-the-queue). There is no review UI, assignee, acknowledgment, approval, resolution or requeue endpoint. Confirm who monitors the queue, investigates missed alerts and authorizes corrective action.

## Configuration and migrations

- Production mode requires explicit `APP_ENV=production` injection. The deployment platform must handle secret storage, delivery and rotation. Restart processes after changes, especially when switching database URLs.
- [Configuration validation](../README.md#production-configuration) checks syntax and required values offline. Credentials can still be expired or lack permissions. Development defers integration checks until use. Health checks cannot confirm provider access, worker progress or schema compatibility. [Testing](testing.md) disables local file loading and requires a separate test database URL.
- The Compose database settings are defined in YAML independently of the application URL. Editing `.env` does not change credentials in an initialized PostgreSQL volume.
- The [explicit schema upgrade](operations.md#schema-upgrades) handles missing tables and specific reliability additions. It has no migration history, downgrade path or general repair for incorrect column types and constraints.

## Decisions before deployment

**Client rules.** Confirm the confidence threshold, spam precedence, urgency criteria, CRM overwrite policy and Slack destination. Define what qualifies as a high-value sale and how to route or escalate it. No client-specific high-value rule exists.

**Security and deployment.** Decide which senders may share access and whether signed requests are needed. Establish transport encryption, traffic controls, restricted database and provider privileges, secret management and rotation. Define a deployment process for both Python processes, including supervision, graceful shutdown, schema changes and rollback. The sample Compose credentials and volume are for local use.

**Operations.** Define monitoring for queue age, retry volume, expired leases, review backlog, failed notifications and provider costs. Assign alert ownership, protect logs, schedule backups and rehearse restores. The repository provides no automated production monitoring or recovery runbook for these tasks.
