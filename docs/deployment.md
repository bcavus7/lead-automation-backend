# Manual container deployment

Use a Linux Docker engine with current Compose v2 or later. The [production example](../compose.production.yml) runs a single API and worker with an external PostgreSQL database. CI runs tests only. Plan a maintenance window for upgrades.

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
