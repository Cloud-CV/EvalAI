"""Host-editable fields. Staff controls, worker credentials and billing stay outside writes."""

import re

from challenges.models import Challenge, ChallengePhase, ChallengePhaseSplit
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from .access import Conflict

PROMPTS = {
    "method_name",
    "method_description",
    "project_url",
    "publication_url",
}
LIMITS = [
    "max_submissions_per_day",
    "max_submissions_per_month",
    "max_submissions",
    "max_concurrent_submissions_allowed",
]
CHALLENGE_FIELDS = tuple(
    """
title short_description description terms_and_conditions submission_guidelines evaluation_details
start_date end_date domain list_tags has_prize has_sponsors published submission_time_limit
is_registration_open enable_forum anonymous_leaderboard manual_participant_approval
leaderboard_description allowed_email_domains blocked_email_domains banned_email_ids
require_complete_profile max_team_members forum_url is_docker_based is_static_dataset_code_upload
max_docker_image_size cli_version remote_evaluation allow_resuming_submissions
allow_host_cancel_submissions allow_cancel_running_submissions allow_participants_resubmissions
is_submission_paused inform_hosts
""".split()
)
PHASE_FIELDS = tuple(
    """
name description start_date end_date codename is_public is_submission_paused allowed_email_ids
annotations_uploaded_using_cli environment_image allowed_submission_file_types
submission_artifact_retention_policy disable_logs is_partial_submission_evaluation_enabled
leaderboard_public is_submission_public is_restricted_to_select_one_submission
default_submission_meta_attributes submission_meta_attributes
""".split()
    + LIMITS
)
SPLIT_FIELDS = tuple(
    """
visibility show_scores_on_leaderboard show_execution_time show_leaderboard_by_latest_submission
leaderboard_decimal_precision is_leaderboard_order_descending is_multi_metric_leaderboard
""".split()
)
PLATFORM = tuple(
    """
is_frozen approved_by_admin is_approval_requested use_fifo_sqs sqs_retention_period
max_concurrent_submission_evaluation worker_cpu_cores worker_memory worker_python_version
worker_image_url job_cpu_cores job_memory cpu_only_jobs github_repository github_branch
evaluation_module_error uses_ec2_worker ec2_storage ephemeral_storage workers
""".split()
)


def validate_list(values, field, kind):
    if not isinstance(values, list) or len(values) > 500:
        raise ValidationError({field: "Provide a list of up to 500 items."})
    result = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 254:
            raise ValidationError({field: "Each item needs a valid value."})
        value = value.strip()
        if kind in {"email", "domain"}:
            value = value.lower()
            try:
                validate_email(value if kind == "email" else "user@" + value)
            except DjangoValidationError as exc:
                raise ValidationError(
                    {field: "Check each address or domain."}
                ) from exc
        if value not in result:
            result.append(value)
    return result


def check_time(obj, changes, frozen):
    if {"start_date", "end_date"}.isdisjoint(changes):
        return
    if frozen:
        raise Conflict("This schedule is frozen.")
    start = changes.get("start_date", obj.start_date)
    end = changes.get("end_date", obj.end_date)
    if not start or not end or start >= end:
        raise ValidationError("The closing date must follow the opening date.")


class ChallengeForm(serializers.ModelSerializer):
    class Meta:
        model = Challenge
        fields = CHALLENGE_FIELDS

    def validate(self, attrs):
        c = self.instance
        if not c:
            return attrs
        check_time(c, attrs, c.is_frozen)
        for field in [
            "max_team_members",
            "submission_time_limit",
            "max_docker_image_size",
        ]:
            if attrs.get(field) is not None and attrs[field] < 1:
                raise ValidationError({field: "Use a positive number."})
        for key, kind in [
            ("banned_email_ids", "email"),
            ("allowed_email_domains", "domain"),
            ("blocked_email_domains", "domain"),
            ("list_tags", "tag"),
        ]:
            if key in attrs:
                attrs[key] = validate_list(attrs[key], key, kind)
        if set(
            attrs.get("allowed_email_domains", c.allowed_email_domains) or []
        ) & set(
            attrs.get("blocked_email_domains", c.blocked_email_domains) or []
        ):
            raise ValidationError(
                "A domain cannot be both allowed and blocked."
            )
        if attrs.get(
            "is_static_dataset_code_upload", c.is_static_dataset_code_upload
        ) and not attrs.get("is_docker_based", c.is_docker_based):
            raise ValidationError(
                "A static dataset code challenge requires Docker."
            )
        if attrs.get("allow_resuming_submissions") and not attrs.get(
            "remote_evaluation", c.remote_evaluation
        ):
            raise ValidationError(
                "Resuming submissions requires remote evaluation."
            )
        if attrs.get("forum_url") and not attrs["forum_url"].startswith(
            ("https://", "http://")
        ):
            raise ValidationError("Use a web link for your forum.")
        return attrs


def metadata_schema(fields, defaults=False):
    if fields is None:
        return fields
    if not isinstance(fields, list) or len(fields) > 80:
        raise ValidationError("Provide a list of up to 80 submission fields.")
    names = set()
    for f in fields:
        if (
            not isinstance(f, dict)
            or not isinstance(f.get("name"), str)
            or not f["name"].strip()
            or len(f["name"]) > 200
            or f["name"].strip().casefold() in names
        ):
            raise ValidationError("Each submission field needs a unique name.")
        names.add(f["name"].strip().casefold())
        if defaults:
            if (
                f["name"] not in PROMPTS
                or type(f.get("is_visible")) is not bool
            ):
                raise ValidationError("Check the method fields.")
        else:
            if (
                f.get("type") not in {"radio", "checkbox", "text", "boolean"}
                or type(f.get("required", False)) is not bool
            ):
                raise ValidationError(
                    "Choose the type and required status of each field."
                )
            if f["type"] in {"radio", "checkbox"}:
                f["options"] = validate_list(
                    f.get("options"), "options", "text"
                )
                if not f["options"]:
                    raise ValidationError(
                        "Provide at least one option for each choice field."
                    )
            if not isinstance(f.get("description", ""), str):
                raise ValidationError("Check each field description.")
    return fields


class PhaseForm(serializers.ModelSerializer):
    class Meta:
        model = ChallengePhase
        fields = PHASE_FIELDS

    def validate(self, attrs):
        obj = self.instance
        check_time(obj, attrs, obj.challenge.is_frozen)
        for k in LIMITS:
            if k in attrs and attrs[k] < 1:
                raise ValidationError({k: "Use a positive limit."})
        if "allowed_submission_file_types" in attrs:
            files = attrs["allowed_submission_file_types"].split(",")
            if not all(
                re.fullmatch(r"\.[a-zA-Z0-9.]+", name.strip())
                for name in files
            ):
                raise ValidationError(
                    "Use comma-separated extensions including a leading dot."
                )
        if "allowed_email_ids" in attrs:
            attrs["allowed_email_ids"] = validate_list(
                attrs["allowed_email_ids"], "allowed_email_ids", "email"
            )
        for k in (
            "default_submission_meta_attributes",
            "submission_meta_attributes",
        ):
            if k in attrs:
                attrs[k] = metadata_schema(attrs[k], k.startswith("default"))
        return attrs


class SplitForm(serializers.ModelSerializer):
    class Meta:
        model = ChallengePhaseSplit
        fields = SPLIT_FIELDS

    def validate_leaderboard_decimal_precision(self, value):
        if value > 12:
            raise ValidationError("Use up to 12 decimal places.")
        return value
