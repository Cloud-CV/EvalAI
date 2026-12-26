#!/bin/bash
# Start the website on a new server, for staging or production. The launch
# template's user data starts the container runtime, copies this folder out of
# the backend image and runs this script as root.
#
# Nothing here repairs a server. If a step fails, the health check never passes
# and Auto Scaling replaces the server, or rolls the release back.
set -euo pipefail
umask 077

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
secrets=/run/evalai
stage=SETTINGS

# shellcheck disable=SC2317  # finish runs from the trap below
report() {
    echo "EVALAI_SERVER_$1" | tee /dev/console
    logger --tag evalai-website-server "EVALAI_SERVER_$1 ${BACKEND_IMAGE-}" || true
}
# shellcheck disable=SC2317
finish() {
    local result=$?
    if [[ $result != 0 ]]; then
        report "FAILED_$stage"
        # Leave visitors and background tasks to the release that still runs.
        evalai-ctl stop evalai-website-{nodejs,celery}-1 >/dev/null 2>&1 || true
    fi
    # The registry password lasts 12 hours and is not needed again.
    evalai-ctl logout "${REGISTRY:-}" >/dev/null 2>&1 || true
}
trap finish EXIT

set -a
# shellcheck source=/dev/null
source /etc/evalai/release.env
set +a
for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE" "$CACHE_IMAGE"; do
    [[ $image == "$REGISTRY/evalai-$ENVIRONMENT"-*@sha256:* ]]
done
[[ -s /etc/evalai/rds-ca.pem ]]
# A public certificate, which the containers' user must be able to read.
chmod 0644 /etc/evalai/rds-ca.pem

# Send what the containers print to CloudWatch, from before the first one starts.
# The website works without it, so nothing here stops the server. It runs as a
# user of its own that can read the journal and little else. The AWS command needs
# a home folder, which that user does not have.
id="$(cat /var/lib/cloud/data/instance-id || hostname)"
systemd-run --quiet --unit=evalai-send-logs \
    --property=DynamicUser=yes --property=SupplementaryGroups=systemd-journal \
    --property=StateDirectory=evalai-send-logs --property=MemoryMax=300M \
    --property=Restart=always --property=RestartSec=60 \
    --property=After=network-online.target \
    --property=StandardOutput=journal+console --property=StandardError=inherit \
    --setenv=PATH="$PATH" --setenv=HOME=/var/lib/evalai-send-logs \
    --setenv=AWS_DEFAULT_REGION="$AWS_DEFAULT_REGION" \
    /usr/bin/python3 -I "$here/send_logs.py" "/evalai/$ENVIRONMENT/website" "$id" ||
    report LOGS_NOT_SENT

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

stage=ISOLATION
bash "$here/limit-containers.sh"
systemd-run --quiet --unit=evalai-limit-containers --on-active=60 --on-unit-active=60 \
    --timer-property=AccuracySec=5 --setenv=REGISTRY="$REGISTRY" \
    --setenv=AWS_DEFAULT_REGION="$AWS_DEFAULT_REGION" \
    /bin/bash "$here/limit-containers.sh"

stage=IMAGES
for image in "$FRONTEND_IMAGE" "$CACHE_IMAGE"; do
    evalai-ctl pull --quiet "$image"
done

compose() {
    evalai-ctl compose --env-file /etc/evalai/release.env \
        -f "$here/compose.yml" "$@"
}
# Everything printed here goes to the EC2 console output, which must hold no
# settings. So show only the problems that nerdctl reports, not what it runs.
start() {
    compose up -d "$@" 2>&1 | { grep -E '^[^"]*"[^"]*" level=(warning|error|fatal) ' || true; }
}

# The load balancer's check only shows that Django runs. Also refuse to serve
# when the database cannot be reached or lacks a migration that this release
# needs. Nothing reaches Django until nginx starts, after these checks.
stage=DATABASE
start memcached django
plan="$(compose exec -T django python manage.py migrate --plan)"
grep -q "No planned migration operations" <<<"$plan"

stage=DJANGO
check='import os, urllib.request as r
site = os.environ["EVALAI_API_SERVER"].split("//")[1]
headers = {"Host": site, "X-Forwarded-Proto": "https"}
url = "http://127.0.0.1:8000/api/health/"
r.urlopen(r.Request(url, headers=headers), timeout=4)'
tries=0
until compose exec -T django python -c "$check" 2>/dev/null; do
    [[ $((++tries)) -lt 60 ]]
    sleep 2
done

# One good answer from Django is enough for the load balancer to send visitors.
# Keep the port closed to everyone else until the website's own pages work too.
stage=START
closed=(INPUT -p tcp --dport 8080 ! -i lo -j REJECT)
iptables -w 5 -C "${closed[@]}" 2>/dev/null || iptables -w 5 -I "${closed[@]}"
start nodejs

stage=WEBSITE
website() {
    [[ $(curl --silent --max-time 4 --output /dev/null --write-out '%{http_code}' \
        --header "Host: $SITE_HOST" "http://127.0.0.1:8080$1") == 200 ]]
}
tries=0
until website /index.html && website /api/health/; do
    [[ $((++tries)) -lt 30 ]]
    sleep 1
done

# Only a server that works may take background tasks from the shared queue.
stage=CELERY
if [[ $BACKGROUND_TASKS == enabled ]]; then
    start celery
fi
iptables -w 5 -D "${closed[@]}"
report READY
