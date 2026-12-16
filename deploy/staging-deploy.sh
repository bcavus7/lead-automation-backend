#!/usr/bin/env bash
# Installed with compose.staging.yml under /opt/lead-automation, writable only by root.
set -euo pipefail
umask 077
export PATH="$PATH:/snap/bin"
export LC_ALL=C COMPOSE_DISABLE_ENV_FILE=1

if [[ $# != 1 || ! $1 =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo 'Expected one SHA-256 image digest.' >&2
  exit 2
fi
digest=$1
cd /opt/lead-automation
state=/var/lib/lead-automation-staging
install -d -m 700 "$state"
exec 9>"$state/deploy.lock"
flock -w 60 9 || { echo 'Staging deployment lock unavailable.' >&2; exit 1; }

work=$(mktemp -d "$state/run.XXXXXXXX")
export DOCKER_CONFIG="$work"
phase=initialization
cleanup() {
  local result=$?
  if [[ -n ${registry:-} ]]; then
    docker logout "$registry" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work"
  if (( result != 0 )) && [[ -n $phase ]]; then
    echo "Staging deployment failed during $phase." >&2
    exit 1
  fi
}
trap cleanup EXIT

phase='reading last verified digest'
known_good="$state/last-known-good.digest"
previous=
if [[ -e $known_good ]]; then
  mapfile -t saved < "$known_good"
  [[ ${#saved[@]} == 1 && ${saved[0]} =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1
  previous=${saved[0]}
fi

# Use a clean AWS credential chain so only the instance profile is available.
instance_aws() {
  env -i PATH="$PATH" AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    AWS_EC2_METADATA_V1_DISABLED=true AWS_PAGER="" aws --region us-east-2 "$@" 2>/dev/null
}

phase='ECR pull'
account=$(instance_aws sts get-caller-identity --query Account --output text)
[[ $account =~ ^[0-9]{12}$ ]] || exit 1
registry="$account.dkr.ecr.us-east-2.amazonaws.com"
export STAGING_IMAGE="$registry/lead-automation@$digest"
instance_aws ecr get-login-password | docker login --username AWS --password-stdin "$registry" >/dev/null 2>&1
docker pull "$STAGING_IMAGE" >/dev/null 2>&1
# Resolve the digest reference locally. The image ID can differ from the ECR manifest digest.
image_id=$(docker image inspect --format '{{.Id}}' "$STAGING_IMAGE")
[[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1

phase='credential preparation'
credentials="$state/credentials.env"
unset STAGING_DB_PASSWORD STAGING_WEBHOOK_API_KEY STAGING_ADMIN_API_KEY
if [[ ! -e $credentials ]]; then
  # Never silently replace lost credentials for an initialized database.
  volumes=$(docker volume ls -q --filter name=^lead-automation-staging_staging_postgres_data$)
  [[ -z $volumes ]] || { echo 'Restore the existing staging credentials.' >&2; exit 1; }
  for key in STAGING_DB_PASSWORD STAGING_WEBHOOK_API_KEY STAGING_ADMIN_API_KEY; do
    secret=$(openssl rand -hex 32)
    [[ $secret =~ ^[0-9a-f]{64}$ ]] || exit 1
    printf '%s=%s\n' "$key" "$secret" >> "$work/credentials.env"
  done
  unset secret
  mv "$work/credentials.env" "$credentials"
fi
chmod 600 "$credentials"

compose() {
  docker compose --env-file "$credentials" -p lead-automation-staging -f compose.staging.yml "$@" 2>/dev/null
}

verify_container() {
  local id actual
  id=$(compose ps -q "$1")
  [[ -n $id ]] || exit 1
  actual=$(docker inspect --format '{{.State.Status}} {{.Config.Image}} {{.Image}}' "$id")
  [[ $actual == "running $STAGING_IMAGE $image_id" ]] || exit 1
}

verify_intake() {
# Run inside the isolated API container. Keep keys out of arguments and SSM output.
compose exec -T api python - "$probe_id" <<'PY'
import os
import sys
from uuid import uuid4

import httpx
from sqlalchemy import delete, select, text

from app.database import engine
from app.models import Inquiry


def require(condition):
    if not condition:
        raise RuntimeError("Staging verification failed")


with httpx.Client(base_url="http://127.0.0.1:8000", timeout=5, trust_env=False) as client:
    for path in ("/health", "/health/db"):
        response = client.get(path)
        require(response.status_code == 200 and response.json() == {"status": "ok"})
    response = client.get("/admin/monitoring", headers={"X-Admin-API-Key": os.environ["ADMIN_API_KEY"]})
    require(response.status_code == 200 and response.json()["schema_compatible"] is True)
    print("API, database and schema checks passed.", flush=True)

    source = "staging-verification"
    external_id = sys.argv[1]
    payload = {"message": "Synthetic staging check", "probe": uuid4().hex}
    body = {"source": source, "external_id": external_id, "raw_payload": payload}
    identity = (Inquiry.source == source, Inquiry.external_id == external_id)
    lookup = select(Inquiry.id, Inquiry.status, Inquiry.raw_payload).where(*identity)
    with engine.connect() as db:
        require(engine.url.host == "db" and db.scalar(text("SELECT current_database()")) == "lead_automation_staging")
        require(db.execute(lookup).first() is None)

    path = "/webhooks/inquiries"
    headers = {"X-API-Key": os.environ["WEBHOOK_API_KEY"]}
    try:
        for unauthorized in ({}, {"X-API-Key": "invalid"}):
            require(client.post(path, json=body, headers=unauthorized).status_code == 401)
        with engine.connect() as db:
            require(db.execute(lookup).first() is None)
        print("Unauthorized intake rejected.", flush=True)

        response = client.post(path, json=body, headers=headers)
        require(response.status_code == 201)
        created = response.json()
        require(type(created["id"]) is int and created["status"] == "pending")
        require(all(created[key] == value for key, value in body.items()))
        duplicate = client.post(path, json=body, headers=headers)
        require(duplicate.status_code == 200 and duplicate.json() == created)
        with engine.connect() as db:
            require(db.execute(lookup).one() == (created["id"], "pending", payload))
        print("Intake and duplicate checks passed.", flush=True)
    finally:
        # Also handle a committed insert whose HTTP response was lost.
        with engine.begin() as db:
            db.execute(delete(Inquiry).where(*identity, Inquiry.raw_payload == payload,
                                            Inquiry.status == "pending", Inquiry.processing_token.is_(None)))
        with engine.connect() as db:
            require(db.execute(lookup).first() is None)
        print("Synthetic record cleanup verified.", flush=True)
PY
}

check_rollback_schema() {
  # Override the migration service command. Only the previous image can judge
  # whether it understands the database left by the candidate.
  compose run --rm --no-deps -T --pull never migrate python - <<'PY'
from sqlalchemy import text
from app.database import engine
from app.init_db import check_current_schema

with engine.begin() as db:
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    if engine.url.host != "db" or db.scalar(text("SELECT current_database()")) != "lead_automation_staging":
        raise RuntimeError("Unexpected staging database")
    check_current_schema(db)
PY
}

start_and_verify() {
  local worker_id attempt
  phase='API startup and digest verification'
  compose up -d --no-deps --pull never --wait --wait-timeout 120 api
  verify_container api
  worker_id=$(compose ps -q --status running worker)
  [[ -z $worker_id ]] || exit 1

  phase='API verification and synthetic cleanup'
  verify_intake

  phase='worker startup and digest verification'
  # A fresh container keeps previous startup events out of this check.
  compose up -d --no-deps --force-recreate --pull never --wait --wait-timeout 120 worker
  worker_id=$(compose ps -q worker)
  [[ -n $worker_id ]] || exit 1
  for attempt in {1..30}; do
    if docker logs "$worker_id" 2>&1 | grep -F '"event":"worker_started"' >/dev/null; then
      break
    fi
    (( attempt < 30 )) || exit 1
    sleep 1
  done
  verify_container worker
  verify_container api
}

# Run each attempt with errexit in its own shell. An if/|| around the function
# would disable errexit inside the verification steps.
attempt_release() (
  set -e
  release=$1
  trap 'if (( $? != 0 )); then echo "$release failed during $phase." >&2; fi' EXIT
  phase='database readiness'
  compose up -d --wait --wait-timeout 120 db
  if [[ $release == Candidate ]]; then
    phase='migration'
    compose run --rm --no-deps -T --pull never migrate >/dev/null
  else
    phase='loading last verified image'
    export STAGING_IMAGE="$registry/lead-automation@$previous"
    if ! docker image inspect "$STAGING_IMAGE" >/dev/null 2>&1; then
      docker pull "$STAGING_IMAGE" >/dev/null 2>&1
    fi
    image_id=$(docker image inspect --format '{{.Id}}' "$STAGING_IMAGE")
    [[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1
    phase='read-only schema compatibility check'
    check_rollback_schema
  fi
  start_and_verify
  if [[ $release == Candidate ]]; then
    phase='saving verified digest'
    printf '%s\n' "$digest" > "$work/verified"
    mv -T "$work/verified" "$known_good"
  fi
)

phase='configuration'
compose config --quiet
# Reuse the identity so a leftover candidate probe blocks worker startup on rollback.
probe_id=$(openssl rand -hex 16)
[[ $probe_id =~ ^[0-9a-f]{32}$ ]] || exit 1
phase='service shutdown'
compose stop api worker
phase=
set +e
attempt_release Candidate
candidate_status=$?
set -e
if (( candidate_status == 0 )); then
  echo "Staging verified at $digest."
  exit 0
fi

phase='stopping failed candidate'
compose stop api worker
phase=
if [[ -z $previous ]]; then
  echo 'No verified staging digest available. Services remain stopped.' >&2
  exit 1
fi

echo "Attempting staging rollback to $previous."
set +e
attempt_release Rollback
rollback_status=$?
set -e
if (( rollback_status == 0 )); then
  echo "Rollback succeeded and verified at $previous. Candidate deployment failed." >&2
  exit 42
fi
phase='stopping unverified rollback'
compose stop api worker
echo 'Rollback failed. Services stopped. Manual intervention required.' >&2
exit 1
