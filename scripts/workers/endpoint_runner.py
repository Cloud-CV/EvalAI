"""Two-stage OpenAI-compatible HTTPS endpoint rollout runner."""

import contextvars
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, wait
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
_READ_CHUNK_BYTES = 8 * 1024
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
    seen_ids = set()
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
            if isinstance(prompt_id, bool) or not isinstance(
                prompt_id, (str, int)
            ):
                raise ValueError(
                    "Manifest line {} has invalid prompt id".format(line_num)
                )
            if prompt_id in seen_ids:
                raise ValueError(
                    "Duplicate prompt id {!r} on manifest line {}".format(
                        prompt_id, line_num
                    )
                )
            seen_ids.add(prompt_id)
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


def _set_response_socket_timeout(response, timeout_s):
    conn = getattr(response, "_connection", None)
    sock = getattr(conn, "sock", None)
    if sock is not None and callable(getattr(sock, "settimeout", None)):
        try:
            sock.settimeout(max(0.001, float(timeout_s)))
        except OSError:
            pass


def _read_bounded_response(response, deadline, request_timeout_s):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("execution time limit exceeded")
    chunks = bytearray()
    fp = getattr(response, "_fp", None)
    headers = getattr(response, "headers", None)
    content_encoding = (
        headers.get("Content-Encoding", "identity") if headers else "identity"
    )
    content_encoding = str(content_encoding).strip().lower()
    use_read1 = (
        fp is not None
        and callable(getattr(fp, "read1", None))
        and not getattr(response, "chunked", False)
        and content_encoding == "identity"
    )
    if use_read1:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("execution time limit exceeded")
            _set_response_socket_timeout(
                response, min(float(request_timeout_s), remaining)
            )
            chunk = fp.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("execution time limit exceeded")
            chunks.extend(chunk)
            if len(chunks) > _MAX_RESPONSE_BYTES:
                raise ValueError("Endpoint response exceeded size limit")
        return bytes(chunks)

    _set_response_socket_timeout(
        response, min(float(request_timeout_s), remaining)
    )
    for chunk in response.stream(_READ_CHUNK_BYTES, decode_content=True):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("execution time limit exceeded")
        chunks.extend(chunk)
        if len(chunks) > _MAX_RESPONSE_BYTES:
            raise ValueError("Endpoint response exceeded size limit")
        _set_response_socket_timeout(
            response, min(float(request_timeout_s), remaining)
        )
    return bytes(chunks)


def _strip_api_key(value, api_key):
    if not api_key:
        return value
    if isinstance(value, str):
        return value.replace(api_key, _REDACTED) if api_key in value else value
    if isinstance(value, list):
        return [_strip_api_key(item, api_key) for item in value]
    if isinstance(value, dict):
        return {
            _strip_api_key(k, api_key): _strip_api_key(v, api_key)
            for k, v in value.items()
        }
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
                        raw_data = _read_bounded_response(
                            response, deadline, request_timeout_s
                        )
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
                    raw_content = message.get("content", "")
                    if raw_content is None:
                        raw_content = ""
                    if not isinstance(raw_content, str):
                        raise ValueError(
                            "Endpoint message content must be a string"
                        )
                    content = _strip_api_key(raw_content, api_key)
                    raw_finish = choices[0].get("finish_reason")
                    if raw_finish is not None and not isinstance(
                        raw_finish, str
                    ):
                        raise ValueError(
                            "Endpoint finish_reason must be a string"
                        )
                    finish_reason = _strip_api_key(raw_finish, api_key)
                    usage = payload.get("usage")
                    if usage is None:
                        usage = {}
                    if not isinstance(usage, dict):
                        raise ValueError("Invalid usage in endpoint response")
                    prompt_tokens = int(usage.get("prompt_tokens") or 0)
                    completion_tokens = int(
                        usage.get("completion_tokens") or 0
                    )
                except (
                    ValueError,
                    TypeError,
                    OverflowError,
                    RecursionError,
                ) as exc:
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


def _resolve_target_with_deadline(endpoint_url, allowed_hosts, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("execution time limit exceeded")
    executor = ThreadPoolExecutor(max_workers=1)
    pending = set()
    try:
        future = executor.submit(
            resolve_endpoint_target,
            endpoint_url,
            allowed_hosts=allowed_hosts,
        )
        done, pending = wait([future], timeout=remaining)
        if not done:
            future.cancel()
            raise TimeoutError("execution time limit exceeded")
        return future.result()
    finally:
        executor.shutdown(wait=not pending)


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
    target = _resolve_target_with_deadline(
        endpoint_url,
        config.get("allowed_hosts"),
        deadline,
    )
    prompts = load_prompt_manifest(manifest_path, config["max_prompts"])
    redact = redactor_for_api_key(api_key)

    headers = {
        "Host": target.host,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    results = [None] * len(prompts)
    workers = max(1, min(int(config["concurrency"]), len(prompts)))

    executor = ThreadPoolExecutor(max_workers=workers)
    pending = set()
    try:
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
        done, pending = wait(
            futures.keys(), timeout=max(0.0, deadline - time.monotonic())
        )
        for future in done:
            idx = futures[future]
            results[idx] = future.result()
        for future in pending:
            future.cancel()
            idx = futures[future]
            results[idx] = {
                "id": prompts[idx]["id"],
                "ok": False,
                "output": None,
                "finish_reason": None,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "latency_ms": round((time.monotonic() - started) * 1000.0, 2),
                "error": "execution time limit exceeded",
            }
    finally:
        executor.shutdown(wait=not pending)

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
