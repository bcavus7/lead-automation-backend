# PostgreSQL backup and recovery

Run these Windows PowerShell blocks from the repository root with the Compose `db` service running. They use the PostgreSQL 18 utilities inside that container. Confirm the project, server and database before proceeding. The examples assume the local role and database from [Compose](../docker-compose.yml). The commands use local socket authentication and disable password prompts. If authentication fails, configure a restricted PostgreSQL password file inside the container. Never pass a password or database URL on the command line.

For a migration or recovery rehearsal, stop every API and worker and pause other writers first. A dump captures a consistent database snapshot, but cannot capture later commits or external provider state. Check free space in the container, on the host and on the restore server.

## Prepare PowerShell

Use one session. This helper stops on native command errors, including a failed database creation. Run the complete blocks so a failure cannot fall through to a restore.

```powershell
$ErrorActionPreference = 'Stop'
function Invoke-LeadCompose {
    docker compose @args
    if ($LASTEXITCODE -ne 0) { throw "Compose command failed ($LASTEXITCODE)" }
}
$role = 'lead_automation'
$sourceDb = 'lead_automation'
$backupDir = Join-Path $env:LOCALAPPDATA 'LeadAutomation\Backups'
$repo = (Get-Location).Path + '\'
if ([IO.Path]::GetFullPath($backupDir).StartsWith($repo, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Select storage outside the repository.'
}
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
Invoke-LeadCompose exec -T db psql -X -w -U $role -d $sourceDb -c 'SELECT current_database(), current_user, current_schema();'
```

Use a private, encrypted directory outside every checkout. Avoid junctions to the repository and shared or automatically synced folders. Protect backup files as carefully as the live database.

## Create a backup

`pg_dump` writes a custom-format archive inside a private staging directory. `docker compose cp` transfers the binary file intact. Windows PowerShell text redirection and pipelines can corrupt binary output. Only the checksum uses text output.

```powershell
$tag = [guid]::NewGuid().ToString('N')
$archive = Join-Path $backupDir "lead-$(Get-Date -Format yyyyMMdd-HHmmss)-$tag.dump"
$stage = Invoke-LeadCompose exec -T db mktemp -d /tmp/lead-backup.XXXXXXXXXX
if ($stage -notmatch '^/tmp/lead-backup\.[a-zA-Z0-9]{10}$') { throw 'Invalid staging path.' }
try {
    Invoke-LeadCompose exec -T db pg_dump -w -U $role -d $sourceDb -Fc -f "$stage/data.dump"
    Invoke-LeadCompose cp "db:$stage/data.dump" $archive
    $hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
    Set-Content -LiteralPath "$archive.sha256" -Value $hash -Encoding ASCII
    Write-Output $archive
} finally {
    Invoke-LeadCompose exec -T db rm -f "$stage/data.dump"
    Invoke-LeadCompose exec -T db rmdir $stage
}
```

Retain the archive and checksum together. Treat a partial transfer or missing checksum as a failed backup. Record the application commit, PostgreSQL version, time, source and recovery owner. A checksum detects accidental changes. Authenticate the archive separately before trusting it.

## Restore to a new database

Use only trusted archives. A restore can execute SQL from the archive. For a later session, repeat the preparation block and set `$archive` to the absolute path of a verified dump. This rehearsal uses a separate database on the same local server. Use an isolated recovery server for sensitive or production data.

