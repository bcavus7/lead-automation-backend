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
  if (( result != 0 )); then
    echo "Staging deployment failed during $phase." >&2
  fi
}
trap cleanup EXIT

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

phase='configuration'
compose config --quiet
phase='service shutdown'
compose stop api worker
phase='database readiness'
compose up -d --wait --wait-timeout 120 db
phase='migration'
compose run --rm --no-deps -T --pull never migrate >/dev/null
phase='service startup'
# Migration already succeeded. Avoid rerunning it through depends_on.
compose up -d --no-deps --pull never --wait --wait-timeout 120 api worker
for service in api worker; do
  id=$(compose ps -q "$service")
  [[ -n $id ]] || exit 1
  actual=$(docker inspect --format '{{.State.Status}} {{.Config.Image}}' "$id")
  [[ $actual == "running $STAGING_IMAGE" ]] || exit 1
done
echo "Staging started at $digest."
