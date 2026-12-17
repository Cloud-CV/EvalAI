#!/bin/bash
set -euo pipefail

operation_name="${1:-}"
target_environment="${2:-${DEPLOYMENT_BRANCH_NAME:-${GITHUB_REF_NAME:-}}}"
dry_run_deployment="${DRY_RUN_DEPLOYMENT:-false}"
aws_region="${AWS_REGION:-us-east-1}"
# The compose files pin every image to a dkr.ecr.us-east-1 host, so ECR
# authentication has to target that region even when AWS_REGION points
# elsewhere. Logging in against AWS_REGION mints a token for a different
# registry and the pull then fails to authenticate. AWS_REGION still drives
# the CLI default region for everything else (s3, ecs, ...).
ecr_registry_region="us-east-1"

if [[ -z "${COMMIT_ID:-}" ]]; then
    export COMMIT_ID="latest"
fi

require_variable() {
    local variable_name="$1"
    if [[ -z "${!variable_name:-}" ]]; then
        echo "Required environment variable '${variable_name}' is not set."
        exit 1
    fi
}

validate_target_environment() {
    if [[ -z "${target_environment}" ]]; then
        echo "Target environment is required. Provide it as the second argument or set DEPLOYMENT_BRANCH_NAME."
        exit 1
    fi

    if [[ "${target_environment}" != "staging" && "${target_environment}" != "production" ]]; then
        echo "Skipping deployment since target environment '${target_environment}' is not staging or production."
        exit 0
    fi
}

lock_deployment_checkout() {
    # Use the same directory and descriptor as the remote deployment.
    exec 9<.
    if ! flock -n 9; then
        echo "Could not acquire the deployment lock." >&2
        exit 1
    fi
}

resolve_deployment_instance_id() {
    if [[ -n "${TARGET_INSTANCE_ID:-}" ]]; then
        echo "${TARGET_INSTANCE_ID}"
        return
    fi

    case "${target_environment}" in
        production)
            require_variable PRODUCTION_INSTANCE_ID
            echo "${PRODUCTION_INSTANCE_ID}"
            ;;
        staging)
            require_variable STAGING_INSTANCE_ID
            echo "${STAGING_INSTANCE_ID}"
            ;;
        *)
            echo ""
            ;;
    esac
}

aws_login() {
    require_variable AWS_ACCOUNT_ID
    aws configure set default.region "${aws_region}"
    aws ecr get-login-password --region "${ecr_registry_region}" | \
        docker login --username AWS --password-stdin "${AWS_ACCOUNT_ID}.dkr.ecr.${ecr_registry_region}.amazonaws.com"
}

prepare_release_for_environment() {
    local environment="$1"

    # Pull before migrating. container-start.sh no longer runs these, so the
    # image resolved here is the one whose migrations get applied -- and
    # COMMIT_ID falls back to "latest", so a stale local image would otherwise
    # write a schema nobody asked for. aws_login also fails fast when
    # AWS_ACCOUNT_ID is unset.
    aws_login
    echo "Pulling django image (COMMIT_ID=${COMMIT_ID})..."
    docker compose -f "docker-compose-${environment}.yml" pull django
    docker compose -f "docker-compose-${environment}.yml" run --rm --no-deps \
        django python /code/docker/prod/django/check_worker_recovery.py </dev/null

    # Detach stdin so compose cannot swallow the caller's remaining input.
    echo "Applying database migrations..."
    docker compose -f "docker-compose-${environment}.yml" run --rm \
        django python manage.py migrate --noinput \
        </dev/null
    echo "Collecting static files..."
    docker compose -f "docker-compose-${environment}.yml" run --rm \
        django python manage.py collectstatic --noinput \
        </dev/null
}

get_evalai_api_base_url() {
    if [[ "${target_environment}" == "staging" ]]; then
        echo "https://staging.eval.ai"
    else
        echo "https://eval.ai"
    fi
}

