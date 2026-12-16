# Worker Setup

Submission workers pull messages from the queue and execute challenge `evaluate()` functions.

## Development

Run the worker from the repository root with your development settings.

```bash
python -m scripts.workers.submission_worker
```

Ensure Django, database, and SQS (or local queue) match your `docker-compose` development setup.

## Docker Compose

Select the profile matching the worker's Python version.

```bash
docker compose --profile worker_py3_9 up --build
```

After approving a challenge on a self-hosted instance, restart its worker to reload the evaluation script.

```bash
docker compose --profile worker_py3_9 restart worker_py3_9
```

## Worker startup behavior

1. The worker creates a temporary working directory.
2. It starts a fresh evaluator process for each active challenge. A single-threaded evaluator can keep its model loaded between submissions.
3. It connects to the submission queue and listens for messages.

## Keep worker credentials out of scoring code

The submission and remote workers keep service credentials in the coordinator.
The coordinator downloads inputs and handles API, queue and storage operations.
It passes file paths, phase information and submission metadata to an evaluator
over a local socket. Requests and replies use JSON. The coordinator also
sends the evaluator two write-only file descriptors for output. Avoid putting
secrets in challenge files, dependency URLs or submission metadata.

The evaluator and the dependency installer start with a fresh home and an
explicit set of environment variables for Python, pip, the locale and paths.
The Debian worker images use `setpriv` to run both processes as UID 65534 with
no supplementary groups or privilege gains. The evaluator can write under its
temporary home. Keep challenge packages and input files readable by that user.
Local workers launched as a non-root user keep the caller's UID.

The coordinator creates new stdout and stderr pipes for each call and
discards scoring output when the phase disables logs. Subprocesses that
outlive a submission keep their old pipes. The coordinator caps capture and
filtered output at 1 MiB per stream per call, including any truncation marker
in the output limit. It accepts a JSON response of up to 64 MiB.
Before reusing an evaluator, the worker checks the Linux task list for
remaining threads. If any other thread is alive or the list cannot be read,
the worker starts a new interpreter. Join background threads before returning.
Models with persistent native thread pools may need to reload on every call.
Remote dispatch returns an acknowledgement on success. Only the worker that
scores a submission sends the full result back to its coordinator.

### Configure evaluator package sources

The worker preserves offline installs and does not pass coordinator index
URLs, credentials or private pip config files to the evaluator. If the
coordinator has custom package sources or a private config, the evaluator
disables package indexes by default. To use an approved mirror or local
wheel directory, mount a **credential-free** [pip configuration file](https://pip.pypa.io/en/stable/topics/configuration/)
at `/etc/evalai/evaluator-pip.conf` that the evaluator user can read.
Both the requirements installer and import-time pip use this file.
An explicit `PIP_NO_INDEX=1` still takes precedence. This setting disables
[index lookup](https://pip.pypa.io/en/stable/cli/pip_install/#cmdoption-no-index).
Use network controls to restrict direct downloads and other outbound traffic.

### Log access and isolation limits

The workers filter environment assignments, known values and common credential
formats before forwarding diagnostics. Filtering can hide ordinary output and
cannot reliably detect arbitrary transformations or past values. Keep secrets
out of the evaluator even if logs are disabled.

Verified challenge hosts can view three days of worker logs in Manage.
Participants can see their team's saved stdout and stderr. The separate
code-upload environment log link is for hosts only. These checks apply to
EvalAI's API. Keep the stored files private and check object permissions
separately. The log API also filters older messages, but cannot change the
original CloudWatch records or files already stored in S3.

The current ECS templates still pass credentials to the coordinator. Anyone
with [permission to describe a task definition](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/taskdef-envfiles.html)
can read its plain environment entries. Plan a separate migration to a
least-privilege coordinator task role and secret references for the other
services. Test the queue, database and artifact storage before removing
the coordinator's existing credentials.

**For untrusted packages, use a separate execution boundary.** A process in
the same container still shares the filesystem and network. Run installers and
evaluators in a separate, disposable [Fargate task](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-iam-roles.html)
or equivalent sandbox with no task role, credential mounts, metadata access
or route to internal services. Give the coordinator only the permissions it
needs. Keep tokens used by Kubernetes environment containers and sidecars
scoped to their job. The Python process controls described here do not
isolate arbitrary container images.

## Roll out a worker security update

1. If credentials appeared in logs, restrict access to the originals, preserve
   evidence privately, revoke exposed credentials and sessions, and replace
   affected secrets from a trusted account. [CloudWatch masking](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/mask-sensitive-log-data.html)
   only applies to newly ingested events.
2. Rebuild the API and all worker images. In staging, use a synthetic setting
   known only to the coordinator. Confirm that installation, import, scoring
   and a subprocess cannot see it. Check host logs and the saved stdout and
   stderr of a failed submission. Never print production settings to test this.
3. Deploy the API and workers. Verify the image digest and running task
   revision for each challenge. The deploy script warns and continues if
   a worker refresh fails. The default refresh covers active, approved ECS
   challenges with task definitions. Update EC2, remote, custom and inactive
   workers separately before they accept work.

Use `python manage.py refresh_worker_task_definitions --dry-run` to count
the challenges eligible for refresh. This count does not verify running tasks.

## Message format

The submission worker reads the following fields from each queue message.

```json
{
  "challenge_pk": "<pk>",
  "phase_id": "<phase_pk>",
  "submission_pk": "<submission_pk>"
}
```

See [Submission Types](../../03-for-participants/submissions/submission-types.html) for processing details.

## Remote and code-upload workers

- Hosts can run `EvalAI-Starters/remote_challenge_evaluation` for [Remote Evaluation](../../02-for-challenge-hosts/evaluation/remote-evaluation.html).
- Code upload uses `scripts/workers/code_upload_submission_worker.py`.

## See also

- [Production Deployment](production-deployment.html)
- [Scaling Guidelines](scaling-guidelines.html)
