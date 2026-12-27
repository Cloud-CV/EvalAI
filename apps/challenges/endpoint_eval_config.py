"""Validation and normalization helpers for API-endpoint evaluation configs."""

import ipaddress
import math
import re

SUPPORTED_ENDPOINT_PROTOCOLS = ("openai_chat_completions",)

DEFAULT_ENDPOINT_EVAL_CONFIG = {
    "protocol": "openai_chat_completions",
    "concurrency": 4,
    "request_timeout_s": 60,
    "max_retries": 3,
    "max_tokens": 1024,
    "temperature": 0.0,
    "max_prompts": 500,
    "allowed_hosts": [],
    "require_api_key": False,
}

_INT_BOUNDS = {
    "concurrency": (1, 16),
    "request_timeout_s": (5, 180),
    "max_retries": (0, 5),
    "max_tokens": (1, 32768),
    "max_prompts": (1, 10000),
}

_FLOAT_BOUNDS = {
    "temperature": (0.0, 2.0),
}

_ALLOWED_KEYS = frozenset(DEFAULT_ENDPOINT_EVAL_CONFIG.keys())
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _is_ip_literal(value):
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _validate_hostname(host):
    if not 1 <= len(host) <= 253 or "." not in host:
        return False
    if _is_ip_literal(host):
        return False
    labels = host.split(".")
    return all(_HOST_LABEL.fullmatch(label) for label in labels)


def validate_allowed_host_pattern(pattern):
    """Validate and normalize an allowed_hosts entry (host or *.domain.tld)."""
    if (
        not isinstance(pattern, str)
        or not pattern.isascii()
        or not pattern.isprintable()
        or any(ch.isspace() for ch in pattern)
    ):
        raise ValueError("Invalid allowed_hosts entry: must be a domain name")
    normalized = pattern.lower()
    if (
        "://" in normalized
        or "/" in normalized
        or ":" in normalized
        or "\\" in normalized
    ):
        raise ValueError(
            "Invalid allowed_hosts entry {!r}: specify a hostname only".format(
                pattern
            )
        )
    if normalized.startswith("*."):
        suffix = normalized[2:]
        if "*" in suffix or not _validate_hostname(suffix):
            raise ValueError(
                "Invalid wildcard host pattern {!r}: use '*.domain.tld'".format(
                    pattern
                )
            )
        return normalized
    if "*" in normalized or not _validate_hostname(normalized):
        raise ValueError(
            "Invalid allowed_hosts entry {!r}: must be a domain name".format(
                pattern
            )
        )
    return normalized


def validate_endpoint_evaluation_mode(
    is_endpoint_evaluation,
    *,
    remote_evaluation=False,
    is_docker_based=False,
    is_static_dataset_code_upload=False,
):
    """Ensure endpoint evaluation is mutually exclusive with other modes."""
    if not is_endpoint_evaluation:
        return
    conflicts = []
    if remote_evaluation:
        conflicts.append("remote_evaluation")
    if is_docker_based:
        conflicts.append("is_docker_based")
    if is_static_dataset_code_upload:
        conflicts.append("is_static_dataset_code_upload")
    if conflicts:
        raise ValueError(
            "is_endpoint_evaluation cannot be enabled together with: {}".format(
                ", ".join(conflicts)
            )
        )


def validate_endpoint_eval_config(config, *, is_endpoint_evaluation=True):
    """Validate and normalize challenge endpoint_eval_config."""
    if not is_endpoint_evaluation:
        if config is None:
            return None
        if isinstance(config, dict) and not config:
            return None
        raise ValueError(
            "endpoint_eval_config can only be set when "
            "is_endpoint_evaluation is True"
        )

    if config is None:
        normalized = dict(DEFAULT_ENDPOINT_EVAL_CONFIG)
        normalized["allowed_hosts"] = []
        return normalized

    if not isinstance(config, dict):
        raise ValueError("endpoint_eval_config must be a mapping")

    unknown = sorted(str(key) for key in set(config.keys()) - _ALLOWED_KEYS)
    if unknown:
        raise ValueError(
            "Unknown endpoint_eval_config keys: {}".format(", ".join(unknown))
        )

    normalized = dict(DEFAULT_ENDPOINT_EVAL_CONFIG)
    normalized["allowed_hosts"] = []
    normalized.update(config)

    protocol = normalized["protocol"]
    if protocol not in SUPPORTED_ENDPOINT_PROTOCOLS:
        raise ValueError(
            "Unsupported endpoint_eval_config protocol {!r}; expected one of: {}".format(
                protocol, ", ".join(SUPPORTED_ENDPOINT_PROTOCOLS)
            )
        )

    for key, (low, high) in _INT_BOUNDS.items():
        value = normalized[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                "endpoint_eval_config.{} must be an integer".format(key)
            )
        if not low <= value <= high:
            raise ValueError(
                "endpoint_eval_config.{} must be between {} and {}".format(
                    key, low, high
                )
            )

    for key, (low, high) in _FLOAT_BOUNDS.items():
        value = normalized[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                "endpoint_eval_config.{} must be a number".format(key)
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(
                "endpoint_eval_config.{} must be finite".format(key)
            )
        if not low <= value <= high:
            raise ValueError(
                "endpoint_eval_config.{} must be between {} and {}".format(
                    key, low, high
                )
            )
        normalized[key] = float(value)

    require_api_key = normalized["require_api_key"]
    if not isinstance(require_api_key, bool):
        raise ValueError(
            "endpoint_eval_config.require_api_key must be a boolean"
        )

    allowed_hosts = normalized["allowed_hosts"]
    if not isinstance(allowed_hosts, list):
        raise ValueError("endpoint_eval_config.allowed_hosts must be a list")

    deduped = []
    seen = set()
    for entry in allowed_hosts:
        pattern = validate_allowed_host_pattern(entry)
        if pattern not in seen:
            seen.add(pattern)
            deduped.append(pattern)
    normalized["allowed_hosts"] = deduped

    return normalized
