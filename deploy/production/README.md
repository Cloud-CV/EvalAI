# Production servers

Draft. Nothing here has run on AWS.

Production runs on identical private servers behind a load balancer. A release
starts a new server, waits until it is healthy, then removes the old one. If the
new server does not become healthy, the stack rolls back and the old one keeps
serving. Nobody signs in to a server to change it.

| File | What it does |
|---|---|
| `server.yaml` | CloudFormation: server settings, Auto Scaling group, target group, firewall rules and permissions |
| `start-server.sh` | Runs on a new server: reads the secrets, checks the database, starts the website |
| `compose.yml` | The four containers on a server |
| `runtime_env.py` | Turns the secrets into settings for the containers |

The last three are read from the backend image, so they always match the release.

## Before the first server

1. **Load balancer** in two public subnets, with certificates and a listener for
   the target group. Its security group must allow port 8080 to `ServerGroupId`.
2. **Server image** with rootless containerd, nerdctl, slirp4netns, iptables, the
   AWS CLI, an `evalai-run` user, and the RDS certificates at
   `/etc/evalai/rds-ca.pem`.
3. **Private endpoints.** Add SQS. Let the S3 endpoint reach the media bucket, the
   email endpoint send real messages, and the Secrets Manager endpoint read `app`.
4. **Secrets** under `SecretPrefix`: `db-web`, `django-signing`, and a new `app`
   with `LAMBDA_AUTH_TOKEN` and `WORKER_RECOVERY_AUTH_TOKEN`, which must differ.
5. **Database** that accepts `DatabaseClientGroupId`, with migrations applied and
   a web login that can read `django_migrations`.

## Not covered yet

- **Email templates.** `send_email` downloads each template from SendGrid. These
  servers have no internet access, so those emails fail until the templates are
  kept in this repository. Slack, Sentry and submissions by link also need the
  internet.
- **Logs** stay on the server and are lost with it. Send them to CloudWatch before
  launch. Startup results are in the EC2 console output, as `EVALAI_SERVER_...`.
- **Scoring workers.** The role cannot start them.
- **Two servers.** Each has its own cache, so rate limits count per server. Share
  one cache, and use two zones, before setting `ServerCount` to 2.

## Release

1. Push the images, and note their digests.
2. Apply migrations and upload static files.
3. Update the stack with the three new digests. To undo a finished release, update
   it again with the previous digests.
