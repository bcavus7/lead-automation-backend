# Manual container deployment

Use a Linux Docker engine with current Compose v2 or later. The [production example](../compose.production.yml) runs a single API and worker with an external PostgreSQL database. Production releases remain manual. Plan a maintenance window for upgrades.

## Automated staging rollback

The [workflow](../.github/workflows/ci.yml) publishes verified main builds to ECR. With `STAGING_DEPLOY_ENABLED=true` it checks the current main commit and requests deployment through SSM on `STAGING_INSTANCE_ID`. Install the updated [script](../deploy/staging-deploy.sh) at `/opt/lead-automation/deploy/staging-deploy.sh` alongside the existing project layout on the host. The [staging stack](../compose.staging.yml) has no host ports and uses synthetic provider settings.

The first fully verified deployment establishes the rollback baseline. Under the deployment lock, the script atomically replaces `/var/lib/lead-automation-staging/last-known-good.digest` only after the API, schema, authentication, intake, deduplication, cleanup, worker and image checks pass. Retain the referenced image in ECR and preserve the host state directory and PostgreSQL volume.

- Preparation failures before shutdown leave the existing deployment alone. A failed release after shutdown stops the API and worker and permits one rollback attempt.
- The saved image checks the current schema in a read-only transaction before application startup. Rollback runs no migrations, restores no backups and repeats the same application checks. It cannot undo committed migrations, data changes or external effects.
- SSM exit code `42` means the prior image passed verification again. GitHub Actions still fails the candidate. For a missing baseline, incompatible schema or unsuccessful rollback, inspect SSM and service state before intervening. Keep writers stopped and deploy a compatible fix. A corrupt digest is rejected before shutdown.

The CI test job also runs `bash deploy/test-staging-rollback.sh`. Run it from the repository root on Linux with Bash, OpenSSL, flock and standard shell utilities. The tests use temporary host state and mock both CLIs. No cloud credentials or running Docker engine are needed.

### Manual staging rollback drill

**Expect a staging interruption and a failed GitHub Actions run.** Schedule a maintenance window. Confirm the host has the rollback script, a successful baseline for the current schema, and access to its saved image. Record the baseline digest before starting. Use the current deployed revision of `main` so the drill does not introduce new migrations. Candidate migrations run normally and cannot be undone by image rollback.

1. Confirm `STAGING_INSTANCE_ID` points to the intended isolated staging host and `STAGING_DEPLOY_ENABLED=true`. Keep other releases out of the drill window.
2. In GitHub Actions, select **Backend CI → Run workflow**, choose **main**, check the **rollback_drill** boolean and run. An unchecked input, another branch or disabled staging skips the drill.
3. After tests, CI builds the normal backend locally, then derives a separate image whose default command exits with code `73`. CI verifies that exit code and publishes only `rollback-drill-<run_id>-<run_attempt>`. The drill never publishes a commit SHA tag. The verified ECR digest follows the usual main HEAD check and SSM path.
4. Confirm the candidate failed during API startup. Compose overrides the command for migrations, while the API uses the intentionally failing default. The saved image must pass the read-only schema check and full staging verification.
5. Look for SSM response code `42` and the CI error **Staging deployment failed. Rollback to the last verified image succeeded.** Confirm the saved digest is unchanged and both API and worker run that release. A stale-commit skip, a generic failure or an unexpected successful candidate does not demonstrate rollback.

If recovery is unverified, inspect SSM and the staging services before proceeding. Retain the known-good image and apply the repository's retention policy to drill tags. Restore the deployment enablement setting if it was changed for the exercise.

## Build and configure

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

## Migrate and start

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

## HTTPS and shutdown

Publish only through a host reverse proxy terminating HTTPS with a trusted, automatically renewed certificate. Forward to `127.0.0.1:8000`, restrict public routes to required intake paths, keep administration private, enforce request limits and redact headers and bodies. Keep traffic disabled until checks pass.

Drain the proxy, then stop intake and processing in order. Keep the release settings available for Compose interpolation.

```powershell
docker compose @compose stop api
docker compose @compose stop worker
docker compose @compose logs --tail 20 worker
```

The API has 30 seconds for graceful shutdown within a 45-second stop window. SIGTERM wakes an idle worker or lets its current attempt finish. Check for `worker_stopped`. After five minutes Docker can force termination. Investigate expired leases and uncertain deliveries before restarting.

## Rollback

Keep traffic drained and both services stopped. Confirm the previous release supports the current schema and persisted data. If compatible, restore its settings and image reference and repeat the migration and startup checks. There is no automatic downgrade. If incompatible, prefer a forward fix or [restore separately](recovery.md), reconcile writes and external deliveries since backup, and point the compatible release at the verified replacement. Preserve the original database.
