# Staging, only when it is needed

Staging does not exist until someone pushes to the `staging` branch. The push
creates it, with its database. Half an hour after the site is ready, it is
deleted again.

| File | What it does |
|---|---|
| `site.yaml` | CloudFormation: what costs money by the hour. Database, load balancer, NAT gateway, private endpoint and DNS name |
| `switch.yaml` | CloudFormation: the workflow that turns staging on and off, its timer, its alarms and GitHub's access. Costs nothing by the hour |

The server comes from [`deploy/website`](../website) and scoring workers from
[`deploy/scoring`](../scoring), as in production. Both stacks stay. While staging
is off, the first has no servers and the second no workers.

## What a push does

1. GitHub runs the tests, then builds the images and uploads them.
2. AWS deletes what an earlier push left, including its scoring workers and the
   messages in the background queue.
3. It creates everything in `site.yaml`. The database is a new copy of the one
   saved snapshot, so what testers changed last time is gone.
4. The server's permissions get the new NAT gateway's address, because they work
   from no other. See [`deploy/website`](../website#internet-access).
5. A one-time job applies migrations, uploads static files and sets the logins'
   access: `deploy/website/prepare_database.py`.
6. One server starts. When it is healthy, the timer is set to 30 minutes, and the
   run on GitHub shows when staging turns off.

Files uploaded to staging's bucket stay. So do submission queues.

Before it changes anything, AWS sets the timer to two hours. So if a step hangs, or
turning off fails, it tries again. If a step of turning on fails, what was created
stays for 30 minutes, so that someone can look.

The copy forgets which workers and worker images the saved site had. Start a
challenge's workers to score with the new release.

A push while staging is on starts again from step 1, and the newest push wins.

## Stay on longer, or turn off now

On GitHub, open Actions, then **Staging timer**, then Run workflow on master. Choose
one hour longer, as often as needed, or turn off now.

## When something goes wrong

Alarms send an email when a run fails or takes two hours, and when the database has
existed for four hours.

- **Why it failed:** the run on GitHub shows the reason. The last run of the
  `evalai-staging-switch` state machine shows the step.
- **The database job:** its output is in the `/evalai/staging/database-job` log
  group.
- **The server:** read its [logs](../website/README.md#logs), which stay after staging
  is off. Its console output has `EVALAI_SERVER_...` lines too.
- **"Staging is off, but these still cost money":** something was added to
  staging's network by hand. Delete it. Do not run other things in that network or
  in the scoring cluster, because turning staging off removes them or fails.

## Set up once

Needs the stacks from `deploy/website` (`ServerCount` 0, and any address in
`GatewayAddresses`, such as `192.0.2.1/32`) and `deploy/scoring`, and
staging's network, secrets, certificate, image repositories and bucket.

1. Save a snapshot of the staging database. Its name must start with
   `evalai-staging-`.
2. Create the `evalai-staging-switch` stack from `switch.yaml`.
3. Create the `evalai-staging-site` stack from `site.yaml`, with `State` set to
   `stopped`, the snapshot's name, and three values from the first stack's outputs.
   Give both stacks the tags `Environment=staging` and `Application=EvalAI`, so
   that the bill shows what staging costs. Keep the stacks' names: the workflow may
   change only stacks with those names.
4. In the GitHub repository, set two variables from the first stack's outputs:
   `STAGING_RELEASE_ROLE_ARN` to `GitHubRoleArn`, and `STAGING_TIMER_ROLE_ARN` to
   `GitHubTimerRoleArn`. Until then, a push only runs the tests.
5. Let ECR delete old images. Keep the newest release of each repository and
   whatever `latest` points to.

The address in the `db-web` and `worker` secrets must stay the same for every copy.
`DatabaseIdentifier` decides it.

After a change to a template, update its stack by hand, while staging is off. A
push does not apply it.

## Use a newer saved copy

1. Turn staging on and change the data.
2. Save a new snapshot of the running database.
3. Once staging is off, update the `evalai-staging-site` stack with the new name in
   `DatabaseSnapshot`, and nothing else.
4. Push to `staging`. When it works, delete the old snapshot.