```powershell
$expected = (Get-Content -LiteralPath "$archive.sha256" -Raw).Trim()
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
    throw 'Backup checksum mismatch.'
}
$restoreDb = 'lead_restore_' + [guid]::NewGuid().ToString('N')
$stage = Invoke-LeadCompose exec -T db mktemp -d /tmp/lead-restore.XXXXXXXXXX
if ($stage -notmatch '^/tmp/lead-restore\.[a-zA-Z0-9]{10}$') { throw 'Invalid staging path.' }
try {
    Invoke-LeadCompose cp $archive "db:$stage/data.dump"
    Invoke-LeadCompose exec -T db pg_restore --list "$stage/data.dump" | Out-Null
    Invoke-LeadCompose exec -T db createdb -w -U $role -T template0 $restoreDb
    Write-Output "Created disposable database $restoreDb"
    Invoke-LeadCompose exec -T db pg_restore -w -U $role -d $restoreDb --single-transaction --exit-on-error --no-owner --no-privileges "$stage/data.dump"
} finally {
    Invoke-LeadCompose exec -T db rm -f "$stage/data.dump"
    Invoke-LeadCompose exec -T db rmdir $stage
}
```

The generated name and mandatory `createdb` success protect existing databases. Never substitute the source name, add `--clean` or use `pg_restore --create`. If restoration fails, the new empty database may remain. Investigate privately, then repeat with a fresh generated name.

## Verify and recover

Keep the worker disconnected. Compare each result with the paused source or with trusted counts from backup time. These checks use only metadata and aggregates. Older releases lack some tables, so run the matching checks for the backup's version.

```powershell
foreach ($name in @($sourceDb, $restoreDb)) {
    Write-Output $name
    Invoke-LeadCompose exec -T db psql -X -w -U $role -d $name -v ON_ERROR_STOP=1 -c 'SELECT status, count(*), count(crm_id), count(slack_notified_at) FROM inquiries GROUP BY status ORDER BY status;'
    # P5 and later
    Invoke-LeadCompose exec -T db psql -X -w -U $role -d $name -v ON_ERROR_STOP=1 -c 'SELECT action, previous_status, new_status, count(*) FROM inquiry_actions GROUP BY 1,2,3 ORDER BY 1,2,3;'
    # P6 and later
    Invoke-LeadCompose exec -T db psql -X -w -U $role -d $name -v ON_ERROR_STOP=1 -c 'SELECT urgency_delivery, review_delivery, count(*), sum(review_retry_count), count(review_next_retry_at) FROM inquiries GROUP BY 1,2 ORDER BY 1,2;'
    # P7 and later
    Invoke-LeadCompose exec -T db psql -X -w -U $role -d $name -v ON_ERROR_STOP=1 -c 'SELECT version, applied_at FROM schema_migrations ORDER BY version;'
}
```

Also check representative records privately, including inquiry IDs, action links, timestamps, constraints and sequence positions. Matching counts alone cannot establish complete recovery. [Migrate](operations.md#schema-upgrades) an older restored copy only after verifying its original state and independently confirming that the initializer targets the copy.

For actual recovery, keep the old database intact. Recreate required roles, ownership and grants separately. Reconcile pending work, expired leases, CRM IDs and Slack delivery against provider records before enabling workers. A restored snapshot can predate a successful external operation. Switch the deployment secret to the verified database, restart the matching API, check both health routes and confirm data privately before restarting workers.

For rehearsal cleanup, confirm the disposable name printed by `createdb`. Run only for a database created by this rehearsal. Keep the interactive confirmation enabled.

```powershell
if ($restoreDb -cmatch '^lead_restore_[a-f0-9]{32}$' -and $restoreDb -ne $sourceDb) {
    Invoke-LeadCompose exec db dropdb -w -U $role --interactive $restoreDb
}
```

## Retention and limits

Custom dumps are compressed and **unencrypted**. Restrict access, encrypt in transit and at rest, and keep a separate protected off-host copy. Define backup frequency from acceptable data loss and measure restore time against downtime requirements. Assign an owner to monitor failures, rehearse restores and expire copies under the applicable privacy and retention policy. Keep a verified pre-upgrade copy through the rollback window. Remove abandoned staging files and restore databases promptly.

This is a logical backup of one database. It excludes cluster roles, server configuration, external services and changes after the snapshot. It provides no continuous archiving, point-in-time recovery or automatic failover.
