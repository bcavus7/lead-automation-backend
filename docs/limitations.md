# Limitations and open decisions

The [offline acceptance checks](acceptance.md) cover reusable backend behavior. Each deployment still requires the following decisions and controls.

## Intake and data protection

The [webhook](api.md) checks one shared key for the deployment. Any holder can submit any source and retrieve an existing payload and results by repeating its identifiers. There is no per-sender authorization, tenant isolation, provider signature, replay window or automatic key rotation. Duplicate handling prevents a second insert but cannot prove who submitted a request.

The application caps each webhook body at 256 KiB and sanitizes validation errors. It does not enforce rate limits, connection timeouts at the edge or TLS. Health and API documentation routes remain public. Keep development on loopback. Require HTTPS beyond loopback, redact the key header in proxies and tracing systems, and avoid logging request and response bodies.

Raw payloads, extracted contacts and drafts are stored in PostgreSQL. OpenAI receives [selected text and sender fields](architecture.md#ai-input-and-output), which can still include personal information. HubSpot receives extracted properties and Slack receives limited inquiry metadata. Confirm consent, permitted destinations, retention, deletion and access controls. OpenAI `store=False` alone does not establish a data governance policy.

Intake accepts arbitrary JSON objects. The AI selector only follows [recognized fields and containers](architecture.md#ai-input-and-output). Arrays of form entries, arbitrary nested objects, attachments and provider-specific field IDs need upstream mapping. Unsupported structures under recognized keys go to review. Unrecognized keys are omitted and may contain relevant context. Pattern checks can miss secrets in free text, obscure formats, encoded material or other languages. They can also flag benign content. Remove unnecessary data upstream. The original record remains accessible through authenticated duplicate submissions.

## Delivery and recovery

A lease and token protect database writes. They cannot cancel an in-flight request. A timeout, crash or lost lease after an external service acts but before a checkpoint commits can cause a repeated analysis charge or contact update. HubSpot email lookup and conflict handling reduce duplicate creation. There is no exactly-once delivery guarantee.

Ordinary retries share a bounded budget. A terminal review alert has its own bounded recovery schedule. Slack cannot confirm whether an interrupted request reached the channel. Conservatively suppressing an uncertain send can miss an alert, including a crash between marking `sending` and making the request. An old untyped timestamp may suppress a different alert. A manual resend, inaccurate rejection or external replay can still duplicate delivery. Reconcile provider records before intervening.

## Drafts and contact accuracy

Separate instructions, local screening and disabled tools reduce prompt injection risk. A persuasive or obfuscated instruction can still influence classification, urgency or extraction. Structured output and source matching cannot rule out hallucinations, misleading context or deliberately false sender information. Model confidence is self-reported.

Draft checks use English wording and nearby words to flag implied benefits. They can reject a neutral phrase or miss a paraphrase, a distant qualifier or an invented fact. Short names also occur as ordinary words. The targeted check looks for them after common greetings or thanks with punctuation, a line break or the end of the draft. It can miss other uses and unusual formatting. Review every draft before use. The application never sends replies.

Explicit sender fields and recognizable first-person statements provide attribution only. The worker avoids treating “I am…” alone as a contradiction because it often describes a need or interest. This can miss an introduction using that wording. Quoted statements, aliases, unusual phrasing and other languages can also lead to missed conflicts or unnecessary review. No email or phone ownership check is performed. Splitting a name at its first space is approximate. Nonempty extracted properties can overwrite existing contact values.

## Human review

A Slack alert can fail, and `failed` rows may have no alert. Assign responsibility for [review and manual recovery](operations.md#manual-recovery). One shared administrative key grants access to all inquiries and actions. It cannot establish individual identity. There is no dashboard, assignment, separate approval role, bulk recovery or API for changing history. Database administrators can still alter records. Keep operator reasons free of confidential data.

Restrict administrative HTTP routes to trusted networks and authorized operators. Enforce HTTPS beyond loopback and redact both authentication headers, bodies and responses in proxies, logs and tracing. Public OpenAPI describes the routes even when disabled. Detail responses contain sensitive customer data and untrusted drafts. `no-store` does not prevent copying or screen capture.

Masking in inquiry details and action history is heuristic. It can miss confidential values, unusual encodings and credentials no longer configured. A short password can also hide unrelated text. Stored data remains intact, so keep secrets out of payloads and operator reasons even when a response masks them.

Retry authorization depends on exact worker messages. New or legacy wording may require manual investigation. Repeated manual retries across separate failures can incur charges and duplicate external effects. There is no request idempotency key. Inspect history before repeating a request. Generated replies always need human review.

## Configuration and migrations

- Production mode requires explicit `APP_ENV=production` injection. The deployment platform must handle secret storage, delivery and rotation. Restart processes after changes, especially when switching database URLs.
- [Configuration validation](../README.md#production-configuration) checks syntax and required values offline. Credentials can still be expired or lack permissions. Development defers integration checks until use. Health checks cannot confirm provider access, worker progress or schema compatibility. [Testing](testing.md) disables local file loading and requires a separate test database URL.
- The Compose database settings are defined in YAML independently of the application URL. Editing `.env` does not change credentials in an initialized PostgreSQL volume.
- [Explicit migrations](operations.md#schema-upgrades) track ordered versions and check known project layouts. They do not audit every default, index, constraint or permission, repair arbitrary drift or support in-place downgrades. The advisory lock coordinates cooperating initializers. Stop application writers and other DDL separately.

## Decisions before deployment

**Client rules.** Agree on the [five policy settings](architecture.md#business-rules), contact overwrite behavior and Slack destination during [onboarding](client-onboarding.md). Review always precedes spam handling. The policy applies across the deployment and pending work uses current settings. No client-specific high-value rule exists.

**Security and deployment.** Decide which senders may share access and whether signed requests are needed. Establish transport encryption, traffic controls, restricted database and provider privileges, secret management and rotation. Rehearse the [manual container release and rollback](deployment.md) on the target platform. The database credentials and volume in the development Compose file are for local use.

**Operations.** The [monitoring endpoint](api.md#get-adminmonitoring) exposes a database snapshot. It provides no worker heartbeat, provider probe, historical trends or alert delivery. The shared admin key also grants write access. Limit polling frequency and protect the key. Configure independent process monitoring and provider cost alerts at deployment. Assign alert ownership, protect logs, schedule backups and rehearse restores. The [recovery procedure](recovery.md) is manual. Scheduling, secure off-host storage, monitoring and point-in-time recovery remain deployment responsibilities.
