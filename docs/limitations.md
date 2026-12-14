# Limitations and open decisions

This is a local development backend. The following gaps need decisions or additional work before deployment.

## Intake and data protection

The [webhook](api.md) checks one shared key for the deployment. Any holder can submit any source and retrieve an existing payload and results by repeating its identifiers. There is no per-sender authorization, tenant isolation, provider signature, replay window or automatic key rotation. Duplicate handling prevents a second insert but cannot prove who submitted a request.

The application caps each webhook body at 256 KiB and sanitizes validation errors. It does not enforce rate limits, connection timeouts at the edge or TLS. Health and API documentation routes remain public. Keep development on loopback. Require HTTPS beyond loopback, redact the key header in proxies and tracing systems, and avoid logging request and response bodies.

Raw payloads, extracted contacts and drafts are stored in PostgreSQL. The worker can send the entire payload to OpenAI, extracted properties to HubSpot and limited inquiry metadata to Slack. Confirm consent, permitted destinations, retention, deletion and access controls. OpenAI `store=False` alone does not establish a data governance policy.

## Delivery and recovery

A lease and token protect database writes. They cannot cancel an in-flight request. A timeout, crash or lost lease after an external service acts but before a checkpoint commits can cause a repeated analysis charge, contact update or Slack message. HubSpot email lookup and conflict handling reduce duplicate creation. There is no exactly-once delivery guarantee.

The retry budget is shared and bounded. There is no automatic replay for terminal rows. Before any manual recovery, reconcile external effects against saved results and check whether another worker owns the inquiry.

## Drafts and contact accuracy

Structured output validates fields and allowed values. Classification, confidence and extracted details can still be wrong. Instructions tell the model to ignore embedded instructions and avoid unsupported promises, prices, refunds and follow-up commitments. Review drafts before use. The application never sends them.

A nonblank extracted email can trigger a CRM update without verification of address ownership. Splitting a name at its first space is approximate. Nonempty extracted properties can overwrite existing contact values.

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
