#!/bin/sh
# Start an isolated build from the parent EvalAI checkout. Never drop a volume.
set -eu
cd "$(dirname "$0")/.."

export COMPOSE_PROJECT_NAME=evalai-next
export COMPOSE_FILE=local/compose.yaml:local/site.yaml
export NEXTWEB_PORT=8011 NEXTWEB_SITE_PORT=5173
case "${1:-up}" in
    up)
        docker compose build django web
        COMPOSE_FILE=local/compose.yaml:local/cli.yaml docker compose build cli
        docker compose up --no-build --detach --wait
        curl -fsS --max-time 10 http://127.0.0.1:5173/ >/dev/null
        printf '\nEvalAI is ready at http://127.0.0.1:5173/\n'
        printf 'Review features at http://127.0.0.1:5173/migration\n'
        ;;
    stop) docker compose stop ;;
    status) docker compose ps ;;
    *) echo "Use local/site.sh up, stop or status" >&2; exit 2 ;;
esac
