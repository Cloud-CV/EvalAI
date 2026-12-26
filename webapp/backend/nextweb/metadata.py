"""Normalize participant answers against a phase's configured form."""

import json

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from rest_framework.exceptions import ValidationError

check_link = URLValidator(schemes=["https", "http"])


def validate_links(data):
    for name in ["project_url", "publication_url"]:
        if data.get(name):
            try:
                check_link(data[name])
            except (TypeError, DjangoValidationError) as exc:
                raise ValidationError(
                    {name: "Use a valid HTTP or HTTPS link."}
                ) from exc


def phase_answers(phase, raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ValidationError("Invalid submission metadata.") from exc
    fields = phase.submission_meta_attributes or []
    if raw is None:
        raw = []
    if not isinstance(raw, list) or not all(isinstance(v, dict) for v in raw):
        raise ValidationError("Expected a list of submission details.")
    by_name = {a.get("name"): a for a in raw if isinstance(a.get("name"), str)}
    if len(raw) != len(by_name) or not set(by_name) <= {
        f["name"] for f in fields
    }:
        raise ValidationError(
            "The submission form changed. Reload and try again."
        )
    normalized = []
    for field in fields:
        key = field["name"]
        kind = field.get("type")
        item = by_name.get(key, {})
        prop = "values" if kind == "checkbox" else "value"
        value = item.get(prop)
        missing = (
            value is None
            or value == []
            or (isinstance(value, str) and not value.strip())
        )
        if field.get("required") and missing:
            raise ValidationError({key: "This field is required."})
        if not missing:
            options = field.get("options", [])
            if kind == "checkbox":
                valid = isinstance(value, list) and all(
                    v in options for v in value
                )
            elif kind == "boolean":
                valid = isinstance(value, bool)
            elif kind == "radio":
                valid = value in options
            else:
                valid = isinstance(value, str) and len(value) <= 4096
            if not valid:
                raise ValidationError(
                    {key: "Use the configured type and choices."}
                )
        normalized.append({**field, prop: value})
    return normalized or None
