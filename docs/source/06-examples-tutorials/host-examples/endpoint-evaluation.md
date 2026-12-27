# Hosting an API-Endpoint Evaluation Challenge

This example shows a minimal OpenAI-compatible QA benchmark using EvalAI's two-stage endpoint evaluation mode.

## 1. `challenge_config.yaml`

The snippet below shows only the endpoint-specific keys to merge into a complete `challenge_config.yaml` (alongside your normal `description`, `start_date`, `end_date`, `leaderboard`, `challenge_phases`, etc.).

```yaml
title: Hosted Model QA Benchmark
is_endpoint_evaluation: true
endpoint_eval_config:
  protocol: openai_chat_completions
  concurrency: 4
  request_timeout_s: 60
  max_retries: 3
  max_tokens: 128
  temperature: 0.0
  max_prompts: 200
  allowed_hosts: []
  require_api_key: false
```

## 2. `test_annotation.jsonl`

Each line must provide an optional unique `id` (do not collide with 1-based fallback IDs `"1"`, `"2"`, ...) and either `messages` (filtered to `role`, `content`, `name`) or a string `prompt`. All other fields (such as `reference`) remain private and are never sent to participant endpoints.

```json
{"id": "q-001", "messages": [{"role": "user", "content": "Capital of Ukraine?"}], "reference": "Kyiv"}
{"id": "q-002", "prompt": "What is 2 + 2?", "reference": "4"}
```

## 3. `evaluation_script/main.py`

```python
import json


def evaluate(test_annotation_file, user_submission_file, phase_codename, **kwargs):
    refs = {}
    with open(test_annotation_file, "r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                prompt_id = row.get("id", str(len(refs) + 1))
                if prompt_id in refs:
                    raise ValueError(f"Duplicate prompt id: {prompt_id}")
                refs[prompt_id] = row["reference"].strip().lower()

    correct = 0
    total = len(refs)
    with open(user_submission_file, "r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            pred = json.loads(line)
            if pred["ok"] and (pred["output"] or "").strip().lower() == refs.get(pred["id"]):
                correct += 1

    telemetry = (kwargs.get("submission_metadata") or {}).get("endpoint_eval") or {}
    return {
        "result": [
            {
                "test_split": {
                    "Accuracy": correct / total if total else 0.0,
                    "Latency p50 (ms)": telemetry.get("latency_ms_p50", 0.0),
                }
            }
        ],
        "submission_result": f"Evaluated {total} prompts ({telemetry.get('failed_requests', 0)} failed).",
    }
```
