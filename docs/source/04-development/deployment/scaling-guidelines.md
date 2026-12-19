# Scaling Guidelines

EvalAI scales web traffic and evaluation throughput independently.

## Submission workers

- Add worker processes or containers when submission backlog grows (near challenge deadlines).
- Workers are stateless aside from per-process evaluation script caches — horizontal scaling is safe.
- Remote evaluation challenges do not use EvalAI workers for `evaluate()` — hosts scale their own workers instead.

## Auto-scaling scripts

The repository includes maintenance scripts under `scripts/monitoring/` (for example `auto_scale_workers.py`, `auto_scale_eks_nodes.py`) used in deployed environments to adjust capacity from queue depth and challenge metadata.

## EKS node auto-scaling

Code-upload challenges run submissions as Kubernetes Jobs on a per-challenge EKS cluster. `scripts/lambda/auto_scale_eks_nodes_lambda.py` resizes that cluster's nodegroup from the challenge's pending submission count.

It runs in two modes:

- **Event-driven** — Django invokes it asynchronously via `trigger_eks_node_autoscale()` when a submission is created or crosses the pending/terminal boundary.
- **Scheduled sweep** — an EventBridge rule invokes it with `{"sweep": true}` to reconcile every eligible challenge. Event-driven invocations are best-effort, so this sweep is what prevents a single dropped invoke from leaving a nodegroup running with nothing left to scale it down, or stuck at zero nodes with submissions pending.

### Releasing the autoscaler

The validation-only `ci-cd` workflow does not update the Lambda or its
EventBridge rule. Leave both off while staging scoring is paused. Before
enabling EKS scoring, the release operator must reconcile the function and
sweep from the tested revision. Repeat this after each applicable service
rollout, including a non-cancelled release where core services started but
the final frontend readiness check failed. Keep that release marked failed.

Run the following only in the authorized staging release environment with
the verified staging account, region and existing function configuration.
Keep `SKIP_SCHEDULE` unset. Supply any configuration changes through the
release service's secret store. Never paste an authentication token into
a shell command or a PR.

```bash
ENVIRONMENT=staging bash ./scripts/lambda/deploy_auto_scale_eks_nodes_lambda.sh
```

For a read-only preflight, skip deployment and perform just these checks.
Repeat them after reconciliation. Stop on a failed check.

1. In Lambda, verify `evalai-staging-auto-scale-eks-nodes` is active, the
   last update succeeded and the code matches the intended release.
2. In EventBridge, verify `evalai-staging-auto-scale-eks-nodes-sweep` is
   `ENABLED` with the expected schedule (default `rate(10 minutes)`).
3. Confirm target ID `1` points to that exact Lambda ARN with constant JSON
   input `{"sweep":true}`. Use `aws lambda get-policy` on the staging function
   to verify an Allow statement for `events.amazonaws.com` with action
   `lambda:InvokeFunction`, the exact function ARN and `AWS:SourceArn`
   restricted to this rule's ARN. An existing statement ID can cause the
   script to skip adding permission even when the grant is stale. Stop
   if the policy cannot be read or the grant does not match.

The deployment role needs `lambda:GetPolicy` for the staging function, `lambda:GetFunction`, `lambda:GetFunctionConfiguration`, `lambda:UpdateFunctionCode`, `lambda:UpdateFunctionConfiguration`, `lambda:AddPermission`, `events:PutRule`, `events:DescribeRule`, `events:PutTargets`, and `events:ListTargetsByRule`. `lambda:GetFunctionConfiguration` is what the `aws lambda wait function-updated` waiter polls, so a role without it fails mid-deployment even though the update itself succeeded.

Pass `DLQ_ARN` to route failed asynchronous invocations to a dead-letter queue. The script only sets the dead-letter configuration; the Lambda's own execution role still needs `sqs:SendMessage` on that queue, or `sns:Publish` on that topic, or failed invocations are counted as `DeadLetterErrors` instead of arriving. The handler raises on unrecoverable failures rather than returning an error status code, so those failures appear in the Lambda `Errors` metric — alarm on it.

### Which challenges the sweep covers

The sweep reconciles approved, docker-based, non-remote challenges that have an evaluation cluster, excluding any that ended more than `EKS_AUTOSCALE_SWEEP_GRACE_PERIOD_DAYS` (default 30) ago. The grace period keeps a just-ended challenge in the sweep long enough for its nodegroup to be forced to zero. Past that, the host is free to delete the cluster or revoke the cross-account role, so sweeping it would fail on every scheduled run and bury genuine failures on live challenges.

### Challenges in a host's own AWS account

A challenge with `use_host_credentials` keeps its EKS cluster in the challenge host's AWS account, which the Lambda's own execution role cannot reach. Scaling for those challenges goes through an IAM role named `evalai-autoscale-crossaccount` in the host account, which the Lambda assumes.

`setup_eks_cluster()` provisions that role automatically during cluster setup. It requires `EKS_AUTOSCALE_LAMBDA_ROLE_ARN` to be set to the autoscale Lambda's execution role ARN — without it the role is skipped with a warning and autoscaling for that challenge will fail with `AccessDeniedException` on `eks:ListNodegroups`.

The challenge must also have `aws_account_id` set. If `use_host_credentials` is enabled without it, the Lambda logs a warning and falls back to its own account.

## Database

- Monitor PostgreSQL CPU, connections, and slow queries during large challenges.
- Index-heavy tables include submissions and leaderboard entries — avoid long-running migrations during active competitions.

## Cost awareness

Challenge hosts on EvalAI hosted plans may purchase additional workers; see [Pricing](../../01-getting-started/pricing.html).

## See also

- [Worker Setup](worker-setup.html)
- [Monitoring](../maintenance/monitoring.html)
