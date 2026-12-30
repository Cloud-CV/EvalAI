# API-Endpoint Evaluation

API-endpoint evaluation lets EvalAI benchmark hosted LLM/VLM models exposed behind an OpenAI-compatible HTTPS endpoint without publishing hidden test prompts as a downloadable dataset or requiring Docker image uploads. Because prompts are sent to the submitted endpoint at inference time, the endpoint operator can read the prompts received during evaluation (while ground-truth `reference` fields stay inside EvalAI).

## How it works

1. **Stage 1 (Worker Coordinator):** `scripts/workers/endpoint_runner.py` reads the phase's JSONL prompt manifest, strips all ground-truth fields (such as `reference`, `answer`, or `gold`), and sends concurrent `/chat/completions` requests to the participant's endpoint over IP-pinned HTTPS connections with bounded retries, timeouts, and API-key redaction.
2. **Stage 2 (Credential-Free Scorer):** EvalAI invokes the host's existing `evaluate()` script inside the `uid=65534` sandboxed subprocess using the generated `predictions.jsonl` file and attaches aggregate rollout telemetry under `submission_metadata["endpoint_eval"]`.

Participant API keys are never passed into `evaluate()`, `submission_metadata`, or log artifacts.

## Configuration

Enable endpoint evaluation in `challenge_config.yaml`. This mode is mutually exclusive with `remote_evaluation`, `is_docker_based`, and `is_static_dataset_code_upload`.

```yaml
is_endpoint_evaluation: true
endpoint_eval_config:
  protocol: openai_chat_completions
  concurrency: 4
  request_timeout_s: 60
  max_retries: 3
  max_tokens: 1024
  temperature: 0.0
  max_prompts: 500
  allowed_hosts: []
  require_api_key: false
```

### Parameter bounds

| Key | Type | Default | Allowed range |
| --- | --- | --- | --- |
| `protocol` | `str` | `openai_chat_completions` | `openai_chat_completions` |
| `concurrency` | `int` | `4` | `1`–`16` |
| `request_timeout_s` | `int` | `60` | `5`–`180` |
| `max_retries` | `int` | `3` | `0`–`5` |
| `max_tokens` | `int` | `1024` | `1`–`32768` |
| `temperature` | `float` | `0.0` | `0.0`–`2.0` |
| `max_prompts` | `int` | `500` | `1`–`10000` |
| `allowed_hosts` | `list[str]` | `[]` | Exact hostnames or `*.domain.tld` |
| `require_api_key` | `bool` | `false` | `true` / `false` |

## Security model

- **SSRF protection:** Endpoints must use HTTPS on port `443` with no credentials, query strings, fragments, or IP literals. Every DNS answer is verified to be globally routable and public, and requests pin the resolved IP with TLS hostname verification (`redirect=False`).
- **Ephemeral credentials:** Optional participant `api_key` values are stored encrypted at rest in `SubmissionEndpointCredential` (AWS KMS when `ENDPOINT_EVAL_KMS_KEY_ID` is set, or stdlib Encrypt-then-MAC using `ENDPOINT_EVAL_ENCRYPTION_KEY` / `SECRET_KEY`), masked with `WorkerLogRedactor`, and purged immediately upon terminal submission state (`FINISHED`, `FAILED`, `CANCELLED`, or `ARCHIVED`).
