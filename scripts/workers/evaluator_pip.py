"""Package source policy shared by evaluator setup and import-time pip."""

import configparser
import logging
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

EVALUATOR_PIP_CONFIG = Path("/etc/evalai/evaluator-pip.conf")
SYSTEM_PIP_CONFIG = Path("/etc/pip.conf")
_CONFIG_LIMIT = 64 * 1024
logger = logging.getLogger(__name__)


def _worker_has_custom_sources():
    if any(
        os.environ.get(name)
        for name in ("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS")
    ):
        return True
    config = os.environ.get("PIP_CONFIG_FILE")
    if config:
        return config != os.devnull

    # Detect possible source restrictions without reading private files.
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    return any(
        path.is_file()
        for path in (
            SYSTEM_PIP_CONFIG,
            Path(sys.prefix) / "pip.conf",
            Path.home() / ".pip/pip.conf",
            home / "pip/pip.conf",
            *(Path(d) / "pip/pip.conf" for d in dirs.split(os.pathsep) if d),
        )
    )


def _read_config(python, home):
    # Read as the evaluator user, never as the privileged coordinator.
    if not EVALUATOR_PIP_CONFIG.is_file():
        raise RuntimeError("Evaluator cannot read its pip configuration")
    result = subprocess.run(
        python
        + [
            "-I",
            "-S",
            "-c",
            "import sys; sys.stdout.buffer.write("
            f"open(sys.argv[1], 'rb').read({_CONFIG_LIMIT + 1}))",
            str(EVALUATOR_PIP_CONFIG),
        ],
        cwd=home,
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode or len(result.stdout) > _CONFIG_LIMIT:
        raise RuntimeError("Evaluator cannot read its pip configuration")
    return result.stdout


def _validate_source(source, allow_path=False):
    url = urlsplit(source)
    if (
        url.username is not None
        or url.query
        or url.fragment
        or any(c.isspace() for c in source)
    ):
        raise ValueError
    if url.scheme == "file" or (allow_path and not url.scheme):
        if url.netloc or not os.path.isabs(url.path):
            raise ValueError
    elif url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError


def _approved_sources(data):
    # Only opt in to named sources. Never forward arbitrary pip options or
    # include the original configuration in diagnostics.
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read_string(data.decode("utf-8"))
        if config.sections() != ["global"] or config.defaults():
            raise ValueError
        options = config["global"]
        if options.keys() - {"index-url", "find-links", "no-index"}:
            raise ValueError
        index = options.get("index-url", "")
        links = options.get("find-links", "").split()
        if index:
            _validate_source(index)
        for link in links:
            _validate_source(link, allow_path=True)
        offline = options.getboolean("no-index", fallback=False)
    except (configparser.Error, ValueError):
        raise RuntimeError("Invalid evaluator pip configuration") from None

    # find-links alone is additive in pip. Require an explicit index URL
    # before allowing any index lookup, including the default public index.
    sources = {}
    if links:
        sources["PIP_FIND_LINKS"] = " ".join(links)
    if index and not offline:
        sources["PIP_INDEX_URL"] = index
    else:
        sources["PIP_NO_INDEX"] = "1"
    return sources


def evaluator_pip_sources(python, home):
    # A custom PIP_CONFIG_FILE is merged with global and site settings.
    # The null device is pip's switch for disabling all config file loading.
    settings = {"PIP_CONFIG_FILE": os.devnull}
    if EVALUATOR_PIP_CONFIG.exists() or EVALUATOR_PIP_CONFIG.is_symlink():
        settings.update(_approved_sources(_read_config(python, home)))
    elif _worker_has_custom_sources():
        settings["PIP_NO_INDEX"] = "1"
        logger.warning(
            "Evaluator package indexes disabled. Configure a separate "
            "credential-free evaluator pip.conf for challenge dependencies."
        )
    no_index = os.environ.get("PIP_NO_INDEX", "").strip().lower()
    if no_index not in ("", "0", "false", "no", "off", "n", "f"):
        settings.pop("PIP_INDEX_URL", None)
        settings["PIP_NO_INDEX"] = "1"
    return settings
