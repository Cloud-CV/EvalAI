# Website servers

Draft. Nothing here has run on AWS.

Staging and production are the same: identical private servers behind a load
balancer, started from the files in this folder. A release starts a new server,
waits until it is healthy, then removes the old one. If the new server does not
become healthy, the stack rolls back and the old one keeps serving. Nobody signs
in to a server to change it.

Create one stack for each, with `Environment` set to `staging` or `production`.
That sets the site's address, its settings module and the names of its images and
queues. Test each release on staging, then give production the same code.

Only these differ: names and addresses, and each one's own network, database,
bucket, secrets and accounts. Use the same server and `TrustedProxyCount` for both.
Staging has a server only [after a push](../staging). If one needs a change to these
files, both get it.
Sentry records every request on staging and a tenth of them in production.

| File | What it does |
|---|---|
| `server.yaml` | CloudFormation: server settings, Auto Scaling group, target group, firewall rules and permissions |
| `start-server.sh` | Runs on a new server: reads the secrets, checks the database, starts the website |
| `limit-containers.sh` | Keeps the containers away from Secrets Manager |
| `compose.yml` | The four containers on a server |
| `runtime_env.py` | Turns the secrets into settings for the containers |
| `prepare_database.py` | Runs once per release: migrations, static files, and what each login may do |
| `send_logs.py` | Runs on each server: sends what the containers print to CloudWatch |
| `logs.yaml` | CloudFormation: where the logs are kept, and the permission to add to them |

All but the two templates are read from the backend image, so they always match the
release.

## Server size and price

Staging and production both use the defaults, `t3a.medium` with 4 GB and
`on-demand`. Staging then shows whether production has enough memory for a release.

Two cheaper settings exist, and neither site uses them:

- `t3a.small`, 2 GB. The template runs fewer web and background processes on it, so
  that they fit. Older images ignore those smaller settings.
- `spot`. AWS can take the server back at two minutes' notice. Auto Scaling starts a
  new one, and the site can be down until that one is ready. A background task that
  was running starts again up to two hours later, and repeats what it had already
  done: a submission by link can be added twice. Do not use it for production.

## Before the first server

1. **Load balancer** in two public subnets, with certificates and a listener for
   the target group. Its security group must allow port 8080 to `ServerGroupId`.
2. **Server image** with rootless containerd, nerdctl, slirp4netns, iptables, the
   AWS CLI, an `evalai-run` user, and the RDS certificates at
   `/etc/evalai/rds-ca.pem`.