fetch_challenge_queue_name() {
    local api_authentication_token="$1"
    local challenge_primary_key="$2"
    local evalai_api_base_url
    evalai_api_base_url="$(get_evalai_api_base_url)"

    curl --fail --silent --show-error --location \
        -H "Authorization: Token ${api_authentication_token}" \
        "${evalai_api_base_url}/api/challenges/get_broker_url/${challenge_primary_key}/"
}

fetch_all_challenge_queue_names() {
    local api_authentication_token="$1"
    local evalai_api_base_url
    evalai_api_base_url="$(get_evalai_api_base_url)"

    curl --fail --silent --show-error --location \
        -H "Authorization: Token ${api_authentication_token}" \
        "${evalai_api_base_url}/api/challenges/get_broker_urls/"
}

perform_auto_deploy() {
    # Reserve exit 75 for the explicit readiness result from the remote shell.
    trap 'exit 1' ERR
    validate_target_environment
    require_variable AWS_ACCOUNT_ID

    local deployment_instance_id
    deployment_instance_id="$(resolve_deployment_instance_id)"
    if [[ ! "${deployment_instance_id}" =~ ^i-([0-9a-f]{8}|[0-9a-f]{17})$ ]]; then
        echo "Deployment target must be an EC2 instance ID (i-...). Set TARGET_INSTANCE_ID or STAGING_INSTANCE_ID / PRODUCTION_INSTANCE_ID for '${target_environment}'."
        exit 1
    fi

    if ! command -v session-manager-plugin >/dev/null 2>&1; then
        echo "session-manager-plugin is not installed. The deploy reaches the server through AWS Systems Manager Session Manager and needs it:"
        echo "https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html"
        exit 1
    fi

    local ssh_private_key_path="${SSH_PRIVATE_KEY_PATH:-scripts/deployment/evalai.pem}"
    local deploy_ssh_known_hosts_path="${DEPLOY_SSH_KNOWN_HOSTS_PATH:-$HOME/.ssh/known_hosts}"

    if [[ ! -f "${ssh_private_key_path}" ]]; then
        echo "SSH private key file not found at '${ssh_private_key_path}'."
        exit 1
    fi

    if [[ ! -f "${deploy_ssh_known_hosts_path}" ]]; then
        echo "Known hosts file not found at '${deploy_ssh_known_hosts_path}'."
        echo "Set DEPLOY_SSH_KNOWN_HOSTS_PATH to a valid known_hosts file."
        exit 1
    fi

    chmod 600 "${ssh_private_key_path}"

    # The release job checks out and builds this exact revision. Replace the
    # legacy handler before deploying Django. The new handler reschedules
    # cleanup while the versioned API is unavailable.
    if [[ "${GITHUB_ACTIONS:-false}" == "true" ]]; then
        if [[ "${COMMIT_ID}" != "$(git rev-parse HEAD)" ]]; then
            echo "Cleanup and application revisions must match." >&2
            exit 1
        fi
        DEPLOYMENT_BRANCH_NAME="${target_environment}" DRY_RUN_DEPLOYMENT="${dry_run_deployment}" \
            python3 ./scripts/lambda/release_challenge_cleanup.py
    fi

    # The instance ID and User ubuntu live only in a short-lived chmod 600 SSH client config so
    # the ssh command line shows the Host alias evalai-deploy-target, not the instance or user.
    # HostKeyAlias keeps the known_hosts entry under that alias, so it does not depend on how
    # the server is reached.
    #
    # SSH runs inside a Session Manager session (AWS-StartSSHSession) instead of hopping
    # through a jump host: the server needs no inbound SSH rule, and access is granted by
    # the deploy role's ssm:StartSession permission. SSH still authenticates with the deploy
    # key and checks the server's host key. ServerAliveInterval keeps quiet stretches of
    # the deploy (migrations, image pulls) from reaching Session Manager's idle timeout.
    ssh_deploy_client_config="$(mktemp)"
    chmod 600 "${ssh_deploy_client_config}"
    trap 'rm -f "${ssh_deploy_client_config}"' EXIT

    ssh_proxy_via_session_manager=$(printf 'aws ssm start-session --region %q --target %%h --document-name AWS-StartSSHSession --parameters portNumber=%%p' "${aws_region}")

    {
        printf '%s\n' \
            'Host evalai-deploy-target' \
            "    HostName ${deployment_instance_id}" \
            '    HostKeyAlias evalai-deploy-target' \
            '    User ubuntu' \
            "    IdentityFile ${ssh_private_key_path}" \
            '    IdentitiesOnly yes' \
            '    StrictHostKeyChecking yes' \
            '    CheckHostIP no' \
            "    UserKnownHostsFile ${deploy_ssh_known_hosts_path}" \
            '    BatchMode yes' \
            '    LogLevel ERROR' \
            '    ServerAliveInterval 60' \
            "    ProxyCommand ${ssh_proxy_via_session_manager}"
    } >"${ssh_deploy_client_config}"

    trap - ERR
    ssh -F "${ssh_deploy_client_config}" evalai-deploy-target <<ENDSSH
set -euo pipefail
trap 'exit 1' ERR

cd ~/Projects/EvalAI
# GitHub can cancel a job while the remote Bash process is still running.
# Serialize checkout, startup and verification on this deployment host.
exec 9<.
if ! flock -n 9; then
    echo "Could not acquire the deployment lock." >&2
    exit 1
fi
export AWS_ACCOUNT_ID="${AWS_ACCOUNT_ID}"
export COMMIT_ID="${COMMIT_ID}"
export AWS_DEFAULT_REGION="${aws_region}"
export ECR_REGISTRY_REGION="${ecr_registry_region}"
export TARGET_ENVIRONMENT="${target_environment}"
export DRY_RUN_DEPLOYMENT="${dry_run_deployment}"

# The deploy moves this copy of the repository to the commit being deployed
# (see below). Refuse before changing anything on the server, including the
# image prune, if tracked files have local edits, so they are not discarded.
if [[ -n "\$(git status --porcelain --untracked-files=no)" ]]; then
    echo "ERROR: tracked files in ~/Projects/EvalAI on the server have local edits. Commit or discard them, then deploy again:" >&2
    git status --short --untracked-files=no >&2
    exit 1
fi

# Each deploy pulls images tagged with a new commit ID, and nothing removed the
# old ones, so they piled up until the root disk was full and docker login could
# not even save its credentials file. Prune before anything below writes to disk.
# Only images no container uses are removed: the release running now keeps its
# images, so it stays available for a rollback until the next deploy replaces it.
# A failed prune is not fatal, because the disk may still have room.
if [[ "\${DRY_RUN_DEPLOYMENT}" != "true" ]]; then
    echo "Removing Docker images that no container uses..."
    docker image prune --all --force || echo "WARNING: Docker image prune failed; continuing with the deploy." >&2
fi
echo "Root disk usage on the deployment host:"
df -h /

# Every docker compose command below reads docker-compose-\${TARGET_ENVIRONMENT}.yml
# from this server's copy of the repository, and nothing else updates that
# copy, so a merged and deployed change to a compose file never took effect.
# Move the copy to the commit being deployed, also when that is an older commit
# on the branch (a rollback). Local edits to tracked files were refused above.
# Stop instead of overwriting ignored files that an older commit still tracked
# (the env files were tracked before #5131). Other untracked files are left alone.
git fetch --quiet origin "\${TARGET_ENVIRONMENT}"
deploy_branch_tip="\$(git rev-parse FETCH_HEAD)"
deploy_checkout_target="\${COMMIT_ID}"
if [[ "\${deploy_checkout_target}" == "latest" ]]; then
    deploy_checkout_target="\${deploy_branch_tip}"
fi
if ! deploy_checkout_commit="\$(git rev-parse --verify --quiet "\${deploy_checkout_target}^{commit}")"; then
    echo "ERROR: commit \${deploy_checkout_target} is not in the server's copy of the repository, even after fetching origin/\${TARGET_ENVIRONMENT}." >&2
    exit 1
fi
if ! git merge-base --is-ancestor "\${deploy_checkout_commit}" "\${deploy_branch_tip}"; then
    echo "ERROR: commit \${deploy_checkout_commit} is not on origin/\${TARGET_ENVIRONMENT}." >&2
    exit 1
fi
# Older images cannot prepare holds or verify running workers. Keep the
# current checkout intact for its rollback checks and a coordinated switch.
if ! git cat-file -e "\${deploy_checkout_commit}:apps/challenges/management/commands/worker_rollout.py" ||
   ! git cat-file -e "\${deploy_checkout_commit}:apps/jobs/management/commands/check_challenge_updates.py" ||
   ! git cat-file -e "\${deploy_checkout_commit}:docker/prod/django/check_worker_recovery.py"; then
    echo "Automatic deployment requires a release with worker verification." >&2
    echo "Pause intake and recovery, drain deliveries and stop scheduled work. Run scripts/deployment/deploy.sh check-rollback \${TARGET_ENVIRONMENT} on the running release before a manual rollback." >&2
    exit 1
fi
# The image pulls and the worker refresh below select images by COMMIT_ID. Pin
# it to the commit the copy moves to, so that a deploy run without a commit ID
# (COMMIT_ID=latest) cannot pair one commit's compose file with another
# commit's images. If that commit has no images, the pull fails.
export COMMIT_ID="\${deploy_checkout_commit}"
if [[ "\${DRY_RUN_DEPLOYMENT}" == "true" ]]; then
    echo "Dry run: would move ~/Projects/EvalAI from \$(git rev-parse --short HEAD) to \${deploy_checkout_commit:0:8}."
else
    git checkout --quiet --no-overwrite-ignore -B "\${TARGET_ENVIRONMENT}" "\${deploy_checkout_commit}"
    echo "~/Projects/EvalAI is now at \$(git log -1 --format='%h %s')."
fi

# Authenticate against the registry region the compose files actually pin, not
# AWS_DEFAULT_REGION -- see ecr_registry_region in scripts/deployment/deploy.sh.
aws ecr get-login-password --region "\${ECR_REGISTRY_REGION}" | docker login --username AWS --password-stdin "\${AWS_ACCOUNT_ID}.dkr.ecr.\${ECR_REGISTRY_REGION}.amazonaws.com"
aws s3 cp "s3://cloudcv-secrets/evalai/\${TARGET_ENVIRONMENT}/docker_\${TARGET_ENVIRONMENT}.env" "./docker/prod/docker_\${TARGET_ENVIRONMENT}.env"

if [[ "\${DRY_RUN_DEPLOYMENT}" == "true" ]]; then
    echo "Dry-run mode enabled. Validating Docker Compose configuration only."
    docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" config >/dev/null
    exit 0
fi

docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" pull django nodejs celery memcached
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" run --rm --no-deps \
  django python /code/docker/prod/django/check_worker_recovery.py </dev/null
# A rollback must also cover accepted uploads and host updates. Check
# command discovery here without requiring the new tables before migration.
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" run --rm --no-deps \
  django python manage.py help check_challenge_updates </dev/null >/dev/null
# Release steps run once here, before any application container starts, because
# container-start.sh no longer runs them per container. Detach stdin so compose
# cannot consume the remaining commands from the SSH heredoc.
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" run --rm \
  django python manage.py migrate --noinput \
  </dev/null
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" run --rm \
  django python manage.py collectstatic --noinput \
  </dev/null
# Keep intake closed independently of challenge hosts' own pause settings.
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" run --rm \
  django python manage.py worker_rollout prepare --commit-id "\${COMMIT_ID}" \
  </dev/null
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" up -d --force-recreate --remove-orphans django nodejs celery memcached

# Beat runs inside the Celery worker. Check the running containers, since
# a one-off container alone does not establish which revision was started.
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" exec -T celery \
  python -c 'import os, sys; sys.exit(os.getenv("EVALAI_GIT_REVISION") != sys.argv[1])' \
  "\${COMMIT_ID}" </dev/null
docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" exec -T \
  django python manage.py help check_challenge_updates </dev/null >/dev/null
if ! docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" exec -T \
  django python manage.py worker_rollout deploy --commit-id "\${COMMIT_ID}" \
  </dev/null; then
    echo "Worker verification failed. Check pending submission holds." >&2
    exit 1
fi

# A failed web readiness check must fail the release without skipping the
# independent worker refresh or replacing the containers a second time.
if ! docker compose -f "docker-compose-\${TARGET_ENVIRONMENT}.yml" up -d --no-recreate --no-deps --wait --wait-timeout 90 nodejs; then
    # Report this specific failure to CI after core startup and refresh.
    echo "ERROR: Frontend did not become ready after deployment." >&2
    exit 75
fi
ENDSSH
}

