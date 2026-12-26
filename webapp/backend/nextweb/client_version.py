"""Interpret EvalAI's optional minimum or pinned CLI requirement."""

from functools import lru_cache
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet


@lru_cache(maxsize=1)
def installed_version():
    # Read the exact same pin the CLI image installs.
    pin = Path("/opt/cli-package.txt").read_text().split()[0]
    if not pin.startswith("evalai=="):
        raise RuntimeError("Expected a pinned EvalAI CLI wheel.")
    return pin.removeprefix("evalai==")


def accepts_local_client(challenge):
    requirement = (challenge.cli_version or "").strip()
    if not requirement:
        return True
    if requirement[0].isdigit():
        requirement = ">=" + requirement
    try:
        return SpecifierSet(requirement).contains(installed_version())
    except InvalidSpecifier:
        return False