3. **Two private endpoints:** Secrets Manager, with private DNS, and a free S3
   gateway. Their policies must allow the three secrets, the media bucket, and the
   regional bucket that holds ECR's image layers. Everything else goes through the
   [NAT gateway](#internet-access).
4. **Secrets** under `SecretPrefix`: `db-web`, `django-signing`, and a new `app`
   with `LAMBDA_AUTH_TOKEN` and `WORKER_RECOVERY_AUTH_TOKEN`, which must differ.
   No value may contain a single quote or a backslash.
5. **Database** that accepts `DatabaseClientGroupId`, with migrations applied and
   a web login that can read `django_migrations`.

### Internet access

The servers have no public address. They need a NAT gateway in a public subnet, and
a route to it from their private ones. It carries everything except the database,
the secrets and S3:

- AWS: images, the queues, email, and starting scoring workers. Without it a new
  server does not start.
- Slack, Sentry, emails whose template is in SendGrid, and submissions by link.

Give the stack the gateway's public address in `GatewayAddresses`. The server's role
can use the registry, queues and email only from there, so stolen credentials are
useless elsewhere. If the address changes, update this stack and the one for
[logs](#logs) too.
Email can be sent only from `team@eval.ai`.

A private endpoint for one of these services also works, without a change here. Each
costs about $7 a month, and is cheaper than the gateway only above about 200 GB of
traffic a month.

Only HTTPS on port 443 can leave, so links that start with `http://` fail.

### Public files

Set `MediaDomain` to the address of a CloudFront distribution whose origin is
`MediaBucket`. Links to logos and other public files then use it, and CloudFront
delivers the first 1 TB each month for free. When it is empty, browsers download
them from the bucket, which charges for each GB after the first 100 a month.

- The bucket policy must let anyone read `static/` and, under `media/`, `logos/`,
  `headshots/`, `bg-images/` and `templates/preview-images/`, and nothing else.
  Turn on the bucket's `IgnorePublicAcls` setting, so that only the policy decides.
- Submissions and challenge files are private, and use signed links to the bucket.
- With CloudFront's `CachingOptimized` policy, a copy lasts up to a day. Each
  uploaded logo gets a new name, so a changed logo shows at once. Files under
  `static/` keep their names, so the admin pages can look out of date for a day
  after a release. A policy with a longer time makes that longer.
- A release does not check this address. Open a logo through it before setting it.

To undo it, clear `MediaDomain`. Stored files do not change.

### Containers

Containers share the server's role, which can read the secrets. Two things together
keep the secrets from them, so do not remove either:

- The role can read secrets only through Secrets Manager's private endpoint, not
  through the NAT gateway. That is why this service keeps an endpoint that costs
  money.
- `limit-containers.sh` closes every address in this network to the containers,
  except the private endpoints it lists. Secrets Manager is not one of them.

If you add a private endpoint for another service that the website uses, add it to
that list. When an endpoint's address changes, the containers can use the new one
within a minute.

### Logs

Create one stack from `logs.yaml` for each site, once. Give it the server's role,
and the same `GatewayAddresses` in production or `0.0.0.0/0` on staging. Then
release. Each server that starts from that release on sends its logs once a minute.

The logs are then in `/evalai/<environment>/website`, for 90 days in production and
30 on staging, with one stream for each server. Each line starts with its source:

| Starts with | What it is |
|---|---|
| `nodejs` | One line for each request: the visitor's address, time, address asked for, answer, size, seconds, and browser |
| `django` | What the application reports, and requests that failed or took over two seconds |
| `celery` | Background tasks |
| `server` | How the server's start went, with its release |

- A visitor's own address is the last one at the start of the line. Visitors can
  make up the ones before it.
- One-time codes in links, and tokens or passwords in addresses, are replaced with
  `[hidden]` before a line leaves the server. If a new kind of link holds a secret,
  add it to `send_logs.py`.
- Lines do contain visitors' addresses, and some contain email addresses.
- Servers can add lines, but not read, change or delete them. Someone who takes over
  a server can add false ones, also under another server's name.
- The website does not depend on this. If CloudWatch does not answer, the server's
  journal keeps the lines and they are sent later. A line can then appear twice.
- What a server has not sent is lost with it. That is about the last minute when it
  fails suddenly, and everything since the problem began when a release replaces it
  while CloudWatch does not answer.
  Problems that last for days lose lines too: the journal drops its oldest ones when
  it is full, and CloudWatch refuses those over two weeks old.
- If lines are missing, look in the server's console output for `Logs not sent`,
  `Logs too old for CloudWatch`, or `EVALAI_SERVER_LOGS_NOT_SENT` when the sender
  never started.
- To stop, update the stack with `Sending` set to `stopped`, and to `allowed` to start
  again. Do not delete it: the logs would stay, and a new stack cannot be created
  while they do.

The first 5 GB each month are free, for all logs in the account together. After that
CloudWatch charges about $0.50 for each GB.

## The first start on restored data

Set `BackgroundTasks` to `disabled`. The website then works, but Celery does not
start, so the scheduled jobs change nothing. Sign-up and password reset emails are
still sent, because the website sends those itself. Tasks that visitors cause wait
in the queue. Check the site and the restored data, empty the
queue if those tasks should not run, then update the stack with `enabled`.

## Not covered yet

- **Email templates.** `send_email` downloads each template from SendGrid, so
  those emails need [internet access](#internet-access) until the templates are
  kept in this repository.
- **Scoring workers** come from their own stack, `deploy/scoring`. Put its outputs
  in the `Worker...` parameters, with two public subnets. These servers stay in
  private ones. Until then the website refuses to start any worker. A
  stack update does not hold submissions or move the workers. A push to
  `production` [moves them](../production) when they are idle.
- **Rate limits.** Each server has its own cache. Limits count per server while a
  release has two running, and start again on the new one. Share one cache to
  avoid this. Do that, and use two zones, before setting `ServerCount` to 2.

## Release

A push does all of this: see [`deploy/staging`](../staging) and
[`deploy/production`](../production). By hand:

1. Build and push the images, and note their digests. Build the frontend with
   `NODE_ENV` set to the `Environment`. Without it, staging's pages would call
   production.
2. In the new backend image, and signed in as the owner of the tables, run
   `prepare_database.py --web-login <username>` with the username in `db-web`.
3. Update the stack with the three new digests.

To undo a finished release, update the stack with the previous digests, but only
after both checks that `deploy.sh check-rollback` runs have passed and new work is
paused. They show whether accepted work would be left half done. They run inside
Django, and these servers do not offer a way to do that yet. If the previous images
are older than [the smaller settings](#server-size-and-price), set `InstanceType`
back to `t3a.medium` in the same update.
