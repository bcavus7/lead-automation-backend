#!/usr/bin/env bash
# Offline Linux regression tests. Use a private state directory and fake CLIs.
set -euo pipefail
source_script="$(dirname "$0")/staging-deploy.sh"
bash -n "$source_script"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
sed -e 's|^cd /opt/lead-automation$|cd "$TEST_ROOT"|' \
    -e 's|^state=/var/lib/lead-automation-staging$|state="$TEST_ROOT/state"|' \
    "$source_script" > "$tmp/deploy.sh"
cd "$tmp"
grep -Fxq 'state="$TEST_ROOT/state"' deploy.sh
export TEST_ROOT="$PWD" PATH="$PWD/bin:$PATH"
mkdir bin
cat > bin/aws <<'AWS'
#!/bin/bash
case "$*" in
  '--region us-east-2 sts get-caller-identity --query Account --output text') echo 123456789012 ;;
  '--region us-east-2 ecr get-login-password') echo fake-password ;;
  *) exit 1 ;;
esac
AWS
cat > bin/docker <<'DOCKER'
#!/bin/bash
set -eu
digest=${STAGING_IMAGE##*@}
[[ "$STAGING_IMAGE" == "123456789012.dkr.ecr.us-east-2.amazonaws.com/lead-automation@$digest" ]]
if [[ $1 == compose ]]; then
  shift 7
  case "$1" in
    config) exit 0 ;;
    stop) echo stop >> trace ;;
    up) echo "start ${!#} $digest" >> trace ;;
    ps) if [[ $3 != --status ]]; then echo "$3"; fi ;;
    run)
      if [[ ${!#} == migrate ]]; then
        echo "migrate $digest" >> trace
      else
        code=$(cat)
        [[ "$*" == *"migrate python -" && $code == *'READ ONLY'* && $code == *'check_current_schema(db)'* ]]
        echo "schema $digest" >> trace
        [[ $scenario != incompatible ]]
      fi ;;
    exec)
      cat >/dev/null
      echo "verify $digest" >> trace
      [[ $digest != "$bad" && $scenario != rollback_failure ]] ;;
    *) exit 1 ;;
  esac
else
  case "$1" in
    login) cat >/dev/null ;;
    logout|pull|volume) exit 0 ;;
    image) echo "$digest" ;;
    logs) echo '{"event":"worker_started"}' ;;
    inspect) echo "running $STAGING_IMAGE $digest" ;;
    *) exit 1 ;;
  esac
fi
DOCKER
chmod 700 bin/aws bin/docker
good=sha256:$(printf 'a%.0s' {1..64})
export bad=sha256:$(printf 'b%.0s' {1..64})
record=state/last-known-good.digest
run_case() {
  export scenario=$1
  : > trace
  local status=0
  bash deploy.sh "$2" >log 2>&1 || status=$?
  if [[ $status != "$3" ]]; then
    echo "$scenario returned $status, expected $3" >&2
    cat trace >&2
    exit 1
  fi
  if [[ -e saved ]]; then
    cmp saved state/credentials.env
    [[ $(cat "$record") == "$good" ]]
  fi
  echo "$scenario returned $status"
}

run_case no_baseline "$bad" 1
[[ ! -e $record && $(tail -1 trace) == stop ]]
cp state/credentials.env saved
run_case successful_deployment "$good" 0
grep -Fxq "start worker $good" trace

run_case verified_rollback "$bad" 42
grep -q 'Candidate failed during API verification' log
grep -q 'Rollback succeeded' log
diff -u - trace <<EXPECTED
stop
start db $bad
migrate $bad
start api $bad
verify $bad
stop
start db $bad
schema $good
start api $good
verify $good
start worker $good
EXPECTED

run_case incompatible "$bad" 1
grep -q 'Rollback failed during read-only schema compatibility check' log
[[ $(tail -2 trace) == "schema $good"$'\n'stop ]]
[[ $(grep -c '^migrate ' trace) == 1 && $(grep -c '^start api ' trace) == 1 ]]
run_case rollback_failure "$bad" 1
[[ $(tail -2 trace) == "verify $good"$'\n'stop ]]
[[ $(grep -c '^start worker ' trace) == 0 ]]
printf 'invalid\n' > "$record"
rm saved
run_case invalid_baseline "$good" 1
[[ ! -s trace ]]
echo 'Staging rollback tests passed.'
