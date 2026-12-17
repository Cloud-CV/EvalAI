"""Update the existing cleanup function without changing runtime settings."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile, ZipInfo

# Return only readiness for private settings. Keep provider output, including
# failed commands, out of release logs.
CONFIG = """{
    arn:FunctionArn, handler:Handler, state:State, update:LastUpdateStatus,
    revision:RevisionId, digest:CodeSha256, timeout:Timeout, modified:LastModified,
    stage:Environment.Variables.ENVIRONMENT,
    target:Environment.Variables.CHALLENGE_CLEANUP_LAMBDA_ARN,
    ready:!( !(Environment.Variables.LAMBDA_AUTH_TOKEN) ||
             !(Environment.Variables.EVENTBRIDGE_SCHEDULER_ROLE_ARN) ||
             !(Environment.Variables.EVALAI_API_SERVER) )
}"""


def package():
    # Fixed ZIP metadata makes identical source a no-op on the next release.
    content = io.BytesIO()
    source = Path(__file__).with_name("challenge_cleanup_lambda.py")
    with ZipFile(content, "w") as archive:
        archive.writestr(ZipInfo(source.name), source.read_bytes())
    return content.getvalue()


def digest(content):
    return base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")


def aws(region, *args):
    result = subprocess.run(
        [
            "aws",
            "--region",
            region,
            "--no-cli-pager",
            "--output",
            "json",
            *args,
        ],
        capture_output=True,
        check=True,
        timeout=360,
    )
    return json.loads(result.stdout) if result.stdout.strip() else None


def deploy(stage, region, account, *, dry_run):
    if stage not in {"staging", "production"} or not account or not region:
        raise RuntimeError("Invalid release target.")
    arn = f"arn:aws:lambda:{region}:{account}:function:evalai-{stage}-challenge-cleanup"

    def configuration():
        config = aws(
            region,
            "lambda",
            "get-function-configuration",
            "--function-name",
            arn,
            "--query",
            CONFIG,
        )
        if (
            config["arn"] != arn
            or config["stage"] != stage
            or config["target"] != arn
            or config["ready"] is not True
            or config["handler"] != "challenge_cleanup_lambda.handler"
            or config["state"] != "Active"
            or config["update"] != "Successful"
            or not config["revision"]
            or not 0 < config["timeout"] <= 900
        ):
            raise RuntimeError("Cleanup configuration is not ready.")
        return config

    def check_schedules():
        # AWS CLI automatically follows ListSchedules pages. An alias or
        # numbered version would still point at the previous handler.
        targets = aws(
            region,
            "scheduler",
            "list-schedules",
            "--name-prefix",
            f"evalai-cleanup-challenge-{stage}-",
            "--query",
            "Schedules[*].{target:Target.Arn}",
        )
        if not isinstance(targets, list) or any(
            target != {"target": arn} for target in targets
        ):
            raise RuntimeError("Check scheduled cleanup targets.")

    current = configuration()
    check_schedules()
    if dry_run:
        print("Cleanup deployment preflight passed. No changes made.")
        return

    content = package()
    expected = digest(content)
    revision = current["revision"]
    if current["digest"] != expected:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cleanup.zip"
            path.write_bytes(content)
            revision = aws(
                region,
                "lambda",
                "update-function-code",
                "--function-name",
                arn,
                "--revision-id",
                revision,
                "--zip-file",
                f"fileb://{path}",
                "--query",
                "RevisionId",
            )
        aws(
            region,
            "lambda",
            "wait",
            "function-updated",
            "--function-name",
            arn,
        )
        updated = configuration()
        if updated["digest"] != expected or updated["revision"] != revision:
            raise RuntimeError("Cleanup update could not be confirmed.")
        # The previous handler could have started just before the update.
        drain = current["timeout"]
    else:
        # A release interrupted while draining must not bypass the wait.
        modified = datetime.strptime(
            current["modified"], "%Y-%m-%dT%H:%M:%S.%f%z"
        )
        drain = max(0, modified.timestamp() + current["timeout"] - time.time())
    if drain:
        print("Waiting for earlier cleanup invocations to finish.", flush=True)
        time.sleep(drain)
    final = configuration()
    if final["digest"] != expected or final["revision"] != revision:
        raise RuntimeError("Cleanup changed during deployment.")
    check_schedules()
    print("Cleanup handler and schedule targets verified.")


def main():
    try:
        mode = os.environ["DRY_RUN_DEPLOYMENT"]
        if mode not in {"true", "false"}:
            raise ValueError
        deploy(
            os.environ["DEPLOYMENT_BRANCH_NAME"],
            os.environ["AWS_REGION"],
            os.environ["AWS_ACCOUNT_ID"],
            dry_run=mode == "true",
        )
    except Exception:
        sys.exit(
            "Cleanup deployment stopped. Check the function, schedule targets and release permissions."
        )


if __name__ == "__main__":
    main()
