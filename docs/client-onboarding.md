# Client onboarding checklist

Use this checklist for one deployment and one trust boundary. Record decisions, owners and open issues in the client's approved workspace. Keep secrets and real inquiries out of the handoff documents.

## 1. Agree on scope

- [ ] Name the business owner, technical contact, review team, incident contact and release approver. Agree on supported hours, escalation times and who follows up with customers. Replies remain drafts.
- [ ] List intake systems, expected volume and bursts, languages, sample messages, and the stable `source` and `external_id` pair each sender will supply. Map message text and sender fields to the [webhook contract](api.md#post-webhooksinquiries). Test duplicates and missing contacts with synthetic examples.
- [ ] Confirm that every webhook key holder may retrieve an existing inquiry by its identifier pair. Use separate deployments and data stores for unrelated clients. Record any need for signed webhooks, user accounts or scoped authorization as additional work.

## 2. Agree on routing

Start with the [documented defaults](architecture.md#business-rules). Record the chosen value and an example expected outcome for each setting. This illustrative policy routes billing to review, restricts CRM to sales and support, and alerts on medium or high urgency.

```dotenv
BUSINESS_MIN_AI_CONFIDENCE=0.80
BUSINESS_NOTIFICATION_MIN_URGENCY=medium
BUSINESS_CRM_ENABLED=true
BUSINESS_CRM_INTENTS=sales,support
BUSINESS_REVIEW_INTENTS=unknown,billing
```

- [ ] Test scores just below and exactly at the threshold. Unknown always requires review. Review precedes spam suppression. Neither spam nor unknown can sync to CRM. AI safety checks remain mandatory.
- [ ] Agree whether nonblank extracted fields may overwrite HubSpot values. A usable sender email is required. Agree on who monitors missed or uncertain Slack deliveries even if ordinary alerts are `off`.
- [ ] Obtain approval for pending work to use changed rules. Follow the [restart procedure](operations.md#changing-business-policy). The deployment has one policy and no policy history. Custom scoring, deal creation and client-specific escalation require separate scope.

## 3. Provision access

Use separate staging and production secrets, injected through a secret manager. Record secret references, owners, rotation dates and revocation procedures. Validate permissions in an authorized environment before rollout.

| Access | Required decision or check |
| --- | --- |
| Intake and administration | Generate independent [webhook and admin keys](../README.md#generate-a-webhook-key). Restrict the admin key to trusted operators. It also authorizes mutations when used for monitoring. |
| PostgreSQL | Provide a private `DATABASE_URL`, verified TLS, runtime data and sequence permissions, and a controlled migration role with schema privileges. The Compose example shares a login by default. |
| OpenAI | Confirm project, model access for structured Responses, allowed data, budget and usage alerts. Supply `OPENAI_API_KEY` and select `OPENAI_MODEL`. |
| HubSpot | Verify the intended account and contact lookup, create and update permissions for `HUBSPOT_ACCESS_TOKEN`. Production still requires a token with CRM disabled. |
| Slack | Provision `SLACK_WEBHOOK_URL` for an approved restricted channel. Confirm who may see inquiry metadata and who responds to alerts. |

## 4. Approve data handling

- [ ] Map original payloads, extracted contacts, analysis, drafts and action history in PostgreSQL. Minimize inputs upstream. Agree on disclosure of [selected fields](architecture.md#ai-input-and-output) to OpenAI, contact properties to HubSpot and inquiry ID, intent, urgency, confidence and reason to Slack.
- [ ] Record approvals for processing, geography and subprocessors. Agree on access, encryption, retention periods, deletion requests, backup expiry and restore handling across each destination, logs and exports. Assign owners for manual steps. There is no automatic retention or cross-provider deletion workflow.
- [ ] Keep credentials, customer content and drafts out of operator reasons and logs. Review [safety limits](limitations.md) with operators. Human reviewers must verify sender information and draft accuracy.

## 5. Release and handoff

- [ ] Rehearse [deployment and rollback](deployment.md), explicit migrations and [restore verification](recovery.md). Agree on recovery time and acceptable data loss. Configure HTTPS, private administration, traffic limits, independent worker supervision, monitoring and incident alerts.
- [ ] Run the [offline demonstration and suite](acceptance.md). Separately validate the selected policy and actual permissions with approved synthetic cases in staging. Include provider failures, ambiguous delivery and reconciliation.
- [ ] Record the release identifier, policy, evidence, unresolved risks, remediation owners, support terms and approval decision. Transfer runbooks and account ownership securely, then revoke temporary access. Keep rollout blocked until the responsible approver authorizes it.
