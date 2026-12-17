"""Validate the Django runtime only. Image builds and workers need no value."""

import os
import sys


def main():
    shared = os.environ.get("LAMBDA_AUTH_TOKEN", "")
    recovery = os.environ.get("WORKER_RECOVERY_AUTH_TOKEN", "")
    if (
        not shared.strip()
        or not recovery
        or not recovery.isascii()
        or not recovery.isprintable()
        or any(char.isspace() for char in recovery)
        or recovery == shared.strip()
    ):
        sys.exit("Configure a separate worker recovery identity for Django.")


if __name__ == "__main__":
    main()