case "${operation_name}" in
    auto_deploy)
        perform_auto_deploy
        ;;
    pull)
        validate_target_environment
        aws_login
        echo "Pulling environment variables file..."
        aws s3 cp \
            "s3://cloudcv-secrets/evalai/${target_environment}/docker_${target_environment}.env" \
            "./docker/prod/docker_${target_environment}.env"
        echo "Environment variables file downloaded successfully."
        echo "Pulling docker images from ECR..."
        docker compose -f "docker-compose-${target_environment}.yml" pull
        echo "Completed pull operation."
        ;;
    prepare-release)
        validate_target_environment
        prepare_release_for_environment "${target_environment}"
        echo "Completed prepare-release operation."
        ;;
    deploy-django)
        validate_target_environment
        # container-start.sh no longer migrates or collects static on boot, so
        # this standalone path has to do it or it would start django against an
        # unapplied schema and stale static assets.
        prepare_release_for_environment "${target_environment}"
        echo "Deploying django docker container..."
        docker compose -f "docker-compose-${target_environment}.yml" up -d django
        echo "Completed deploy operation."
        ;;
    deploy-nodejs)
        validate_target_environment
        echo "Deploying nodejs docker container..."
        docker compose -f "docker-compose-${target_environment}.yml" up -d --wait --wait-timeout 90 nodejs
        echo "Completed deploy operation."
        ;;
    deploy-nodejs-v2)
        validate_target_environment
        echo "Deploying new frontend docker container..."
        docker compose -f "docker-compose-${target_environment}.yml" up -d nodejs_v2
        echo "Completed deploy operation."
        ;;
    check-rollback)
        validate_target_environment
        lock_deployment_checkout
        # These checks need the current schema and running application.
        # They cannot pause external producers or drain queues themselves.
        rollback_check=(worker_rollout check-rollback)
        for hold in "${@:3}"; do
            if [[ ! "$hold" =~ ^[1-9][0-9]*$ ]]; then
                echo "Expected a numeric disabled hold ID from worker_rollout status." >&2
                exit 1
            fi
            rollback_check+=(--disabled-hold-id "$hold")
        done
        docker compose -f "docker-compose-${target_environment}.yml" exec -T \
            django python manage.py "${rollback_check[@]}" </dev/null
        docker compose -f "docker-compose-${target_environment}.yml" exec -T \
            django python manage.py check_challenge_updates </dev/null
        echo "Database checks passed. Keep intake, scheduled work and recovery paused until workers are verified."
        ;;
    deploy-celery)
        validate_target_environment
        lock_deployment_checkout
        # A standalone replacement must not start an older scheduler that
        # can replay deferred work before the receiving workers are ready.
        docker compose -f "docker-compose-${target_environment}.yml" exec -T \
            django python manage.py worker_rollout check-rollback </dev/null
        # The scheduler verifies new activations only for its own revision.
        running_revision="$(docker compose -f "docker-compose-${target_environment}.yml" exec -T \
            django python -c 'import os; print(os.environ["EVALAI_GIT_REVISION"])' </dev/null)"
        if [[ "${COMMIT_ID}" == "latest" ]]; then
            export COMMIT_ID="${running_revision}"
        elif [[ "${COMMIT_ID}" != "${running_revision}" ]]; then
            echo "Deploy Celery and Django at the same revision." >&2
            exit 1
        fi
        if [[ ! "${COMMIT_ID}" =~ ^[0-9a-f]{40}$ ]]; then
            echo "A full revision is required to deploy Celery." >&2
            exit 1
        fi
        docker compose -f "docker-compose-${target_environment}.yml" run --rm --no-deps celery \
            python -c 'import os, sys; sys.exit(os.getenv("EVALAI_GIT_REVISION") != sys.argv[1])' \
            "${COMMIT_ID}" </dev/null
        echo "Deploying celery docker container..."
        docker compose -f "docker-compose-${target_environment}.yml" up -d --no-deps celery
        echo "Completed deploy operation."
        ;;
    deploy-worker)
        validate_target_environment
        api_authentication_token="${3:-}"
        challenge_primary_key="${4:-}"
        if [[ -z "${challenge_primary_key}" ]]; then
            echo "Please provide the challenge ID."
            exit 1
        fi
        if [[ -z "${api_authentication_token}" ]]; then
            echo "Please provide the API authentication token."
            exit 1
        fi
        echo "Fetching queue name for challenge ${challenge_primary_key} on ${target_environment}..."
        queue_name_response="$(fetch_challenge_queue_name "${api_authentication_token}" "${challenge_primary_key}")"
        queue_name_array=($(echo "${queue_name_response//,/ }" | tr -d '[]'))
        challenge_queue_name="$(echo "${queue_name_array}" | tr -d '"')"
        echo "Deploying worker for queue: ${challenge_queue_name}"
        docker compose -f "docker-compose-${target_environment}.yml" run \
            --name="worker_${challenge_queue_name}" \
            -e "CHALLENGE_QUEUE=${challenge_queue_name}" \
            -e "CHALLENGE_PK=${challenge_primary_key}" \
            -d worker_py3_9
        echo "Deployed worker_py3_9 docker container for queue: ${challenge_queue_name}"
        ;;
    deploy-worker-py3-8)
        validate_target_environment
        api_authentication_token="${3:-}"
        challenge_primary_key="${4:-}"
        if [[ -z "${challenge_primary_key}" ]]; then
            echo "Please provide the challenge ID."
            exit 1
        fi
        if [[ -z "${api_authentication_token}" ]]; then
            echo "Please provide the API authentication token."
            exit 1
        fi
        echo "Fetching queue name for challenge ${challenge_primary_key} on ${target_environment}..."
        queue_name_response="$(fetch_challenge_queue_name "${api_authentication_token}" "${challenge_primary_key}")"
        queue_name_array=($(echo "${queue_name_response//,/ }" | tr -d '[]'))
        challenge_queue_name="$(echo "${queue_name_array}" | tr -d '"')"
        echo "Deploying worker_py3_8 for queue: ${challenge_queue_name}"
        docker compose -f "docker-compose-${target_environment}.yml" run \
            --name="worker_${challenge_queue_name}" \
            -e "CHALLENGE_QUEUE=${challenge_queue_name}" \
            -e "CHALLENGE_PK=${challenge_primary_key}" \
            -d worker_py3_8
        echo "Deployed worker_py3_8 docker container for queue: ${challenge_queue_name}"
        ;;
    deploy-remote-worker)
        validate_target_environment
        api_authentication_token="${3:-}"
        remote_queue_name="${4:-}"
        if [[ -z "${api_authentication_token}" ]]; then
            echo "Please provide the auth token."
            exit 1
        fi
        if [[ -z "${remote_queue_name}" ]]; then
            echo "Please provide the queue name."
            exit 1
        fi
        echo "Deploying remote worker for queue: ${remote_queue_name}"
        docker compose -f "docker-compose-${target_environment}.yml" run \
            --name="remote_worker_${remote_queue_name}" \
            -e "QUEUE_NAME=${remote_queue_name}" \
            -e "AUTH_TOKEN=${api_authentication_token}" \
            -d worker
        echo "Deployed remote worker container for queue: ${remote_queue_name}"
        ;;
    deploy-workers)
        validate_target_environment
        api_authentication_token="${3:-}"
        if [[ -z "${api_authentication_token}" ]]; then
            echo "Please provide the API authentication token."
            exit 1
        fi
        echo "Pulling queue names for ${target_environment} challenges..."
        queue_names_response="$(fetch_all_challenge_queue_names "${api_authentication_token}")"
        queue_names_array=($(echo "${queue_names_response//,/ }" | tr -d '[]'))
        for queue_name in "${queue_names_array[@]}"; do
            challenge_queue_name="$(echo "${queue_name}" | tr -d '"')"
            echo "Deploying worker for queue: ${challenge_queue_name}"
            docker compose -f "docker-compose-${target_environment}.yml" run \
                --name="worker_${challenge_queue_name}" \
                -e "CHALLENGE_QUEUE=${challenge_queue_name}" \
                -d worker_py3_9
            echo "Deployed worker_py3_9 docker container for queue: ${challenge_queue_name}"
        done
        ;;
    scale)
        validate_target_environment
        service_name="${3:-}"
        instance_count="${4:-}"
        if [[ -z "${service_name}" || -z "${instance_count}" ]]; then
            echo "Please provide both service name and instance count."
            exit 1
        fi
        echo "Scaling the containers..."
        docker compose -f "docker-compose-${target_environment}.yml" \
            up -d --scale "${service_name}=${instance_count}" "${service_name}"
        ;;
    clean)
        validate_target_environment
        {
            docker compose -f "docker-compose-${target_environment}.yml" rm -s -v -f
        } || {
            echo "Delete operation skipped since no container or image was found."
        }
        existing_image_ids="$(docker images -a -q)"
        if [[ -n "${existing_image_ids}" ]]; then
            docker rmi ${existing_image_ids}
            echo "Successfully cleaned all Docker images."
        else
            echo "No Docker images found to remove."
        fi
        ;;
    *)
        echo "EvalAI deployment utility script"
        echo "Usage: $0 {auto_deploy|pull|prepare-release|deploy-django|deploy-nodejs|deploy-nodejs-v2|deploy-celery|check-rollback|deploy-worker|deploy-worker-py3-8|deploy-remote-worker|deploy-workers|scale|clean} [environment]"
        echo
        echo "Examples:"
        echo "  ./scripts/deployment/deploy.sh check-rollback <environment> [disabled-hold-id ...]"
        echo "  ./scripts/deployment/deploy.sh auto_deploy"
        echo "  ./scripts/deployment/deploy.sh pull production"
        echo "  ./scripts/deployment/deploy.sh prepare-release production"
        echo "  ./scripts/deployment/deploy.sh deploy-django production"
        echo "  ./scripts/deployment/deploy.sh deploy-nodejs production"
        echo "  ./scripts/deployment/deploy.sh deploy-celery production"
        echo "  ./scripts/deployment/deploy.sh deploy-worker production <superuser_auth_token> <challenge_pk>"
        echo "  ./scripts/deployment/deploy.sh deploy-worker-py3-8 production <superuser_auth_token> <challenge_pk>"
        echo "  ./scripts/deployment/deploy.sh deploy-remote-worker production <auth_token> <queue_name>"
        echo "  ./scripts/deployment/deploy.sh deploy-workers production <superuser_auth_token>"
        echo "  ./scripts/deployment/deploy.sh scale production django 5"
        echo "  ./scripts/deployment/deploy.sh clean production"
        exit 1
        ;;
esac
