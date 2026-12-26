"""Trusted local scoring strategies. Uploaded archives are data only."""

import hashlib
import io
import json
import re
from dataclasses import dataclass

from .models import LocalEvaluation

BINARY_REVISION = "local-binary-accuracy-v1"
LINES_REVISION = "evalai-example1-lines-v1"
EXPECTED = [0, 1, 1, 0, 1, 0, 0, 1]
MAX_BYTES = 65536
FORMAT = (
    "Upload eight binary predictions as a JSON array or one label per line."
)


class InvalidPredictions(ValueError):
    pass


def kind_for(challenge):
    try:
        return challenge.local_evaluation.kind
    except LocalEvaluation.DoesNotExist:
        return "binary"


def binary_score(raw):
    if len(raw) > MAX_BYTES:
        raise InvalidPredictions(FORMAT)
    try:
        value = raw.decode("utf-8-sig").strip()
        if value.startswith("["):
            predictions = json.loads(value)
        else:
            predictions = [int(v) for v in re.split(r"[,\s]+", value)]
    except (ValueError, RecursionError) as exc:
        raise InvalidPredictions(FORMAT) from exc
    if len(predictions) != len(EXPECTED) or not all(
        type(v) is int and v in (0, 1) for v in predictions
    ):
        raise InvalidPredictions(FORMAT)
    return (
        100
        * sum(a == b for a, b in zip(predictions, EXPECTED))
        / len(EXPECTED)
    )


def lines(raw):
    # examples/example1/test_zip_file/evaluation_script.zip, main.py: read
    # UTF-8 with universal newlines. Iteration keeps any final newline.
    message = "Use a nonempty UTF-8 text file up to 64 KB, one item per line."
    if not raw or len(raw) > MAX_BYTES or b"\x00" in raw:
        raise InvalidPredictions(message)
    try:
        with io.StringIO(raw.decode("utf-8"), newline=None) as stream:
            return frozenset(stream)
    except UnicodeError as exc:
        raise InvalidPredictions(message) from exc


def read_sample(field):
    try:
        with field.open("rb") as stream:
            return stream.read(MAX_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise InvalidPredictions(
            "The original input file is unavailable."
        ) from exc


def supports(schema, kind="binary"):
    if not isinstance(schema, dict):
        return False
    names = schema.get("labels")
    return names == ["score"] or (
        kind == "binary" and names == ["score", "error rate"]
    )


@dataclass(frozen=True)
class Scorer:
    kind: str
    revision: str
    reference: frozenset[str] = frozenset()
    digest: str = ""

    def score(self, raw):
        if self.kind == "lines":
            return len(lines(raw).intersection(self.reference))
        return binary_score(raw)

    def score_file(self, field):
        return self.score(read_sample(field))

    def configuration(self):
        if self.kind == "lines":
            return {
                "input": "One item per line",
                "units": "matching lines",
                "evaluator": self.revision,
                "annotation_sha256": self.digest,
            }
        return {
            "input": "Eight binary predictions",
            "units": "percent",
            "evaluator": self.revision,
        }

    def metrics(self, schema, value):
        if schema["labels"] == ["score"]:
            return {"score": value}, None
        # Binomial standard error of the measured proportion, in percentage points.
        uncertainty = (value * (100 - value) / len(EXPECTED)) ** 0.5
        return {"score": value, "error rate": 100 - value}, {
            "error_score": uncertainty,
            "error_error rate": uncertainty,
        }


def for_phase(phase):
    selected = kind_for(phase.challenge)
    if selected == "binary":
        return Scorer("binary", BINARY_REVISION)
    if selected == "lines":
        try:
            raw = read_sample(phase.test_annotation)
            return Scorer(
                "lines",
                LINES_REVISION,
                lines(raw),
                hashlib.sha256(raw).hexdigest(),
            )
        except InvalidPredictions as exc:
            raise InvalidPredictions(
                "The host must supply valid text annotations for this phase."
            ) from exc
    raise InvalidPredictions(
        "This challenge requires a configured EvalAI worker."
    )
