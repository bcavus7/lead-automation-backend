# Limitations and open decisions

This is a local development backend. The following gaps need decisions or additional work before deployment.

## Intake and data protection

The [webhook](api.md) accepts unauthenticated JSON. There is no sender verification, tenant isolation, replay window, application rate limit or explicit body-size limit. Duplicate keys protect against a second insert but can disclose the original payload and results to another caller. Validation errors can also echo input. Keep the service on loopback and use synthetic data.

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

- Database configuration loads the root `.env` at import and requires `DATABASE_URL` immediately. OpenAI and HubSpot read process variables on use. Slack also calls `load_dotenv` on each send. Existing environment values win, so editing the file is not a reliable way to refresh running processes.
- Service credentials are checked only when their stage runs. Health checks cannot confirm provider access, worker progress or schema compatibility. [Testing](testing.md) disables dotenv and requires a separate shell variable absent from `.env.example`.
- The Compose database settings are defined in YAML independently of the application URL. Editing `.env` does not change credentials in an initialized PostgreSQL volume.
- The [explicit schema upgrade](operations.md#schema-upgrades) handles missing tables and specific reliability additions. It has no migration history, downgrade path or general repair for incorrect column types and constraints.

## Decisions before deployment

**Client rules.** Confirm the confidence threshold, spam precedence, urgency criteria, CRM overwrite policy and Slack destination. Define what qualifies as a high-value sale and how to route or escalate it. No client-specific high-value rule exists.

**Security and deployment.** Establish authenticated intake, transport encryption, request limits, restricted database and provider privileges, secret management and rotation. Define a deployment process for both Python processes, including supervision, graceful shutdown, schema changes and rollback. The sample Compose credentials and volume are for local use.

**Operations.** Define monitoring for queue age, retry volume, expired leases, review backlog, failed notifications and provider costs. Assign alert ownership, protect logs, schedule backups and rehearse restores. The repository provides no automated production monitoring or recovery runbook for these tasks.
