# Releasing production

A push to the `production` branch releases it. The site stays open: a new server
starts beside the old one, and the old one goes only when the new one is healthy.

[`release.yaml`](release.yaml) is the CloudFormation template for all of this. It
costs nothing by the hour. The servers come from [`deploy/website`](../website) and
the scoring workers from [`deploy/scoring`](../scoring).

## What a push does

1. GitHub runs the tests, then builds the six images and uploads them.
2. AWS waits for an older release to finish, and checks that all six images exist
   and that the website's stack can be updated.
3. A one-time job applies migrations, uploads static files and sets the logins'
   access: `deploy/website/prepare_database.py`.
4. The website's stack gets the new images, which replaces the server.
5. The scoring workers move to the new release. Idle ones move at once. A busy one
   moves within 15 minutes of finishing. One that a challenge always keeps on
   (`min_ecs_workers`) moves when its queue was empty at two checks in a row, 15
   minutes apart. An entry that reaches a worker while it moves may be scored a
   second time from the start.
6. Meanwhile, GitHub opens the site from outside. This only reports a problem. The
   workers do not wait for it, because a newer push stops the run on GitHub.

GitHub can only upload images and start a release. It cannot read passwords, or
change servers, networks or permissions.

Try each release on [staging](../staging) first, by pushing the same commit there.
Nothing enforces this.

## What a release must keep working

The old server and busy workers run the previous code on the updated database, for
minutes and sometimes days. So:

- Remove or rename a column in a later release than the one that stops using it. A
  new column needs a default that the database itself applies, or must allow nulls.
- Messages in the queues must stay readable for the previous release's workers.

A migration that waits more than 15 seconds for a table gives up, and the release
stops there. Otherwise every visitor who needs that table would wait behind it.
Push again at a quieter time.

A background task that runs on the old server when it goes starts again on the new
one, up to two hours later.

## When something goes wrong

An email says when a release fails or takes two hours, and when a worker has been
busy for three days. The run on GitHub shows the reason.

| It stopped at | The site | What to do |
|---|---|---|
| Tests or images | Unchanged | Fix it and push again |
| The database job | Previous release. The migrations before the one that failed stay | Read the `/evalai/production/release-database-job` log group, then push a fix |
| The new server, after 20 minutes | Previous release, on the updated database | Read its [logs](../website/README.md#logs), or its console output, which has `EVALAI_SERVER_...` lines |
| Opening the site | New release, and workers are moving to it | Open it yourself. The server passed its own checks |

**To undo a release**, revert the commit on `production`. It goes through the same
steps. Migrations are not undone, so the older code has to work with them. If
entries might be left half scored, read
[how to undo a finished release](../website/README.md#release) first.

## Set up once

Needs the stacks from `deploy/website` and `deploy/scoring`, and production's
network, database, secrets and image repositories.

1. Create the `evalai-production-release` stack from `release.yaml`.
2. In the policy of Secrets Manager's private endpoint, let the role in the
   `JobExecutionRoleArn` output read the secret in `DatabaseOwnerSecretArn`.
3. Let ECR delete old images, with these rules:
   - The four worker repositories: first a rule that keeps 1 image whose tag starts
     with `latest`, then one that keeps 10 whose tag starts with `release-`. Without
     the first, ten failed releases would delete the image that workers use. A busy
     worker may need the image of an older release for three days, so do not keep
     fewer than there can be releases in that time.
   - `backend` and `frontend`: keep 10 whose tag starts with `release-`. The running
     server's image must stay, because a replacement server needs it.
4. In the GitHub repository, set the variable `PRODUCTION_RELEASE_ROLE_ARN` to the
   `GitHubRoleArn` output. Until then, a push only runs the tests. To stop
   releasing by push, delete the variable.

A push does not apply changes to templates. Update those stacks by hand. After the
first release, CloudFormation remembers the pipeline's role for the website's stack,
and that role may only replace servers. For any other change to that stack, pass a
role that may make it with `--role-arn`.

## Not covered

- **Workers whose image is not called `latest`**, such as the one in the
  `worker-java11` repository. Build it again by hand when the workers' code changes.
- **Workers that hosts run themselves**, and workers on their own EC2 server.
