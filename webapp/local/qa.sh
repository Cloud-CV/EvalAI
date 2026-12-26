#!/bin/sh
# Never point a write-capable test at the interactive site or the checkout stack.
set -eu
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME=evalai-next-qa
export COMPOSE_FILE=local/compose.yaml:local/site.yaml
export NEXTWEB_PORT=8012 NEXTWEB_SITE_PORT=5182
export PLAYWRIGHT_BASE_URL=http://127.0.0.1:5182

build_and_start() {
    docker compose build django web
    COMPOSE_FILE=local/compose.yaml:local/cli.yaml docker compose build cli
    if ! docker compose up --detach --no-build --wait; then
        docker compose logs --no-color --tail 40 django web
        return 1
    fi
}

run_backend() {
    docker compose exec -T django sh -ec '
        export SECRET_KEY="$(cat /var/lib/nextweb/key)"
        python manage.py check
        python manage.py makemigrations --check --dry-run
        python manage.py test nextweb.tests --keepdb --noinput
    '
}

run_contracts() (
    export COMPOSE_FILE=local/compose.yaml:local/contracts.yaml
    export COMPOSE_PROJECT_NAME=evalai-next-contracts
    docker compose build contracts
    # Five parts at once. Each has its own database and queue service, so that
    # one part cannot empty a queue that another is using.
    docker compose up --detach --no-build --wait --scale queue=4 db sqs queue
    logs=$(mktemp -d)
    part() {
        name=$1
        queue=$2
        shift 2
        docker compose run --rm --no-deps -T \
            -e CONTRACTS_DATABASE="test_original_contracts_$name" \
            -e AWS_SQS_ENDPOINT="http://$queue:9324" \
            contracts "$@" >"$logs/$name" 2>&1 || touch "$logs/failed"
    }
    part 1 "$COMPOSE_PROJECT_NAME-queue-1" tests/unit/challenges/test_views.py &
    part 2 "$COMPOSE_PROJECT_NAME-queue-2" tests/unit/challenges \
        --ignore=tests/unit/challenges/test_views.py &
    part 3 "$COMPOSE_PROJECT_NAME-queue-3" tests/unit/jobs &
    part 4 "$COMPOSE_PROJECT_NAME-queue-4" tests/unit/worker &
    part 5 sqs tests --ignore=tests/unit/challenges --ignore=tests/unit/jobs \
        --ignore=tests/unit/worker &
    wait
    if [ -e "$logs/failed" ]; then
        cat "$logs"/[1-5]
        exit 1
    fi
    tail -n 1 "$logs"/[1-5]
)

stop_tests() {
    docker compose stop
    COMPOSE_PROJECT_NAME=evalai-next-contracts COMPOSE_FILE=local/compose.yaml:local/contracts.yaml docker compose stop db sqs queue
}

full_suite() {
    node local/snapshot.mjs start
    npm run verify
    build_and_start
    run_backend
    run_contracts
    npm run test:e2e
    npm run test:screens
    sh local/check-https.sh
    node local/snapshot.mjs finish
}

# A new random Compose project is the only place where the browser tests
# discard their own temporary volumes. A stopped interactive site is never used.
fresh_install() (
    suffix=$(openssl rand -hex 8)
    [ "${#suffix}" -eq 16 ] || exit 1
    ephemeral="evalai-next-qa-$suffix"
    export COMPOSE_PROJECT_NAME="$ephemeral"
    [ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$ephemeral")" ] || exit 1
    dispose() {
        docker compose --project-name "$ephemeral" down --volumes
    }
    trap dispose EXIT
    trap 'exit 1' HUP INT TERM
    full_suite
)

case "${1:-test}" in
    up) build_and_start ;;
    backend) run_backend ;;
    contracts) run_contracts ;;
    test) full_suite ;;
    fresh) fresh_install ;;
    stop) stop_tests ;;
    *) echo "Use local/qa.sh up, backend, contracts, test, fresh or stop" >&2; exit 2 ;;
esac
