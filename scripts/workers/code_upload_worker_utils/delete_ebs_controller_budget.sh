#!/bin/bash

# Delete the EBS CSI controller's PodDisruptionBudget, retrying a few times.
#
# The EBS driver's controller comes with a disruption budget that lets only one
# of its two copies stop at a time. On a one-node cluster the copy stopped first
# has nowhere to restart, so the budget never lets the second go: every
# scale-down waits out EKS's 15-minute drain limit with the GPU node still
# billed. Submissions use only the EFS volume, never EBS, so the budget
# protects nothing.
#
# install_dependencies.sh re-applies the driver, and with it the budget, on
# every worker start, so it runs this script each time. A budget that is
# already gone counts as deleted. If every attempt fails, this script exits
# non-zero so that the caller can report it; the caller still starts the
# worker.
#
# kubectl has no deadline of its own, so each attempt is capped: a request
# that never returns would otherwise hold up the worker's start indefinitely.
# A capped attempt counts as failed and is retried.

EBS_BUDGET_DELETE_ATTEMPTS="${EBS_BUDGET_DELETE_ATTEMPTS:-3}"
EBS_BUDGET_RETRY_DELAY="${EBS_BUDGET_RETRY_DELAY:-5}"
EBS_BUDGET_DELETE_TIMEOUT="${EBS_BUDGET_DELETE_TIMEOUT:-30}"

attempt=1
while true; do
  if timeout "$EBS_BUDGET_DELETE_TIMEOUT" \
      kubectl delete pdb ebs-csi-controller -n kube-system --ignore-not-found; then
    exit 0
  fi
  if [ "$attempt" -ge "$EBS_BUDGET_DELETE_ATTEMPTS" ]; then
    break
  fi
  attempt=$((attempt + 1))
  sleep "$EBS_BUDGET_RETRY_DELAY"
done

echo "### Could not delete the ebs-csi-controller disruption budget after ${EBS_BUDGET_DELETE_ATTEMPTS} attempts" >&2
exit 1
