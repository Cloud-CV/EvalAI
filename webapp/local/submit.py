"""Login and upload one file through EvalAI's packaged CLI, inside Docker."""

import os
import sys
from pathlib import Path

import click

# The host and temporary home are fixed before the CLI module reads them.
os.environ["EVALAI_API_URL"] = "http://django:8000/internal/cli"


def main():
    from evalai.challenges import Challenge, submit
    from evalai.login import login
    from evalai.utils.config import AUTH_TOKEN_PATH

    os.umask(0o077)
    challenge_id, phase_id, extension = sys.argv[1:]
    if extension not in ("json", "txt", "csv"):
        raise SystemExit("Choose a JSON, CSV or text file.")
    sample = Path("/input") / ("predictions." + extension)
    if not sample.is_file() or not 0 < sample.stat().st_size <= 65536:
        raise SystemExit("The local scorer accepts one file up to 64 KiB.")
    try:
        login.main(args=[], prog_name="evalai login", standalone_mode=False)
        submit.main(
            args=["--file", str(sample), "--private"],
            obj=Challenge(challenge=int(challenge_id), phase=int(phase_id)),
            prog_name="evalai challenge phase submit",
            standalone_mode=False,
        )
        click.echo(
            "Check the new entry in My submissions on this local challenge."
        )
    except click.Abort as exc:
        raise SystemExit("Submission cancelled.") from exc
    finally:
        Path(AUTH_TOKEN_PATH).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
