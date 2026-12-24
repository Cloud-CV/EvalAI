#!/usr/bin/env bash
# The host reader prepares the runtime mount before this rootless process starts.
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
[[ $# == 1 && ( $1 == web || $1 == plan ) ]] || fail 'Usage: deploy.sh web|plan'
(( EUID != 0 )) || fail 'Run as the rootless service account.'
[[ ${AWS_ACCOUNT_ID:-} =~ ^[0-9]{12}$ ]] || fail 'Invalid registry account.'
[[ ${STAGING_DB_HOST:-} =~ ^[a-z][a-z0-9-]*\.[a-z0-9]+\.us-east-1\.rds\.amazonaws\.com$ ]] || fail 'Invalid staging database host.'
for digest in "${STAGING_BACKEND_DIGEST:-}" "${STAGING_FRONTEND_DIGEST:-}" "${STAGING_CACHE_DIGEST:-}"; do
    [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Missing or invalid image digest.'
done

# Drop inherited AWS credentials, proxy overrides and Compose selectors.
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
client() {
    env -i PATH="$PATH" HOME="$HOME" XDG_RUNTIME_DIR="/run/user/$EUID" \
        AWS_EC2_METADATA_DISABLED=true AWS_ACCOUNT_ID="$AWS_ACCOUNT_ID" \
        STAGING_DB_HOST="$STAGING_DB_HOST" STAGING_BACKEND_DIGEST="$STAGING_BACKEND_DIGEST" \
        STAGING_FRONTEND_DIGEST="$STAGING_FRONTEND_DIGEST" STAGING_CACHE_DIGEST="$STAGING_CACHE_DIGEST" \
        nerdctl --cni-path /usr/local/libexec/cni "$@"
}

# Always check the local content store, even on clients with partial support
# for pull_policy. Never authenticate to a registry as part of service startup.
registry="$AWS_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com/evalai-staging"
client image inspect "$registry-backend@$STAGING_BACKEND_DIGEST" >/dev/null
compose=(compose --env-file /dev/null -f compose.yml)
if [[ $1 == plan ]]; then
    client "${compose[@]}" --profile migration run --rm --no-deps migrate
else
    client network inspect --mode=native evalai-staging_backend | \
        python3 -I -B check_network.py || fail 'Missing or non-internal staging backend network.'
    client image inspect "$registry-frontend@$STAGING_FRONTEND_DIGEST" >/dev/null
    client image inspect "$registry-cache@$STAGING_CACHE_DIGEST" >/dev/null
    client "${compose[@]}" --profile web up -d memcached django nodejs
fi
