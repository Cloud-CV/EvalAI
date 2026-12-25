# Scoring workers

How EvalAI scores prediction-file submissions without copying the website's
AWS keys or database login into each worker.

```text
website ── creates one ECS service per challenge ──► worker on Fargate
                                                      ├─ own IAM role: queues, files
                                                      ├─ own database login: scores only
                                                      └─ evaluation script: neither
```

The website creates each challenge's service and its scaling. A worker starts
when its queue has a message and stops when the queue is empty.

## Set up

1. **Database login.** Run [`database.sql`](database.sql) as the owner of the
   tables, then set the password. Run it again after every release's migrations,
   before its workers start. Workers cannot read a new `challenge` column until
   then.
2. **Secret.** Create one in Secrets Manager with exactly these keys:
   `RDS_USERNAME` (`evalai_worker`), `RDS_PASSWORD` and `SECRET_KEY`. Generate a
   new `SECRET_KEY`. Workers sign nothing, so they must not have the website's.
3. **AWS.** Create a stack from [`workers.yaml`](workers.yaml). It starts nothing.
   Confirm the email that AWS sends to `AlertEmail`, then
   [test the alert](#network).
4. **Website settings.** Take the first four from the stack's outputs:

   | Setting | Value |
   | --- | --- |
   | `CLUSTER` | `ClusterName` |
   | `WORKER_TASK_ROLE_ARN` | `WorkerRoleArn` |
   | `EXECUTION_ROLE_ARN` | `ExecutionRoleArn` |
   | `SUBNET_SECURITY_GROUP` | `WorkerGroupId` |
   | `WORKER_SECRET_ARN` | The secret's full ARN |
   | `SUBNET_1`, `SUBNET_2` | Two public subnets. See [Network](#network) |
   | `WORKER_ASSIGN_PUBLIC_IP` | `ENABLED` |

   Without `CLUSTER`, the website uses `evalai-prod-cluster`. On staging, set
   `DJANGO_SETTINGS_MODULE` to `settings.staging`: the website picks worker images
   by it, and the stack's roles can only read their own environment's images.
5. **Try it.** Start one challenge's worker and make a submission.

## Network

Put workers in two **public** subnets, on staging and production alike. The
website and the database stay in private ones.

Workers stop when their queue is empty, and each new one installs its challenge's
packages again. In a public subnet those downloads are free, and a worker's public
address costs money only while it runs. In a private subnet every download goes
through a NAT gateway, which charges for each gigabyte.

| Good to know | |
| --- | --- |
| Incoming | Nothing can connect to a worker, because `WorkerGroupId` has no inbound rules. Nothing else keeps the internet out, so never add one |
| Address | Each worker gets a new one. A service that only admits known addresses cannot admit them |
| Room | Each worker uses one address in its subnet, next to the load balancer |

**The alert.** `AlertEmail` gets an email when someone adds an inbound rule to
`WorkerGroupId`. It needs a CloudTrail trail that records management events in this
region. Confirm the subscription AWS sends, then test it with a rule that only lets
workers reach each other on an unused port:

```sh
rule="--group-id $WORKER_GROUP --protocol tcp --port 1 --source-group $WORKER_GROUP"
aws ec2 authorize-security-group-ingress $rule
aws ec2 revoke-security-group-ingress $rule
```

No email within 15 minutes means that the alert does not work.

**Private endpoints.** If the VPC has endpoints with private DNS, workers use them
in public subnets too, and cannot start if one refuses them. Set `EndpointGroupId`,
and let these through in the endpoints' policies:

| Endpoint | Who | What |
| --- | --- | --- |
| `ecr.api`, `ecr.dkr` | `ExecutionRoleArn` | Sign in, and pull `evalai-<environment>-worker-py*` and `evalai-<environment>-code-upload-worker` |
| `ecr.api`, `sts` | Code-upload hosts' AWS accounts | Create and describe repositories, and `GetFederationToken`, so participants can upload images |
| `secretsmanager` | `ExecutionRoleArn` | Read the worker secret |
| `logs` | `ExecutionRoleArn` | Write to `challenge-pk-*` log groups |
| `s3`, if the public subnets route to it | `WorkerRoleArn` | The media bucket, and ECR's image layers for everyone |

## Good to know

- **First submission after a quiet spell.** AWS can take up to 15 minutes to
  report a queue that was idle for six hours, and the worker starts after that.
- **Database address.** Workers check the database's certificate, so `RDS_HOSTNAME`
  must be the name RDS gave it in `us-east-1`, not an alias.
- **Existing services** keep their old network and definition. Delete them and
  let the website create them again.
- **Scaling role.** The first use of ECS scaling in an account needs the
  `AWSServiceRoleForApplicationAutoScaling_ECSService` service-linked role.
- **Out-of-memory Lambda.** To register a larger worker it needs `iam:PassRole`
  on both roles.

## Not covered

EC2 workers, prediction challenges that use their host's AWS keys, and
code-upload challenges whose cluster is in EvalAI's own account. They still need
permanent keys, and the website refuses to start them without any.

A code-upload challenge with its host's AWS keys works. The container that starts
Jobs signs in to the host's cluster with those keys. If the challenge also has a
static dataset, a second container scores the predictions with `WorkerRole`.
