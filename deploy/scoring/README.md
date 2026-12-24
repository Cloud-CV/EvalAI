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
4. **Website settings.** Take the first four from the stack's outputs:

   | Setting | Value |
   | --- | --- |
   | `CLUSTER` | `ClusterName` |
   | `WORKER_TASK_ROLE_ARN` | `WorkerRoleArn` |
   | `EXECUTION_ROLE_ARN` | `ExecutionRoleArn` |
   | `SUBNET_SECURITY_GROUP` | `WorkerGroupId` |
   | `WORKER_SECRET_ARN` | The secret's full ARN |
   | `SUBNET_1`, `SUBNET_2` | See [Network](#network) |
   | `WORKER_ASSIGN_PUBLIC_IP` | See [Network](#network) |

   Without `CLUSTER`, the website uses `evalai-prod-cluster`. On staging, set
   `DJANGO_SETTINGS_MODULE` to `settings.staging`: the website picks worker images
   by it, and the stack's roles can only read their own environment's images.
5. **Try it.** Start one challenge's worker and make a submission.

## Network

Many challenges install Python packages, so their workers must reach the
internet. Nothing can connect to a worker either way: its security group has no
inbound rules.

| Subnets | `WORKER_ASSIGN_PUBLIC_IP` | Cost |
| --- | --- | --- |
| Public | `ENABLED` | A public address for each worker, only while it runs |
| Private, with a NAT gateway | `DISABLED` | The gateway, all the time, and every gigabyte that workers download |
| Private, with AWS endpoints only | `DISABLED` | The endpoints, all the time. Challenges cannot install packages |

Workers stop when their queue is empty, and each new one installs its challenge's
packages again. On public subnets those downloads are free.

The third needs endpoints for SQS, ECR, CloudWatch Logs and Secrets Manager, and
an S3 gateway.

## Good to know

- **First submission after a quiet spell.** AWS can take up to 15 minutes to
  report a queue that was idle for six hours, and the worker starts after that.
- **Existing services** keep their old network and definition. Delete them and
  let the website create them again.
- **Scaling role.** The first use of ECS scaling in an account needs the
  `AWSServiceRoleForApplicationAutoScaling_ECSService` service-linked role.
- **Out-of-memory Lambda.** To register a larger worker it needs `iam:PassRole`
  on both roles.

## Not covered

Code-upload challenges, EC2 workers, and challenges that use their host's AWS
keys. They still need permanent keys, and the website refuses to start them
without any.
