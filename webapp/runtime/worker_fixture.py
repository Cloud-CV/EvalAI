"""Keep original worker mocks from replacing Python's own mock name lookup."""

import importlib
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def worker_imports(monkeypatch, request):
    # Python 3.12 resolves patch('module.name') with importlib.import_module.
    # EvalAI patches that same function through the worker module. Give each
    # worker its own reference so later patches still reach the real module.
    if request.path.stem == "test_submission_worker":
        from scripts.workers import submission_worker as worker
    elif request.path.stem == "test_remote_submission_worker":
        from scripts.workers import remote_submission_worker as worker
    else:
        return
    if not hasattr(worker, "importlib"):
        # Current workers delegate imports to their isolated evaluator.
        return
    monkeypatch.setattr(
        worker, "importlib", SimpleNamespace(**vars(importlib))
    )
