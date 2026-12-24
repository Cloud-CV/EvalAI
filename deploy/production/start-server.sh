#!/bin/bash
# Start the website on a new production server. The launch template's user data
# starts the container runtime, copies this folder out of the backend image and
# runs this script as root.
#
# Nothing here repairs a server. If a step fails, the health check never passes
# and Auto Scaling replaces the server, or rolls the release back.
set -euo pipefail
umask 077

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
secrets=/run/evalai
stage=SETTINGS

# shellcheck disable=SC2317  # finish runs from the trap below
report() { echo "EVALAI_SERVER_$1" | tee /dev/console; }
# shellcheck disable=SC2317
finish() {
    local result=$?
    [[ $result == 0 ]] || report "FAILED_$stage"
    # The registry password lasts 12 hours and is not needed again.
    evalai-ctl logout "${REGISTRY:-}" >/dev/null 2>&1 || true
}
trap finish EXIT

set -a
# shellcheck source=/dev/null
source /etc/evalai/release.env
set +a
for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE" "$CACHE_IMAGE"; do
    [[ $image == "$REGISTRY"/evalai-production-*@sha256:* ]]
done
[[ -s /etc/evalai/rds-ca.pem ]]
# A public certificate, which the containers' user must be able to read.
chmod 0644 /etc/evalai/rds-ca.pem

stage=SECRETS
secret() {
    aws secretsmanager get-secret-value --secret-id "$SECRET_PREFIX/$1" \
        --query SecretString --output text
}
# These files are in memory. containerd also records each container's settings,
# secrets included, on the disk, which is encrypted and deleted with the server.
[[ $(stat -c '%U %a' "$secrets") == 'evalai-run 700' ]]
{
    secret db-web
    printf '\0'
    secret django-signing
    printf '\0'
    secret app
} | python3 -I "$here/runtime_env.py" "$secrets"
chown -R evalai-run: "$secrets"

stage=IMAGES
for image in "$FRONTEND_IMAGE" "$CACHE_IMAGE"; do
    evalai-ctl pull --quiet "$image"
done

compose() {
    evalai-ctl compose --env-file /etc/evalai/release.env \
        -f "$here/compose.yml" "$@"
}

# The health check only shows that Django runs. Also refuse to serve when the
# database cannot be reached or lacks a migration that this release needs.
# Nothing reaches Django until nginx starts, after this check.
stage=DATABASE
compose up -d memcached django
plan="$(compose exec -T django python manage.py migrate --plan)"
grep -q "No planned migration operations" <<<"$plan"

stage=START
compose up -d

stage=HEALTH
for _ in {1..60}; do
    if curl --silent --fail --max-time 4 --output /dev/null \
        http://127.0.0.1:8080/api/health/; then
        report READY
        exit 0
    fi
    sleep 5
done
exit 1
