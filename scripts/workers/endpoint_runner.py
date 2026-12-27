"""Two-stage OpenAI-compatible HTTPS endpoint rollout runner."""

import contextvars
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing

import urllib3
from jobs.endpoint_credentials import redactor_for_api_key
from jobs.endpoint_safety import (
    open_pinned_https_pool,
    resolve_endpoint_target,
)

ALLOWED_MESSAGE_KEYS = frozenset(("role", "content", "name"))
_RETRYABLE_STATUS_CODES = frozenset((429, 500, 502, 503, 504))
_MAX_BACKOFF_SECONDS = 30.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_REDACTED = "[REDACTED]"


def _sanitize_messages(record, index):
    if "messages" in record:
        raw_messages = record["messages"]
        if not isinstance(raw_messages, list) or not raw_messages:
            raise ValueError(
                "Manifest record {} 'messages' must be a non-empty list".format(
                    index
                )
            )
        messages = []
        for msg in raw_messages:
            if not isinstance(msg, dict) or "role" not in msg:
                raise ValueError(
                    "Manifest record {} contains an invalid message".format(
                        index
                    )
                )
            if "content" not in msg:
                raise ValueError(
                    "Manifest record {} message is missing 'content'".format(
                        index
                    )
                )
            messages.append(
                {k: v for k, v in msg.items() if k in ALLOWED_MESSAGE_KEYS}
            )
        return messages
    if "prompt" in record and isinstance(record["prompt"], str):
        return [{"role": "user", "content": record["prompt"]}]
    raise ValueError(
        "Manifest record {} must include 'messages' or string 'prompt'".format(
            index
        )
    )


def load_prompt_manifest(manifest_path, max_prompts):
    """Load JSONL prompts while stripping all ground-truth/reference fields."""
    if max_prompts < 1:
        raise ValueError("max_prompts must be at least 1")
    prompts = []
    with open(manifest_path, "r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError(
                    "Invalid JSON on manifest line {}".format(line_num)
                ) from exc
            if not isinstance(record, dict):
                raise ValueError(
                    "Manifest line {} must be a JSON object".format(line_num)
                )
            if len(prompts) >= max_prompts:
                raise ValueError(
                    "Prompt manifest exceeds max_prompts ({})".format(
                        max_prompts
                    )
                )
            prompt_id = record.get("id", str(len(prompts) + 1))
            messages = _sanitize_messages(record, line_num)
            prompts.append({"id": prompt_id, "messages": messages})
    if not prompts:
        raise ValueError("Prompt manifest is empty")
    return prompts


def _parse_retry_after(headers, fallback):
    if not headers:
        return fallback
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is None:
        return fallback
    try:
        delay = float(str(value).strip())
    except ValueError:
        return fallback
    if not math.isfinite(delay) or delay < 0:
        return fallback
    return delay


def _percentile(sorted_values, pct):
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    idx = int(math.ceil(rank))
    return round(sorted_values[min(idx, len(sorted_values) - 1)], 2)


def _read_bounded_response(response, deadline):
    chunks = bytearray()
    for chunk in response.stream(_READ_CHUNK_BYTES, decode_content=True):
        if time.monotonic() > deadline:
            raise TimeoutError("execution time limit exceeded")
        chunks.extend(chunk)
        if len(chunks) > _MAX_RESPONSE_BYTES:
            raise ValueError("Endpoint response exceeded size limit")
    return bytes(chunks)


def _strip_api_key(value, api_key):
    if api_key and isinstance(value, str) and api_key in value:
        return value.replace(api_key, _REDACTED)
    return value


