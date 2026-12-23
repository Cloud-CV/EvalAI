"""Host-only startup reader. Install separately. Never ship this in an image."""

import json
import logging
import os
import re
import resource
import stat
import sys
from pathlib import Path

from .runtime import (
    PROCESSES,
    REGION,
    IsolationError,
    validate_values,
)

CONFIG = Path("/etc/evalai/reader.json")
BASE = Path("/run/evalai")
ROLES = {
    "web": "evalai-staging-web-reader",
    "migrate": "evalai-staging-runtime-migrate-reader",
}


def check_spec(spec):
    if set(spec) != {
        "account",
        "environment",
        "process",
        "stack",
        "database_host",
        "secrets",
    }:
        raise IsolationError("Unexpected host configuration.")
    account = spec["account"]
    env = spec["environment"]
    job = spec["process"]
    stack = spec["stack"]
    if (
        not re.fullmatch(r"[0-9]{12}", account)
        or env != "staging"
        or job not in PROCESSES
        or stack != "runtime"
        or set(spec["secrets"]) != set(PROCESSES[job])
    ):
        raise IsolationError("Incorrect identity or record set.")
    prefix = (
        f"arn:aws:secretsmanager:{REGION}:{account}:secret:"
        f"evalai/{env}/{stack}/"
    )
    for name, arn in spec["secrets"].items():
        if not re.fullmatch(
            re.escape(prefix + name) + r"-[A-Za-z0-9]{6}", arn
        ):
            raise IsolationError("Unexpected secret reference.")
    return ROLES[job]


def read_current(spec, session):
    """Read only current versions after confirming the EC2 workload identity."""
    role = check_spec(spec)
    credentials = session.get_credentials()
    if not credentials or credentials.method != "iam-role":
        raise IsolationError("An EC2 instance profile is required.")
    caller = session.client("sts", region_name=REGION).get_caller_identity()
    account = spec["account"]
    expected = f"arn:aws:sts::{account}:assumed-role/{role}/"
    if caller["Account"] != account or not re.fullmatch(
        re.escape(expected) + r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", caller["Arn"]
    ):
        raise IsolationError("Unexpected AWS identity.")
    client = session.client("secretsmanager", region_name=REGION)
    values = {}
    for name, arn in spec["secrets"].items():
        response = client.get_secret_value(
            SecretId=arn, VersionStage="AWSCURRENT"
        )
        if (
            response["ARN"] != arn
            or "AWSCURRENT" not in response["VersionStages"]
        ):
            raise IsolationError("Unexpected secret version.")
        values[name] = response["SecretString"]
    validate_values(spec["process"], spec["database_host"], values)
    return values


def check_host(env):
    # /run/evalai is a dedicated tmpfs with one setgid subdirectory for
    # the reader and the mapped, read-only group of this service.
    if os.geteuid() == 0 or BASE.resolve(strict=True) != BASE:
        raise IsolationError("Refusing a privileged or indirect reader.")
    parent = BASE / env
    mounted = False
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        fields = before.split()
        # A second filesystem here can shadow the verified memory mount.
        if fields[4] == str(parent) or fields[4].startswith(f"{parent}/"):
            raise IsolationError("Unexpected nested runtime mount.")
        if fields[4] == str(BASE):
            mounted = after.split()[0] == "tmpfs" and {
                "nodev",
                "nosuid",
                "noexec",
            }.issubset(fields[5].split(","))
    if not mounted or len(Path("/proc/swaps").read_text().splitlines()) > 1:
        raise IsolationError(
            "A dedicated memory mount without swap is required."
        )
    info = parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o2750
    ):
        raise IsolationError("Unsafe service directory.")
    return parent


def publish(parent, spec, values):
    """Single-use mount. A partial set never gets a valid identity marker."""
    job = spec["process"]
    if set(values) != set(PROCESSES[job]):
        raise IsolationError("Incorrect handoff.")
    destination = parent / job
    destination.mkdir(mode=0o700, exist_ok=False)
    group = parent.stat().st_gid
    if destination.stat().st_gid != group:
        raise IsolationError("Incorrect service group.")
    files = dict(values, identity=f"{spec['environment']}/{job}")
    for name, value in files.items():
        with (destination / name).open("xb") as file:
            if os.fstat(file.fileno()).st_gid != group:
                raise IsolationError("Incorrect runtime group.")
            file.write(value.encode("utf-8"))
            file.flush()
            os.fchmod(file.fileno(), 0o440)
    destination.chmod(0o2750)


def run():
    if len(sys.argv) != 1 or any(
        key.startswith(("AWS_", "BOTO_", "EKS_AWS_"))
        or key.lower().endswith("_proxy")
        for key in os.environ
    ):
        raise IsolationError("Unexpected input to the host reader.")
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    logging.disable(logging.CRITICAL)
    for path in (CONFIG.parent, CONFIG):
        info = path.lstat()
        if info.st_uid or stat.S_ISLNK(info.st_mode) or info.st_mode & 0o022:
            raise IsolationError("Reader configuration is not protected.")
    spec = json.loads(CONFIG.read_text(encoding="utf-8"))
    check_spec(spec)
    parent = check_host(spec["environment"])
    if (parent / spec["process"]).exists():
        raise IsolationError("An empty, fresh mount is required.")
    os.environ.update(
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_CONFIG_FILE=os.devnull,
        BOTO_CONFIG=os.devnull,
        AWS_EC2_METADATA_V1_DISABLED="true",
        AWS_STS_REGIONAL_ENDPOINTS="regional",
    )
    import boto3

    publish(parent, spec, read_current(spec, boto3.Session()))


if __name__ == "__main__":
    try:
        run()
    except Exception:
        # Provider errors, malformed JSON and paths can contain sensitive data.
        sys.exit("Runtime preparation failed. Keep the service stopped.")
