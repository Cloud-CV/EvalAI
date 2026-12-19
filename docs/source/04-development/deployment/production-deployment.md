# Production Deployment

EvalAI production runs on AWS with containerized Django, workers, and managed data stores. This page summarizes operator concerns; internal runbooks may contain environment-specific values.

## Components

- **Web/API** — Django application behind load balancers
- **Workers** — submission, remote, and code-upload workers
- **Database** — PostgreSQL
- **Queue** — Amazon SQS for submission messages
- **Storage** — S3 for submission files and challenge assets

## Configuration

Use environment-specific Django settings modules (`production`, `staging`). Secrets (database URLs, AWS keys, auth keys) must be supplied via environment variables or your secret manager — never committed to the repository.

## Staging release requirements

The `ci-cd` workflow requests an AWS release only for a protected push to
`staging` after code quality, backend tests and the frontend build and tests
all pass. Pull requests and pushes to other branches cannot start this job.
The separate Codecov report remains a PR check. The request job does not
wait for that report or for a second approval. If only the staging request
fails, a read-only check verifies all three successful validation jobs for
that commit before uploading coverage. The release failure stays visible.

Store the staging pipeline name in the repository Actions secret
`STAGING_PIPELINE_NAME`. Only the release job maps it into its environment.
A missing or malformed name fails the check before AWS authentication.
Create the pipeline and verify its release checks before setting the
repository Actions variable `STAGING_PIPELINE_ROLE_ARN`. Leave this variable
unset to disable release requests. Use a dedicated GitHub OIDC role named
`evalai-staging-github-start` with a 15-minute session. Restrict trust to
this repository, the `ci-cd` workflow and the staging branch. Grant only
`codepipeline:StartPipelineExecution` on that staging pipeline in `us-east-1`.
Keep application credentials out of GitHub. Do not reuse an SSH deployment role.

Configure the CodeConnections action named `Source` for `Cloud-CV/EvalAI`,
branch `staging`, with `DetectChanges` disabled and no push triggers. Accept
only the tested commit ID. A successful request means AWS accepted the
execution. Check the pipeline outcome and application health separately.
Before building and again before switching traffic, verify the source revision
against the current staging head and its successful GitHub validation jobs.
Keep scoring disabled. Production follows its own release process.

1. Pin the tested Git commit and image digests. Verify the staging account,
   region and deployment target. Use a dedicated release role outside PR jobs.
2. **Before starting Django**, run `python3 scripts/lambda/release_challenge_cleanup.py`
   from that exact revision with `DEPLOYMENT_BRANCH_NAME=staging`, the verified
   `AWS_REGION` and `AWS_ACCOUNT_ID`, and `DRY_RUN_DEPLOYMENT=false`. Require
   success. The helper checks the handler and Scheduler targets, updates
   the code if needed, waits for old invocations to drain and rechecks the
   digest, revision and targets. On interruption, rerun the helper and wait
   for it to finish. A dry run or a standalone Lambda update cannot replace
   this check. The legacy deploy script skips it outside GitHub Actions.
3. Run [migrations](../maintenance/migrations.html) once with a dedicated
   migration identity. Verify API and frontend readiness separately.
4. Include workers only in a release authorized to resume scoring. The
   legacy rollout calls `python manage.py worker_rollout prepare --commit-id <git-sha>`
   before replacing services and `python manage.py worker_rollout deploy --commit-id <git-sha>`
   after the new Django and Celery revisions are ready. Keep intake closed
   on failure. In the running Django container, inspect holds with
   `python manage.py worker_rollout status --commit-id <git-sha>`. Replace
   `<git-sha>` with the full 40-character lowercase hexadecimal commit
   matching that image's `EVALAI_GIT_REVISION`. The command rejects a
   missing or mismatched revision before it lists holds.
5. For releases with EKS scoring enabled, follow the
   [Lambda and sweep checks](scaling-guidelines.html#eks-node-auto-scaling).
   A failed readiness check still fails the release.

## ECS worker images and ECR lifecycle

ECS task definitions pin container image digests at registration time. Retain
the digests used by active tasks and rollback revisions. Validation alone
does not refresh worker task definitions.

**Recommended ECR lifecycle rules:**

- Keep the last 20 commit-tagged images per worker repository, or retain commit tags for at least 30 days.
- Avoid deleting image digests immediately after retagging `:latest`.
- Per-challenge Python versions (`3.7`, `3.8`, `3.9`) are selected via `worker_python_version` (default `3.9`) or a custom `worker_image_url`.

**Manual recovery for enabled workers only**

A task definition refresh does not perform the coordinated rollout above.

```bash
python manage.py refresh_worker_task_definitions --commit-id=<git-sha>
```

Or use the Django admin action **Refresh worker task definitions** on selected challenges.

## Self-hosted / forked EvalAI

Fork operators approve challenges via Django admin — see [Approval Process](../../02-for-challenge-hosts/hosting-guide/approval-process.html). Restart workers after approval so evaluation scripts load.

## See also

- [Worker Setup](worker-setup.html)
- [Scaling Guidelines](scaling-guidelines.html)
- [Monitoring](../maintenance/monitoring.html)
