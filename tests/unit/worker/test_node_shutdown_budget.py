"""The code-upload worker bootstrap must not leave a drain-blocking budget.

The EBS CSI driver's controller ships a PodDisruptionBudget allowing one of
its two replicas to be unavailable. On a one-node cluster the evicted replica
cannot reschedule, so the budget blocks the second eviction and every
scale-down waits out EKS's 15-minute drain limit with the GPU node billed.
install_dependencies.sh re-applies the driver on every worker start, so it has
to delete the budget after each apply.
"""

from pathlib import Path

INSTALL_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "workers"
    / "code_upload_worker_utils"
    / "install_dependencies.sh"
)

DELETE_BUDGET = (
    "kubectl delete pdb ebs-csi-controller -n kube-system --ignore-not-found"
)


def commands():
    return [
        line.strip()
        for line in INSTALL_SCRIPT.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_ebs_controller_budget_is_deleted_after_the_driver_is_applied():
    lines = commands()
    applies = [
        i
        for i, line in enumerate(lines)
        if line.startswith("kubectl apply") and "aws-ebs-csi-driver" in line
    ]
    deletes = [i for i, line in enumerate(lines) if line == DELETE_BUDGET]

    assert applies, "install_dependencies.sh no longer applies the EBS driver"
    assert deletes, "install_dependencies.sh must delete the EBS budget"
    assert max(deletes) > max(applies), (
        "the budget must be deleted after the last apply, which recreates it"
    )
