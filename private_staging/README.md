# Private staging deployment

Use this deployment for private sign-in and liveness checks. Existing accounts
sign in with their usual EvalAI username and password. The service uses the
same authentication backends and account checks as the API. It creates a
15-minute session and leaves existing API tokens alone. No password reset
or new schema is required. Public routes, workers, uploads and mail stay off.

## Start on a prepared web host

1. Verify the approved release digests, host binding, database access and
   empty runtime mount as described below.
2. As the host reader, run `python -m private_staging.read_runtime` once.
3. As the rootless operator, run `bash private_staging/deploy.sh web`.
   Verify the health check, sign-in and sign-out through the private gateway.

The migration planner is optional when the database already matches the
application schema. Keep migration credentials off the web host.

## Database access for web

Use a staging-only login with `CONNECT` on the database and `USAGE` on the
application schema. Django reads the user model columns of `auth_user` and
updates `last_login`. EvalAI also updates the `password` column when Django
upgrades an older hash after successful authentication. Review that column
grant separately before allowing accounts with older hashes. Session data
lives in Memcached. The web login needs no schema or token-table writes.

## Prepare the hosts

Use a private EC2 instance in `us-east-1` for web. If planning is required,
use a separate private host for it.
Require IMDSv2. Limit metadata access to the host reader, including blocking
container and rootless proxy paths. Allow the reader regional STS and Secrets
Manager access. Permit application traffic only to its service peers, internal
DNS and the approved staging PostgreSQL endpoint on port 5432.

| Process | EC2 reader role | Required secret names |
| --- | --- | --- |
| `migrate` | `evalai-staging-runtime-migrate-reader` | `db-migrate` |
| `web` | `evalai-staging-web-reader` | `db-web`, `django-signing`, `jwt-signing` |

The reader policies grant no secret access by default. After independently
verifying each host, instance profile, network boundaries and release, an
administrator sets the **IAM role tag** `EvalAIStagingInstanceId` to that
host's exact instance ID. Readers must have no permission to change tags.
Restrict who can tag these roles and pass them to EC2. The reader must call
Secrets Manager through the approved VPC endpoint from the instance's primary
private IPv4 address. Each secret requires `Application=EvalAI`,
`Environment=staging` and `Purpose=private-staging`. The read-only grants
assume the AWS managed Secrets Manager key. A customer managed key requires
a separate review of decrypt permissions.

Install the host-only Python package (`__init__.py`, `runtime.py`,
`read_runtime.py`) with current boto3. Protect `/etc/evalai` and
`/etc/evalai/reader.json` with root ownership, no symlinks or group/other
write access. Supply exactly these fields, substituting verified references
and the matching row above. Use full Secrets Manager ARNs including the
six-character suffix. Keep values out of files on disk, environment and logs.

```json
{
  "account": "<12-digit-account>",
  "environment": "staging",
  "process": "migrate",
  "stack": "runtime",
  "database_host": "<staging-rds-endpoint>",
  "secrets": {
    "db-migrate": "arn:aws:secretsmanager:us-east-1:<account>:secret:evalai/staging/runtime/db-migrate-<suffix>"
  }
}
```

For web, change `process` to `web` and replace the secrets map with all
three web names and their matching ARNs. Each `AWSCURRENT` database
SecretString is JSON with only `host` matching `database_host`, numeric
`port` 5432, `dbname` (1–63 letters, digits, underscores or hyphens),
`username` (`evalai_staging_web` or `evalai_staging_migrate`) and
`password` (at least 16 characters). Rotate both logins and generate
independent Django and JWT SecretStrings of 50–256 printable non-space
ASCII characters. Install a verified RDS CA bundle at `/etc/evalai/rds-ca.pem`.

Disable swap. Mount dedicated `nodev,nosuid,noexec` tmpfs at `/run/evalai`.
Create `staging/` under it with mode 02750, owned by the unprivileged
reader and the host group mapped to container GID 10001. Grant the separate
rootless operator directory traversal on the parent directories using an
execute-only ACL if needed. Keep mode 02750. Verify the bind mount and
mapped group access with synthetic files before fetching secrets.
Once per fresh mount, run
`python -m private_staging.read_runtime` as the reader with a clean
environment and no credential or proxy overrides. Stop on failure. The
application reads the resulting process directory read-only at startup.

## Plan, verify and serve

1. Build both images from a clean checkout using BuildKit, for example
   `docker build -f private_staging/docker/backend.Dockerfile .` and the
   equivalent `frontend.Dockerfile`. Scan and approve both plus Memcached.
   Preload the required digests from the regional ECR repositories
   `evalai-staging-backend` (both hosts), `evalai-staging-frontend` and
   `evalai-staging-cache` (web only) before startup.
2. Use a rootless nerdctl service account with a separate external CNI network
   per host, `evalai-staging-migration-db` or `evalai-staging-web-db`.
   On the web host only, provision the backend bridge once under that same
   account. Use the CNI plugins installed for the launcher.

   ```sh
   nerdctl --cni-path /usr/local/libexec/cni network create --internal evalai-staging_backend
   ```

   The launcher checks the native bridge, routes and firewall before starting
   web services. Compose treats this bridge as external so it cannot silently
   create a routable replacement. Confirm that a backend-only container can
   reach its peers and has no outbound connectivity. Check the loopback
   gateway separately. Keep the service closed if either check fails.

   Export the five non-secret Compose inputs on both hosts, `AWS_ACCOUNT_ID`,
   `STAGING_DB_HOST` matching the reader, `STAGING_BACKEND_DIGEST`,
   `STAGING_FRONTEND_DIGEST` and `STAGING_CACHE_DIGEST` (each digest is
   `sha256:` plus 64 lowercase hexadecimal digits).
3. If schema verification is needed, run `bash private_staging/deploy.sh plan`
   on the migration host only. Review `migrate --plan --noinput`, the
   database backup, ownership and grants. This command applies no changes.
4. Run `bash private_staging/deploy.sh web` on the web host only. Verify
   service DNS, isolation and the sole published socket `127.0.0.1:18080`.
   Use a trusted private TLS gateway for `https://staging.eval.ai`
   forwarding the original host to the loopback listener. Check certificate
   validation, GET `/api/health/` (liveness only), anonymous
   `/access/session`, blocked API routes, successful sign-in with a test
   account, rejection of incorrect passwords and sign-out. Keep the gateway closed if any check fails.

Run offline checks with
`python -m unittest private_staging.tests.test_runtime private_staging.tests.test_deployment`
using Compose v2+ or PyYAML. Check the sign-in form with
`node --test private_staging/tests/test_access.js` on Node.js 18 or newer.
Run `pytest -q private_staging/tests/test_access.py`
only against the disposable Django test database.

For rollback, close the gateway first. Stop and remove the private containers
and cache, remove the role bindings, then retire the tmpfs mounts. A restart
or rotation requires new mounts and fresh reader runs. Restore only approved
digests and compatible schema. Review schema rollback separately.
