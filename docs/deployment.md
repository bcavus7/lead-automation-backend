# Deployment and recovery

## Verified staging history

| GitHub Actions evidence | Result |
| --- | --- |
| [Pull request](https://github.com/bcavus7/lead-automation-backend/actions/runs/49909909956) and [main after merge](https://github.com/bcavus7/lead-automation-backend/actions/runs/49910449389) | Hosted test and Docker build jobs passed. The suite contains [631 backend tests](testing.md) plus a separate offline rollback script. AWS steps were skipped. |
| [Earlier main deployment](https://github.com/bcavus7/lead-automation-backend/actions/runs/49902305582) | ECR publication and digest verification succeeded. The EC2 staging deployment through Systems Manager (SSM) passed. |
| [Manual rollback drill](https://github.com/bcavus7/lead-automation-backend/actions/runs/49906611357) | The intentionally failing image was published. The deployment job failed as designed and explicitly reported successful rollback to the last verified image. |

These runs establish historical staging behavior. They do not establish current resource availability or deletion, production hosting, or live OpenAI, HubSpot or Slack delivery.

## Deployment controls

The [Backend CI workflow](../.github/workflows/ci.yml) runs tests before building and inspecting the [Docker image](../Dockerfile). The following repository variables control successful pushes to `main`. Set literal `true` to enable a switch. Leave it unset or set `false` to disable it.

| `ECR_PUBLISH_ENABLED` | `STAGING_DEPLOY_ENABLED` | Result |
| --- | --- | --- |
| Off | Either | Tests and Docker build only |
| On | Off | Also publish or verify the immutable commit SHA tag in private ECR |
| On | On | Also send the verified digest to staging if the commit is still the remote `main` HEAD |

Pull requests and other branches run CI without AWS. Their PostgreSQL and Python base image pulls are anonymous and can hit [Docker Hub pull limits](https://docs.docker.com/docker-hub/usage/pulls/), particularly on shared runner addresses. Check for HTTP 429 and retry after the limit resets. Keep credentials out of PR steps. Trusted main pushes and enabled drills authenticate to Docker Hub using temporary configuration.

Only the [manual drill](#manual-staging-rollback-drill) uses `workflow_dispatch`. It requires both switches, `main` and explicit opt-in. Changing a switch does not start a workflow, stop an existing deployment or remove resources.

## Recreate or reactivate AWS staging

**Operator instructions, not independently tested end to end.** Use the verified history above as evidence for the original setup only. These steps assume a single AWS account in `us-east-2`. Use a separately authorized provisioning identity. Keep both switches off until the relevant checks below pass.

### 1. Inventory and prepare storage

Check existing ECR repositories, EC2 instances, disks, instance profiles, SSM documents and backups before creating anything. If resuming a host, preserve its Docker volume and matching `/var/lib/lead-automation-staging/` directory. Back them up before upgrades. A fresh installation starts with an empty database. Never pair an existing volume with newly generated credentials.

Create or verify the private ECR repository `lead-automation` with [immutable tags](https://docs.aws.amazon.com/AmazonECR/latest/userguide/image-tag-mutability.html). Retain the last verified manifest and layers. The workflow checks for a full commit SHA tag, skips an existing immutable tag, and compares the push digest to ECR on new uploads.

### 2. Separate IAM permissions

Scope repository actions to the staging repository. Keep host management and provisioning permissions out of the CI identity.

| Principal | Permissions and scope |
| --- | --- |
| GitHub Actions publisher | `ecr:GetAuthorizationToken` on `*`. On the repository grant `ecr:DescribeImages`, `ecr:BatchCheckLayerAvailability`, `ecr:BatchGetImage`, `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` and `ecr:PutImage`. See [ECR push permissions](https://docs.aws.amazon.com/AmazonECR/latest/userguide/image-push-iam.html). |
| Same GitHub identity for deployment | Allow `ssm:SendCommand` only on the custom document and the intended EC2 instance. Grant `ssm:GetCommandInvocation` on `*` for polling status and response code. Restrict the region. Do not grant arbitrary shell documents. See the [SSM action and resource table](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awssystemsmanager.html). |
| EC2 instance profile | Create a role trusted by EC2. Attach [AmazonSSMManagedInstanceCore](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AmazonSSMManagedInstanceCore.html) or equivalent. Allow `ecr:GetAuthorizationToken` on `*` and `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer` and `ecr:BatchCheckLayerAvailability` on this repository for pulls. No push access is needed. |

Both sides derive the registry account using [STS GetCallerIdentity](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html). It needs no separate allow. The host script ignores static AWS credentials and uses the instance role.

### 3. Prepare the EC2 host
If reusing a stopped staging instance, start it and wait for it to show Online in Systems Manager before enabling staging deployment.

1. Use a dedicated x86-64 Linux instance with the profile attached, IMDSv2 enabled, encrypted persistent storage and enough space for PostgreSQL and two releases. No inbound API, database or SSH ports are required for SSM deployment.
2. Provide host DNS and outbound HTTPS for [Systems Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html), STS, [ECR API and registry plus S3 layer downloads](https://docs.aws.amazon.com/AmazonECR/latest/userguide/vpc-endpoints.html), and Docker Hub for PostgreSQL. If host internet access is restricted, provide the required endpoints and pre-load `postgres:18` through an approved route.
3. Install and start Docker Engine and SSM Agent. Use [SSM Agent 3.3.2746.0 or newer](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-troubleshooting.html) for environment variable interpolation. Confirm the node is online in Systems Manager. Install AWS CLI v2, a system-wide Compose plugin supporting `up --wait`, Bash, OpenSSL, GNU coreutils and `flock`. Verify these commands in the agent's root execution context.
4. Transfer the reviewed [staging Compose file](../compose.staging.yml) and [deployment script](../deploy/staging-deploy.sh) from the same revision through an approved administrative channel. From the directory containing those files in their repository layout, run on the host:

```bash
sudo install -d -o root -g root -m 0755 /opt/lead-automation/deploy
sudo install -o root -g root -m 0644 compose.staging.yml /opt/lead-automation/compose.staging.yml
sudo install -o root -g root -m 0700 deploy/staging-deploy.sh /opt/lead-automation/deploy/staging-deploy.sh
sudo bash -n /opt/lead-automation/deploy/staging-deploy.sh
sudo docker compose version
sudo docker image inspect postgres:18 >/dev/null || sudo docker pull postgres:18
```

The workflow sends only a digest. It does not copy or update host files. The host's PostgreSQL pull can also be rate limited. The runner's Docker Hub login is temporary and never transferred to EC2.

### 4. Register the command and configure GitHub

1. In Systems Manager in the same region, create a **Command** document named `LeadAutomation-StagingDeploy` using [the exact JSON](../deploy/staging-ssm-document.json). If it exists, compare the default version with the reviewed document before updating. Confirm the default uses schema 2.2, one `ImageDigest` parameter, `ENV_VAR` interpolation and the fixed script path. The command accepts only `sha256:` followed by 64 lowercase hexadecimal characters.
2. In **Settings → Secrets and variables → Actions**, set repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` for read-only public pulls. Set `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` for the restricted GitHub identity before enabling publication. Keep keys out of source, logs and host files. The built-in GitHub token reads the current main HEAD.
3. Set repository variable `STAGING_INSTANCE_ID` privately to the intended managed instance. Check the IAM target matches. Set `ECR_PUBLISH_ENABLED` and `STAGING_DEPLOY_ENABLED` to `false` initially. Do not add provider keys or staging database passwords to GitHub.

### 5. Establish a verified baseline

1. With both switches off, confirm a reviewed main build passes CI. Enable only `ECR_PUBLISH_ENABLED`. On the next approved push to `main`, confirm the image is published and its full SHA tag resolves to the reported digest.
2. Enable `STAGING_DEPLOY_ENABLED` as well. Trigger a normal approved push to `main` and watch **Backend CI → deploy-staging**. A stale commit is skipped. Confirm SSM actually ran and succeeded. Never use the intentional failure drill for initial deployment.
3. Confirm the [checks below](#automated-staging-rollback) passed and the host's saved digest matches the released image. Rehearse rollback only after a working baseline exists. To pause future deployments, disable staging first and then disable publishing if desired. Inventory and retire resources separately when authorized.

## Automated staging rollback

GitHub serializes deployments and the host holds a file lock. On first use the script creates independent database, webhook and admin secrets in a mode-0600 `credentials.env` under the root-only state directory. It refuses to regenerate a missing file when the staging volume exists. The API, worker, migration container and PostgreSQL 18 share one internal network with no host ports. The worker receives only synthetic provider credentials. Use synthetic records only.

The script stops the writers, waits for PostgreSQL, runs the candidate migration and starts the API alone. Inside the container it checks `/health`, `/health/db`, authenticated `/admin/monitoring` schema compatibility, and rejection of missing and invalid webhook keys. It verifies a synthetic insert (201) and duplicate (200) against one pending row, removes only the matching probe and confirms cleanup. It then starts the worker, checks its startup event and verifies both running images against the requested digest.

The first fully verified deployment establishes the rollback baseline. Under the deployment lock, the script atomically replaces `/var/lib/lead-automation-staging/last-known-good.digest` only after the API, schema, authentication, intake, deduplication, cleanup, worker and image checks pass. Retain the referenced image in ECR and preserve the host state directory and PostgreSQL volume.

- Preparation failures before shutdown leave the existing deployment alone. A failed release after shutdown stops the API and worker and permits one rollback attempt.
- The saved image checks the current schema in a read-only transaction before application startup. Rollback runs no migrations, restores no backups and repeats the same application checks. It cannot undo committed migrations, data changes or external effects.
- SSM exit code `42` means the prior image passed verification again. GitHub Actions still fails the candidate. For a missing baseline, incompatible schema or unsuccessful rollback, inspect SSM and service state before intervening. Keep writers stopped and deploy a compatible fix. A corrupt digest is rejected before shutdown.

The CI test job also runs `bash deploy/test-staging-rollback.sh`. Run it from the repository root on Linux with Bash, OpenSSL, flock and standard shell utilities. The tests use temporary host state and mock both CLIs. No cloud credentials or running Docker engine are needed.

### Manual staging rollback drill

**Expect a staging interruption and a failed GitHub Actions run.** Schedule a maintenance window. Confirm the host has the rollback script, a successful baseline for the current schema, and access to its saved image. Record the baseline digest before starting. Use the current deployed revision of `main` so the drill does not introduce new migrations. Candidate migrations run normally and cannot be undone by image rollback.

1. Confirm `STAGING_INSTANCE_ID` points to the intended isolated staging host and both `ECR_PUBLISH_ENABLED` and `STAGING_DEPLOY_ENABLED` are `true`. Keep other releases out of the drill window.
2. In GitHub Actions, select **Backend CI → Run workflow**, choose **main**, check the **rollback_drill** boolean and run. An unchecked input, another branch or disabled staging skips the drill.
3. After tests, CI builds the normal backend locally, then derives a separate image whose default command exits with code `73`. CI verifies that exit code and publishes only `rollback-drill-<run_id>-<run_attempt>`. The drill never publishes a commit SHA tag. The verified ECR digest follows the usual main HEAD check and SSM path.
4. Confirm the candidate failed during API startup. Compose overrides the command for migrations, while the API uses the intentionally failing default. The saved image must pass the read-only schema check and full staging verification.
5. Look for SSM response code `42` and the CI error **Staging deployment failed. Rollback to the last verified image succeeded.** Confirm the saved digest is unchanged and both API and worker run that release. A stale-commit skip, a generic failure or an unexpected successful candidate does not demonstrate rollback.

If recovery is unverified, inspect SSM and the staging services before proceeding. Retain the known-good image and apply the repository's retention policy to drill tags. Restore the deployment enablement setting if it was changed for the exercise.

## Manual production example

Production hosting remains unverified. The [production example](../compose.production.yml) runs a single API and worker with external PostgreSQL. Use a Linux Docker engine with current Compose v2 or later and plan a maintenance window for upgrades. The remaining commands apply only to that example.

### Build and configure

From the repository root in PowerShell, select a unique release tag. Build once from the reviewed source and retain the previous image and configuration for rollback. For another host, transfer the same image through a trusted registry and set `LEAD_IMAGE` to its immutable digest reference.

```powershell
$env:COMPOSE_DISABLE_ENV_FILE = '1'
$env:LEAD_IMAGE = 'lead-automation:release-001'
docker build --pull --tag $env:LEAD_IMAGE .
if ($LASTEXITCODE) { throw 'Build failed' }
$compose = @('-f', 'compose.production.yml')
```

The [Dockerfile](../Dockerfile) defaults to the API, runs as UID 10001 and installs runtime dependencies only. Review base image and dependency security updates before each release.

Inject the [production settings](../README.md#production-configuration) into the deployment shell through your secret manager. Compose evaluates all required variables even for single-service commands. Each container receives only its listed variables.

- Set `DATABASE_URL` to a private PostgreSQL host reachable from the containers. Loopback inside a container points to itself. Require verified TLS and mount any necessary CA files read-only at the configured paths for all three services. No database port is published.
- Supply `WEBHOOK_API_KEY` and optionally a distinct `ADMIN_API_KEY` for the API. Supply `OPENAI_API_KEY`, `HUBSPOT_ACCESS_TOKEN` and `SLACK_WEBHOOK_URL` for the worker. `OPENAI_MODEL` defaults to `gpt-4.1-mini`.
- Keep secrets out of images, source, command history, rendered Compose output and logs. Restrict Docker daemon access since container environments are inspectable. Recreate affected containers after rotation. The example shares one database login with the migration job. Separate DDL privileges from runtime grants on the target platform.

### Migrate and start

The Compose example passes all five [business settings](architecture.md#business-rules) to both API and worker. Recreate both services for [policy changes](operations.md#changing-business-policy). The example and production worker still require a HubSpot token when CRM delivery is disabled.

First validate with `docker compose @compose config --quiet`. Stop on any error. For an existing installation drain traffic and follow the shutdown steps below. Verify a restorable [backup](recovery.md) of the actual target before changing it. The local backup examples require adaptation for external PostgreSQL.

```powershell
docker compose @compose up --force-recreate --exit-code-from migrate migrate
if ($LASTEXITCODE) { throw 'Keep services stopped and investigate migration failure' }
docker compose @compose up -d api worker
if ($LASTEXITCODE) { throw 'Check service status before admitting traffic' }
docker compose @compose ps -a
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/health/db
```

The one-shot service runs `python -m app.init_db`. Both services depend on successful completion. Compose may repeat the safe version check on `up`. Treat any such start as a migration operation. Engine restarts alone do not run migrations. The worker can immediately deliver pending work, so verify the database, queue and provider destinations before starting it.

Allow time for startup. Confirm both probes return `ok`, check schema compatibility via [monitoring](api.md#get-adminmonitoring) and verify worker events independently. The container health check probes API liveness only. Restart policies handle exits. An unhealthy running container needs separate alerting and intervention.

### HTTPS and shutdown

Publish only through a host reverse proxy terminating HTTPS with a trusted, automatically renewed certificate. Forward to `127.0.0.1:8000`, restrict public routes to required intake paths, keep administration private, enforce request limits and redact headers and bodies. Keep traffic disabled until checks pass.

Drain the proxy, then stop intake and processing in order. Keep the release settings available for Compose interpolation.

```powershell
docker compose @compose stop api
docker compose @compose stop worker
docker compose @compose logs --tail 20 worker
```

The API has 30 seconds for graceful shutdown within a 45-second stop window. SIGTERM wakes an idle worker or lets its current attempt finish. Check for `worker_stopped`. After five minutes Docker can force termination. Investigate expired leases and uncertain deliveries before restarting.

### Rollback

Keep traffic drained and both services stopped. Confirm the previous release supports the current schema and persisted data. If compatible, restore its settings and image reference and repeat the migration and startup checks. There is no automatic downgrade. If incompatible, prefer a forward fix or [restore separately](recovery.md), reconcile writes and external deliveries since backup, and point the compatible release at the verified replacement. Preserve the original database.