def _execute_prompt(
    prompt,
    target,
    model,
    config,
    headers,
    deadline,
    verify_owner,
    redact,
    api_key,
    sleep_fn,
):
    body = json.dumps(
        {
            "model": model,
            "messages": prompt["messages"],
            "max_tokens": config["max_tokens"],
            "temperature": config["temperature"],
        }
    ).encode("utf-8")
    max_retries = config["max_retries"]
    request_timeout_s = config["request_timeout_s"]
    last_error = "request failed"
    start = time.monotonic()

    for attempt in range(max_retries + 1):
        if verify_owner is not None:
            verify_owner()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_error = "execution time limit exceeded"
            break
        timeout = urllib3.Timeout(
            connect=min(10.0, remaining),
            read=min(float(request_timeout_s), remaining),
        )
        try:
            with open_pinned_https_pool(target) as pool:
                response = pool.urlopen(
                    "POST",
                    target.path,
                    body=body,
                    headers=headers,
                    timeout=timeout,
                    retries=False,
                    redirect=False,
                    preload_content=False,
                )
                with closing(response):
                    status = response.status
                    resp_headers = response.headers
                    if 200 <= status < 300:
                        raw_data = _read_bounded_response(response, deadline)
                    else:
                        raw_data = b""
            if 200 <= status < 300:
                try:
                    payload = json.loads(raw_data.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError(
                            "Endpoint response must be a JSON object"
                        )
                    choices = payload.get("choices")
                    if (
                        not isinstance(choices, list)
                        or not choices
                        or not isinstance(choices[0], dict)
                    ):
                        raise ValueError(
                            "Missing choices in endpoint response"
                        )
                    message = choices[0].get("message")
                    if message is None:
                        message = {}
                    if not isinstance(message, dict):
                        raise ValueError(
                            "Invalid message in endpoint response"
                        )
                    content = _strip_api_key(
                        message.get("content", ""), api_key
                    )
                    finish_reason = _strip_api_key(
                        choices[0].get("finish_reason"), api_key
                    )
                    usage = payload.get("usage")
                    if usage is None:
                        usage = {}
                    if not isinstance(usage, dict):
                        raise ValueError("Invalid usage in endpoint response")
                    prompt_tokens = int(usage.get("prompt_tokens") or 0)
                    completion_tokens = int(
                        usage.get("completion_tokens") or 0
                    )
                except (ValueError, TypeError) as exc:
                    last_error = redact(
                        "{}: {}".format(type(exc).__name__, str(exc))
                    )[:240]
                    break
                latency_ms = round((time.monotonic() - start) * 1000.0, 2)
                return {
                    "id": prompt["id"],
                    "ok": True,
                    "output": content,
                    "finish_reason": finish_reason,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "latency_ms": latency_ms,
                    "error": None,
                }
            if status in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                last_error = "HTTP {} from endpoint".format(status)
                delay = min(
                    _parse_retry_after(
                        resp_headers, min(2**attempt, _MAX_BACKOFF_SECONDS)
                    ),
                    _MAX_BACKOFF_SECONDS,
                    max(0.0, deadline - time.monotonic()),
                )
                if delay > 0:
                    sleep_fn(delay)
                continue
            last_error = "HTTP {} from endpoint".format(status)
            break
        except TimeoutError as exc:
            last_error = redact("{}: {}".format(type(exc).__name__, str(exc)))[
                :240
            ]
            break
        except (urllib3.exceptions.HTTPError, OSError, ValueError) as exc:
            last_error = redact("{}: {}".format(type(exc).__name__, str(exc)))[
                :240
            ]
            if isinstance(exc, ValueError):
                break
            if attempt < max_retries:
                delay = min(
                    float(2**attempt),
                    _MAX_BACKOFF_SECONDS,
                    max(0.0, deadline - time.monotonic()),
                )
                if delay > 0:
                    sleep_fn(delay)
                continue
            break

    latency_ms = round((time.monotonic() - start) * 1000.0, 2)
    return {
        "id": prompt["id"],
        "ok": False,
        "output": None,
        "finish_reason": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "latency_ms": latency_ms,
        "error": redact(last_error),
    }


def run_endpoint_rollout(
    endpoint_url,
    model,
    manifest_path,
    output_path,
    config,
    *,
    api_key=None,
    execution_time_limit=300,
    verify_owner=None,
    sleep_fn=time.sleep,
):
    """Run Stage-1 rollout against an OpenAI-compatible HTTPS endpoint."""
    started = time.monotonic()
    deadline = started + max(1.0, float(execution_time_limit))
    target = resolve_endpoint_target(
        endpoint_url,
        allowed_hosts=config.get("allowed_hosts"),
    )
    prompts = load_prompt_manifest(manifest_path, config["max_prompts"])
    redact = redactor_for_api_key(api_key)

    headers = {
        "Host": target.host,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    results = [None] * len(prompts)
    workers = max(1, min(int(config["concurrency"]), len(prompts)))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}
        for idx, prompt in enumerate(prompts):
            ctx = contextvars.copy_context()
            futures[
                executor.submit(
                    ctx.run,
                    _execute_prompt,
                    prompt,
                    target,
                    model,
                    config,
                    headers,
                    deadline,
                    verify_owner,
                    redact,
                    api_key,
                    sleep_fn,
                )
            ] = idx
        for future in as_completed(futures):
            idx = futures[future]
            results[idx] = future.result()

    with open(output_path, "w", encoding="utf-8") as handle:
        for row in results:
            handle.write(json.dumps(row) + "\n")

    latencies = sorted(row["latency_ms"] for row in results if row["ok"])
    succeeded = sum(1 for row in results if row["ok"])
    failed = len(results) - succeeded
    prompt_tokens = sum(row["prompt_tokens"] for row in results)
    completion_tokens = sum(row["completion_tokens"] for row in results)
    return {
        "protocol": config["protocol"],
        "model": model,
        "total_requests": len(results),
        "succeeded_requests": succeeded,
        "failed_requests": failed,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "latency_ms_p50": _percentile(latencies, 50),
        "latency_ms_p95": _percentile(latencies, 95),
        "total_duration_s": round(time.monotonic() - started, 3),
    }
