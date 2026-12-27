import datetime
import json
import logging
import os
import uuid

import botocore
from accounts.permissions import HasVerifiedEmail
from base.throttles import WorkerRateThrottle
from base.utils import (
    StandardResultSetPagination,
    get_or_create_sqs_queue,
    is_user_a_staff,
    paginated_queryset,
)
from challenges.aws_utils import (
    ensure_workers_for_submission,
    get_on_demand_fallback_nodegroup,
    trigger_eks_node_autoscale,
)
from challenges.endpoint_eval_config import validate_endpoint_eval_config
from challenges.models import (
    Challenge,
    ChallengeEvaluationCluster,
    ChallengePhase,
    ChallengePhaseSplit,
    LeaderboardData,
)
from challenges.utils import (
    complete_s3_multipart_file_upload,
    generate_presigned_url_for_multipart_upload,
    get_challenge_model,
    get_challenge_phase_model,
    get_challenge_phase_split_model,
)
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.signing import BadSignature
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse
from django.urls import reverse
from django.utils import dateparse, timezone
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)
from hosts.utils import (
    is_user_a_host_of_challenge,
    is_user_a_staff_or_host,
    is_user_part_of_host_team,
)
from participants.models import Participant, ParticipantTeam
from participants.utils import (
    get_participant_team_id_of_user_for_a_challenge,
    get_participant_team_of_user_for_a_challenge,
)
from rest_framework import permissions, status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import APIException
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.accounts.authentication import ExpiringTokenAuthentication
from evalai.worker_logs import WorkerLogRedactor

from .admission import (
    accept_multipart,
    bind_multipart_parts,
    cancel_reservation,
    lock_challenge_mode,
    record_signed_parts,
    release_invalid_parts,
    reserve_multipart,
    save_multipart_inputs,
)
from .artifacts import (
    LOG_FIELDS,
    ArtifactDownloads,
    filtered_log,
    multipart_signer,
    requests_code_upload_metadata,
    resolve_artifact,
    stored_file_missing,
    supports_private_files,
)
from .aws_utils import generate_aws_eks_bearer_token
from .code_upload_pending import (
    can_move_to_on_demand,
    get_code_upload_job_timing,
    is_move_to_on_demand,
)
from .constants import submission_status_to_exclude
from .downloads import is_url_valid
from .endpoint_credentials import (
    purge_endpoint_credential,
    store_endpoint_credential,
)
from .endpoint_safety import resolve_endpoint_target
from .filters import SubmissionFilter
from .models import Submission
from .publication import submission_publication
from .s3_retention import (
    build_submission_artifact_s3_tags,
    enqueue_submission_artifact_retention_tagging,
    log_submission_artifact_upload_context,
)
from .scoring_outbox import queue_downloaded_submission, queue_for_scoring
from .selection import (
    confirm_upload_selection,
    remember_upload_selection,
    reserve_upload_selection,
    save_submission_selection,
)
from .sender import (
    notify_submission,
    prepare_submission_dispatch,
    publish_submission_message,
)
from .serializers import (
    CreateLeaderboardDataSerializer,
    LeaderboardDataSerializer,
    RemainingSubmissionDataSerializer,
    SubmissionEditSerializer,
    SubmissionMetadataSerializer,
    SubmissionSerializer,
    save_submission_fields,
)
from .tasks import download_file_and_publish_submission_message
from .utils import (
    calculate_distinct_sorted_leaderboard_data,
    get_job_that_superseded,
    get_leaderboard_data_model,
    get_submission_model,
    handle_submission_rerun,
    handle_submission_resume,
    is_job_failure_superseded,
    reorder_submissions_comparator,
    reorder_submissions_comparator_to_key,
    response_if_submissions_paused,
    response_if_workers_updating,
    workers_updating_response,
)

logger = logging.getLogger(__name__)


class StaleEvaluationReport(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "The report does not match the current evaluation attempt."
    )


def _locked_worker_submission(request, challenge_pk):
    """Serialize status and score writes with a resume of the same submission."""
    submission = get_object_or_404(
        Submission.objects.select_for_update(of=("self",)).select_related(
            "challenge_phase__challenge"
        ),
        pk=request.data.get("submission"),
        challenge_phase__challenge_id=challenge_pk,
    )
    challenge = submission.challenge_phase.challenge
    # A remote evaluator keeps the attempt it received at dispatch. Legacy
    # reports are safe only for the initial attempt. Code-upload jobs use
    # their own Job identity and can run under a remote challenge too.
    if (
        challenge.remote_evaluation
        and not challenge.is_docker_based
        and str(request.data.get("evaluation_attempt", 0))
        != str(submission.evaluation_attempt)
    ):
        raise StaleEvaluationReport
    return submission


def _save_worker_logs(request, submission, *, include_environment=False):
    """Filter remote and code-upload diagnostics before writing any artifacts."""
    challenge = submission.challenge_phase.challenge
    auth = request.META.get("HTTP_AUTHORIZATION", "").partition(" ")[2]
    redact = WorkerLogRedactor(
        (auth, challenge.aws_access_key_id, challenge.aws_secret_access_key)
    )
    fields = ["stdout", "stderr"]
    if include_environment:
        fields.append("environment_log")
    for field in fields:
        content = redact.diagnostic(request.data.get(field, "") or "")
        target = getattr(submission, f"{field}_file")
        target.save(
            f"{field}.txt", ContentFile(content.encode("utf-8")), save=False
        )


@extend_schema(
    methods=["POST"],
    parameters=[
        OpenApiParameter(
            name="challenge_id",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
        OpenApiParameter(
            name="challenge_phase_id",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge Phase ID",
            required=True,
        ),
    ],
    responses={
        status.HTTP_201_CREATED: OpenApiResponse(description=""),
    },
)
@extend_schema(
    methods=["GET"],
    parameters=[
        OpenApiParameter(
            name="challenge_id",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
        OpenApiParameter(
            name="challenge_phase_id",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge Phase ID",
            required=True,
        ),
    ],
    responses={
        status.HTTP_201_CREATED: OpenApiResponse(description=""),
    },
)
@api_view(["GET", "POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def challenge_submission(request, challenge_id, challenge_phase_id):
    """API Endpoint for making a submission to a challenge"""

    # check if the challenge exists or not
    try:
        challenge = Challenge.objects.get(pk=challenge_id)
    except Challenge.DoesNotExist:
        response_data = {"error": "Challenge does not exist"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    # check if the challenge phase exists or not
    try:
        challenge_phase = ChallengePhase.objects.get(
            pk=challenge_phase_id, challenge=challenge
        )
    except ChallengePhase.DoesNotExist:
        response_data = {"error": "Challenge Phase does not exist"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if request.method == "GET":
        # getting participant team object for the user for a particular
        # challenge.
        participant_team_id = get_participant_team_id_of_user_for_a_challenge(
            request.user, challenge_id
        )

        # check if participant team exists or not.
        try:
            ParticipantTeam.objects.get(pk=participant_team_id)
        except ParticipantTeam.DoesNotExist:
            response_data = {
                "error": "You haven't participated in the challenge"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        submission = Submission.objects.filter(
            participant_team=participant_team_id,
            challenge_phase=challenge_phase,
            ignore_submission=False,
        ).order_by("-submitted_at")
        filtered_submissions = SubmissionFilter(
            request.GET, queryset=submission
        )
        # Rerank in-progress submissions in ascending order of submitted_at.
        # The sort needs all of the team's submissions, so it reads only the
        # columns the comparator uses; full rows are loaded for one page.
        reordered_submissions = sorted(
            filtered_submissions.qs.only("pk", "status", "submitted_at"),
            key=reorder_submissions_comparator_to_key(
                reorder_submissions_comparator
            ),
        )
        paginator, result_page = paginated_queryset(
            reordered_submissions, request
        )
        # Every submission on the page shares one phase, so the phase and its
        # challenge are fetched once rather than joined onto each row.
        page_submissions = (
            Submission.objects.select_related("participant_team")
            .prefetch_related(
                Prefetch(
                    "challenge_phase",
                    queryset=ChallengePhase.objects.select_related(
                        "challenge__creator"
                    ),
                )
            )
            .in_bulk([s.pk for s in result_page])
        )
        # The two reads are separate statements, so a submission can finish
        # between them. Show each one with the status it was ranked by, so
        # the order agrees with the statuses in the response.
        page_rows = []
        for ranked in result_page:
            page_row = page_submissions.get(ranked.pk)
            if page_row is not None:
                page_row.status = ranked.status
                page_rows.append(page_row)
        result_page = page_rows
        serializer = SubmissionSerializer(
            result_page, many=True, context={"request": request}
        )
        response_data = serializer.data
        return paginator.get_paginated_response(response_data)

    elif request.method == "POST":
        # check if the challenge is active or not
        if not challenge.is_active:
            response_data = {"error": "Challenge is not active"}
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        # check if challenge phase is active
        if not challenge_phase.is_active:
            response_data = {
                "error": "Sorry, cannot accept submissions since challenge phase is not active"
            }
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        paused = response_if_submissions_paused(challenge, challenge_phase)
        if paused is not None:
            return paused

        # check if user is a challenge host or a participant
        is_host = is_user_a_host_of_challenge(request.user, challenge_id)
        if not is_host:
            # check if challenge phase is public and accepting solutions
            if not challenge_phase.is_public:
                response_data = {
                    "error": "Sorry, cannot accept submissions since challenge phase is not public"
                }
                return Response(
                    response_data, status=status.HTTP_403_FORBIDDEN
                )

            # if allowed email ids list exist, check if the user exist in that
            # list or not
            if challenge_phase.allowed_email_ids:
                if request.user.email not in challenge_phase.allowed_email_ids:
                    response_data = {
                        "error": "Sorry, you are not allowed to participate in this challenge phase"
                    }
                    return Response(
                        response_data, status=status.HTTP_403_FORBIDDEN
                    )
            # Ensure worker stack exists for participant submissions
            ensure_workers_for_submission(challenge)
        else:
            # Ensure the worker stack exists for host submissions
            ensure_workers_for_submission(challenge)

        participant_team_id = get_participant_team_id_of_user_for_a_challenge(
            request.user, challenge_id
        )
        try:
            participant_team = active_submission_teams(
                request.user, challenge.pk
            ).get(pk=participant_team_id)
        except ParticipantTeam.DoesNotExist:
            response_data = {
                "error": "You haven't participated in the challenge"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        # check if manual approval is enabled and team is approved
        if (
            challenge.manual_participant_approval
            and not challenge.approved_participant_teams.filter(
                pk=participant_team_id
            ).exists()
        ):
            response_data = {
                "error": "Your team is not approved by challenge host"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        all_participants_email = participant_team.get_all_participants_email()
        for participant_email in all_participants_email:
            if participant_email in challenge.banned_email_ids:
                message = (
                    "You're a part of {} team and it has been banned from this challenge. \
                Please contact the challenge host.".format(
                        participant_team.team_name
                    )
                )
                response_data = {"error": message}
                return Response(
                    response_data, status=status.HTTP_403_FORBIDDEN
                )

        # Fetch the number of submissions under progress.
        submissions_in_progress_status = [
            Submission.SUBMITTED,
            Submission.SUBMITTING,
            Submission.RESUMING,
            Submission.QUEUED,
            Submission.RUNNING,
        ]
        submissions_in_progress = Submission.objects.filter(
            participant_team=participant_team_id,
            challenge_phase=challenge_phase,
            status__in=submissions_in_progress_status,
        ).count()

        if (
            submissions_in_progress
            >= challenge_phase.max_concurrent_submissions_allowed
        ):
            message = "You have {} submissions that are being processed. \
                       Please wait for them to finish and then try again."
            response_data = {"error": message.format(submissions_in_progress)}
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        if challenge.is_endpoint_evaluation:
            if request.FILES or request.data.get("file_url") is not None:
                return Response(
                    {
                        "error": (
                            "Endpoint evaluation challenges accept "
                            "endpoint_url and endpoint_model instead of a "
                            "file or file_url."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            endpoint_url = request.data.get("endpoint_url")
            endpoint_model = request.data.get("endpoint_model")
            api_key = request.data.get("api_key")
            if not isinstance(endpoint_url, str) or not endpoint_url.strip():
                return Response(
                    {"error": "endpoint_url is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (
                not isinstance(endpoint_model, str)
                or not endpoint_model.strip()
                or len(endpoint_model.strip()) > 255
            ):
                return Response(
                    {
                        "error": (
                            "endpoint_model is required and must be at most "
                            "255 characters."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if api_key is not None and not isinstance(api_key, str):
                return Response(
                    {"error": "api_key must be a string."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                endpoint_config = validate_endpoint_eval_config(
                    challenge.endpoint_eval_config,
                    is_endpoint_evaluation=True,
                )
                endpoint_url = endpoint_url.strip()
                endpoint_model = endpoint_model.strip()
                resolve_endpoint_target(
                    endpoint_url,
                    allowed_hosts=endpoint_config["allowed_hosts"],
                )
            except (ValueError, OSError) as exc:
                return Response(
                    {"error": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if endpoint_config["require_api_key"] and not (
                api_key and api_key.strip()
            ):
                return Response(
                    {"error": "api_key is required for this challenge."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (
                request.data.get("is_public") is None
                or not challenge_phase.leaderboard_public
            ):
                is_public = (
                    challenge_phase.is_submission_public
                    and not challenge_phase.is_restricted_to_select_one_submission
                )
            else:
                is_public = request.data.get("is_public")
            payload = {
                "endpoint_url": endpoint_url,
                "endpoint_model": endpoint_model,
                "status": Submission.SUBMITTED,
                "is_public": is_public,
                "method_name": request.data.get("method_name", ""),
                "method_description": request.data.get(
                    "method_description", ""
                ),
                "project_url": request.data.get("project_url", ""),
                "publication_url": request.data.get("publication_url", ""),
                "input_file": ContentFile(
                    json.dumps(
                        {
                            "endpoint_url": endpoint_url,
                            "endpoint_model": endpoint_model,
                        }
                    ).encode("utf-8"),
                    name="endpoint_submission.json",
                ),
            }
            raw_metadata = request.data.get("submission_metadata")
            if raw_metadata is None:
                raw_metadata = request.data.get("submission_meta_attributes")
            if raw_metadata is not None:
                if isinstance(raw_metadata, (dict, list)):
                    payload["submission_metadata"] = raw_metadata
                elif isinstance(raw_metadata, str):
                    stripped = raw_metadata.strip()
                    if stripped and stripped != "null":
                        try:
                            payload["submission_metadata"] = json.loads(
                                stripped
                            )
                        except ValueError:
                            return Response(
                                {"error": "Invalid submission metadata JSON."},
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                else:
                    return Response(
                        {"error": "Invalid submission metadata format."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            serializer = SubmissionSerializer(
                data=payload,
                context={
                    "participant_team": participant_team,
                    "challenge_phase": challenge_phase,
                    "request": request,
                },
            )
            if not serializer.is_valid():
                return Response(
                    serializer.errors, status=status.HTTP_406_NOT_ACCEPTABLE
                )
            message = {
                "challenge_pk": challenge.pk,
                "phase_pk": challenge_phase_id,
                "is_static_dataset_code_upload_submission": False,
                "is_endpoint_evaluation_submission": True,
            }

            def _cancel_failed_endpoint_submission(
                sub, pending_selection=None
            ):
                if pending_selection is not None:
                    pending_selection.delete()
                purge_endpoint_credential(sub.id)
                now = timezone.now()
                Submission.objects.filter(
                    pk=sub.pk, status=Submission.SUBMITTED
                ).update(
                    status=Submission.CANCELLED,
                    completed_at=now,
                    modified_at=now,
                )

            with submission_publication():
                dispatch = prepare_submission_dispatch(challenge)
                if dispatch is None:
                    return workers_updating_response()
                select_after_dispatch = (
                    challenge_phase.is_restricted_to_select_one_submission
                    and serializer.validated_data.get("is_public") is True
                )
                with transaction.atomic():
                    lock_challenge_mode(challenge_phase, expect_endpoint=True)
                    if select_after_dispatch:
                        upload_version = reserve_upload_selection(
                            participant_team, challenge_phase
                        )
                        submission = serializer.save(is_public=False)
                    else:
                        submission = save_submission_selection(
                            serializer, participant_team, challenge_phase
                        )
                if api_key and api_key.strip():
                    try:
                        stored = store_endpoint_credential(
                            submission, api_key.strip()
                        )
                    except Exception:
                        stored = None
                    if stored is None:
                        _cancel_failed_endpoint_submission(submission)
                        return Response(
                            {"error": "Could not store endpoint credential."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                try:
                    enqueue_submission_artifact_retention_tagging(
                        submission, [submission.input_file.name]
                    )
                except Exception:
                    logger.exception(
                        "Retention tagging failed for submission_id=%s",
                        submission.pk,
                    )
                message["submission_pk"] = submission.id
                if select_after_dispatch:
                    pending = remember_upload_selection(
                        submission, upload_version
                    )
                    try:
                        queued = publish_submission_message(
                            message, notify=False, **dispatch
                        )
                    except Exception:
                        logger.exception(
                            "Uncertain endpoint submission dispatch for "
                            "submission_id=%s",
                            submission.pk,
                        )
                        return Response(
                            {
                                "error": "Submission dispatch status is uncertain; check submission status before retrying."
                            },
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    if not queued:
                        _cancel_failed_endpoint_submission(submission, pending)
                        return Response(
                            {"error": "Could not queue submission."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    submission = confirm_upload_selection(pending)
                    serializer.instance = submission
                    notify_submission(challenge, submission)
                else:
                    try:
                        queued = publish_submission_message(
                            message, notify=False, **dispatch
                        )
                    except Exception:
                        logger.exception(
                            "Uncertain endpoint submission dispatch for "
                            "submission_id=%s",
                            submission.pk,
                        )
                        return Response(
                            {
                                "error": "Submission dispatch status is uncertain; check submission status before retrying."
                            },
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    if not queued:
                        _cancel_failed_endpoint_submission(submission)
                        return Response(
                            {"error": "Could not queue submission."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    notify_submission(challenge, submission)
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        if not request.FILES:
            if request.data.get("file_url") is None:
                response_data = {"error": "The file URL is missing!"}
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )
            if not is_url_valid(request.data["file_url"]):
                response_data = {
                    "error": "Provide a direct, publicly accessible HTTP or HTTPS file URL."
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )
            with submission_publication():
                paused = response_if_workers_updating(challenge)
                if paused is not None:
                    return paused
                download_file_and_publish_submission_message.apply_async(
                    args=(
                        request.data,
                        request.user.id,
                        request.method,
                        challenge_phase_id,
                    ),
                    argsrepr="(submission URL and metadata omitted)",
                )
            response_data = {
                "message": "Please wait while your submission being evaluated!",
                **deferred_visibility(challenge_phase),
            }
            return Response(response_data, status=status.HTTP_200_OK)

        if request.data.get("submission_meta_attributes"):
            submission_meta_attributes = json.load(
                request.data.get("submission_meta_attributes")
            )
            request.data["submission_meta_attributes"] = (
                submission_meta_attributes
            )

        # Apply the phase default before validation. DRF normalizes booleans
        # from both JSON and form submissions.
        if (
            request.data.get("is_public") is None
            or not challenge_phase.leaderboard_public
        ):
            # An upload default must never displace a team's explicit choice.
            request.data["is_public"] = (
                challenge_phase.is_submission_public
                and not challenge_phase.is_restricted_to_select_one_submission
            )

        serializer = SubmissionSerializer(
            data=request.data,
            context={
                "participant_team": participant_team,
                "challenge_phase": challenge_phase,
                "request": request,
            },
        )
        message = {
            "challenge_pk": challenge.pk,
            "phase_pk": challenge_phase_id,
            "is_static_dataset_code_upload_submission": False,
        }
        if challenge.is_docker_based:
            try:
                file_content = json.loads(request.FILES["input_file"].read())
                message["submitted_image_uri"] = file_content[
                    "submitted_image_uri"
                ]
                if challenge.is_static_dataset_code_upload:
                    message["is_static_dataset_code_upload_submission"] = True
            except Exception as ex:
                response_data = {
                    "error": "Error {} in submitted_image_uri from submission file".format(
                        ex
                    )
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

        if serializer.is_valid():
            with submission_publication():
                dispatch = prepare_submission_dispatch(challenge)
                if dispatch is None:
                    return workers_updating_response()
                select_after_dispatch = (
                    challenge_phase.is_restricted_to_select_one_submission
                    and serializer.validated_data.get("is_public") is True
                )
                with transaction.atomic():
                    lock_challenge_mode(challenge_phase, expect_endpoint=False)
                    if select_after_dispatch:
                        # The worker needs a committed input, but a failed dispatch
                        # must leave the team's previous result selected.
                        upload_version = reserve_upload_selection(
                            participant_team, challenge_phase
                        )
                        submission = serializer.save(is_public=False)
                    else:
                        submission = save_submission_selection(
                            serializer, participant_team, challenge_phase
                        )
                enqueue_submission_artifact_retention_tagging(
                    submission, [submission.input_file.name]
                )
                message["submission_pk"] = submission.id
                if select_after_dispatch:
                    pending = remember_upload_selection(
                        submission, upload_version
                    )
                    if not publish_submission_message(
                        message, notify=False, **dispatch
                    ):
                        pending.delete()
                        return Response(
                            {"error": "Could not queue submission."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    submission = confirm_upload_selection(pending)
                    serializer.instance = submission
                    notify_submission(challenge, submission)
                else:
                    publish_submission_message(message, **dispatch)
            response_data = serializer.data
            trigger_eks_node_autoscale(
                challenge_id,
                trigger_source="submission_created",
                submission_pk=submission.id,
                submission_status=Submission.SUBMITTED,
            )
            return Response(response_data, status=status.HTTP_201_CREATED)
        return Response(
            serializer.errors, status=status.HTTP_406_NOT_ACCEPTABLE
        )


@api_view(["PATCH"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def change_submission_data_and_visibility(
    request, challenge_pk, challenge_phase_pk, submission_pk
):
    """
    API Endpoint for updating the submission meta data
    and changing submission visibility.
    """

    # check if the challenge exists or not
    challenge = get_challenge_model(challenge_pk)

    # check if the challenge phase exists or not
    challenge_phase = get_challenge_phase_model(challenge_phase_pk)

    if challenge_phase.challenge_id != challenge.pk:
        return Response(
            {"error": "Challenge phase does not exist"},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not challenge.is_active:
        response_data = {"error": "Challenge is not active"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    # check if challenge phase is public and accepting solutions
    if not is_user_a_host_of_challenge(request.user, challenge_pk):
        if not challenge_phase.is_public:
            response_data = {
                "error": "Sorry, cannot accept submissions since challenge phase is not public"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)
        elif "is_baseline" in request.data:
            response_data = {
                "error": "Sorry, you are not authorized to make this request"
            }
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    participant_team = active_submission_teams(
        request.user, challenge_pk
    ).first()
    if participant_team is None:
        response_data = {"error": "You haven't participated in the challenge"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    edit = SubmissionEditSerializer(data=request.data, partial=True)
    edit.is_valid(raise_exception=True)
    try:
        submission = save_submission_selection(
            edit, participant_team, challenge_phase, submission_pk
        )
    except Submission.DoesNotExist:
        response_data = {"error": "Submission does not exist"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    return Response(
        SubmissionSerializer(submission, context={"request": request}).data
    )


def deferred_visibility(phase):
    """Explain the separate selection step for deferred uploads."""
    if not phase.is_restricted_to_select_one_submission:
        return {}
    message = "This submission starts private."
    if phase.leaderboard_public:
        message += (
            " To publish, select this submission in My Submissions before"
            " the challenge closes. If it appears later, it stays private."
        )
    return {"is_public": False, "visibility_message": message}


def active_submission_teams(user, challenge_pk):
    return ParticipantTeam.objects.filter(
        challenge=challenge_pk,
        participants__user=user,
        participants__status__in=(Participant.SELF, Participant.ACCEPTED),
    ).distinct()


@extend_schema(
    methods=["GET"],
    operation_id="leaderboard",
    parameters=[
        OpenApiParameter(
            name="challenge_phase_split_id",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge Phase Split ID",
            required=True,
        )
    ],
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="",
            response={
                "type": "object",
                "properties": {
                    "count": {
                        "type": "string",
                        "description": "Count of values on the leaderboard",
                    },
                    "next": {
                        "type": "string",
                        "description": "URL of next page of results",
                    },
                    "previous": {
                        "type": "string",
                        "description": "URL of previous page of results",
                    },
                    "results": {
                        "type": "array",
                        "description": "Array of results object",
                        "items": {
                            "type": "object",
                            "properties": {
                                "submission__participant_team__team_name": {
                                    "type": "string",
                                    "description": "Participant Team Name",
                                },
                                "challenge_phase_split": {
                                    "type": "string",
                                    "description": "Challenge Phase Split ID",
                                },
                                "filtering_score": {
                                    "type": "string",
                                    "description": "Default filtering score for results",
                                },
                                "leaderboard__schema": {
                                    "type": "string",
                                    "description": "Leaderboard Schema of the corresponding challenge",
                                },
                                "result": {
                                    "type": "array",
                                    "description": "Leaderboard Metrics values according to leaderboard schema",
                                    "items": {"type": "object"},
                                },
                                "submission__submitted_at": {
                                    "type": "string",
                                    "description": "Time stamp when submission was submitted at",
                                },
                            },
                        },
                    },
                },
            },
        )
    },
)
@api_view(["GET"])
@throttle_classes([AnonRateThrottle, UserRateThrottle])
def leaderboard(request, challenge_phase_split_id):
    """
    Returns leaderboard for a corresponding Challenge Phase Split

    - Arguments:
        ``challenge_phase_split_id``: Primary key for the challenge phase split for which leaderboard is to be fetched

    - Returns:
        Leaderboard entry objects in a list
    """

    # check if the challenge exists or not
    challenge_phase_split = get_challenge_phase_split_model(
        challenge_phase_split_id
    )
    challenge_obj = challenge_phase_split.challenge_phase.challenge
    order_by = request.GET.get("order_by")
    (
        response_data,
        http_status_code,
    ) = calculate_distinct_sorted_leaderboard_data(
        request.user,
        challenge_obj,
        challenge_phase_split,
        only_public_entries=True,
        order_by=order_by,
    )
    # The response 400 will be returned if the leaderboard isn't public or
    # `default_order_by` key is missing in leaderboard.
    if http_status_code == status.HTTP_400_BAD_REQUEST:
        return Response(response_data, status=http_status_code)

    paginator, result_page = paginated_queryset(
        response_data, request, pagination_class=StandardResultSetPagination()
    )
    response_data = result_page
    return paginator.get_paginated_response(response_data)


@extend_schema(
    methods=["GET"],
    operation_id="get_all_entries_on_public_leaderboard",
    parameters=[
        OpenApiParameter(
            name="challenge_phase_split_pk",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge Phase Split Primary Key",
            required=True,
        ),
    ],
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="",
            response={
                "type": "object",
                "properties": {
                    "count": {
                        "type": "string",
                        "description": "Count of values on the leaderboard",
                    },
                    "next": {
                        "type": "string",
                        "description": "URL of next page of results",
                    },
                    "previous": {
                        "type": "string",
                        "description": "URL of previous page of results",
                    },
                    "results": {
                        "type": "array",
                        "description": "Array of results object",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Result ID",
                                },
                                "submission__participant_team": {
                                    "type": "string",
                                    "description": "Participant Team ID",
                                },
                                "submission__participant_team__team_name": {
                                    "type": "string",
                                    "description": "Participant Team Name",
                                },
                                "submission__participant_team__team_url": {
                                    "type": "string",
                                    "description": "Participant Team URL",
                                },
                                "submission__is_baseline": {
                                    "type": "boolean",
                                    "description": "Boolean to decide if submission is baseline",
                                },
                                "submission__is_public": {
                                    "type": "boolean",
                                    "description": "Boolean to decide if submission is public",
                                },
                                "challenge_phase_split": {
                                    "type": "string",
                                    "description": "Challenge Phase Split ID",
                                },
                                "result": {
                                    "type": "array",
                                    "description": "Leaderboard Metrics values according to leaderboard schema",
                                    "items": {"type": "string"},
                                },
                                "error": {
                                    "type": "string",
                                    "description": "Error returned for the result",
                                },
                                "leaderboard__schema": {
                                    "type": "object",
                                    "description": "Leaderboard Schema of the corresponding challenge",
                                    "properties": {
                                        "labels": {
                                            "type": "array",
                                            "description": "Labels of leaderboard schema",
                                            "items": {"type": "string"},
                                        },
                                        "default_order_by": {
                                            "type": "string",
                                            "description": "Default ordering label for the leaderboard schema",
                                        },
                                    },
                                },
                                "submission__submitted_at": {
                                    "type": "string",
                                    "description": "Time stamp when submission was submitted at",
                                },
                                "submission__method_name": {
                                    "type": "string",
                                    "description": "Method of submission",
                                },
                                "submission__id": {
                                    "type": "string",
                                    "description": "ID of submission",
                                },
                                "submission__submission_metadata": {
                                    "type": "string",
                                    "description": "Metadata and other info about submission",
                                },
                                "filtering_score": {
                                    "type": "string",
                                    "description": "Default filtering score for results",
                                },
                                "filtering_error": {
                                    "type": "string",
                                    "description": "Default filtering error for results",
                                },
                            },
                        },
                    },
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error message goes here"
        ),
    },
)
@api_view(["GET"])
@throttle_classes([AnonRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_all_entries_on_public_leaderboard(request, challenge_phase_split_pk):
    """
    Returns public/private leaderboard entries to corresponding challenge phase split for a challenge host

    - Arguments:
        ``challenge_phase_split_pk``: Primary key for the challenge phase split for which leaderboard is to be fetched

    - Returns:
        All Leaderboard entry objects in a list

    Below is the sample response returned by the API

    ```
    {
    "count": 1,
    "next": null,
    "previous": null,
    "results": [
        {
            "id": 1,
            "submission__participant_team": 2,
            "submission__participant_team__team_name": "Sanchezview Participant Team",
            "submission__participant_team__team_url": "",
            "submission__is_baseline": true,
            "submission__is_public": true,
            "challenge_phase_split": 1,
            "result": [
                26
            ],
            "error": null,
            "leaderboard__schema": {
                "labels": [
                    "score"
                ],
                "default_order_by": "score"
            },
            "submission__submitted_at": "2021-01-12T10:14:58.764572Z",
            "submission__method_name": "Vernon",
            "submission__id": 10,
            "submission__submission_metadata": null,
            "filtering_score": 26.0,
            "filtering_error": 0
        }
    ]
    }
    ```
    """
    # check if the challenge exists or not
    challenge_phase_split = get_challenge_phase_split_model(
        challenge_phase_split_pk
    )

    challenge_obj = challenge_phase_split.challenge_phase.challenge

    # Allow access only to challenge host
    if not is_user_a_staff_or_host(request.user, challenge_obj.pk):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
    order_by = request.GET.get("order_by")
    (
        response_data,
        http_status_code,
    ) = calculate_distinct_sorted_leaderboard_data(
        request.user,
        challenge_obj,
        challenge_phase_split,
        only_public_entries=False,
        order_by=order_by,
    )
    # The response 400 will be returned if the leaderboard isn't public or
    # `default_order_by` key is missing in leaderboard.
    if http_status_code == status.HTTP_400_BAD_REQUEST:
        return Response(response_data, status=http_status_code)

    paginator, result_page = paginated_queryset(
        response_data, request, pagination_class=StandardResultSetPagination()
    )
    response_data = result_page
    return paginator.get_paginated_response(response_data)


def _compute_remaining_limits(
    phase,
    submissions_done_count,
    submissions_done_this_month_count,
    submissions_done_today_count,
    now,
):
    """Pure-Python logic to compute remaining submission limits for a phase.

    Mirrors the branching in get_remaining_submission_for_a_phase() but
    operates on pre-computed counts so it needs no database access.
    """
    max_submissions_count = phase.max_submissions
    max_submissions_per_month_count = phase.max_submissions_per_month
    max_submissions_per_day_count = phase.max_submissions_per_day

    if submissions_done_count >= max_submissions_count:
        return {
            "message": "You have exhausted maximum submission limit!",
            "submission_limit_exceeded": True,
        }

    if submissions_done_this_month_count >= max_submissions_per_month_count:
        next_month_start = (now + datetime.timedelta(days=30)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        remaining_time = next_month_start - now
        if submissions_done_today_count >= max_submissions_per_day_count:
            return {
                "message": "Both daily and monthly submission limits are exhausted!",
                "remaining_time": remaining_time,
            }
        return {
            "message": "You have exhausted this month's submission limit!",
            "remaining_time": remaining_time,
        }

    if submissions_done_today_count >= max_submissions_per_day_count:
        tomorrow = now + datetime.timedelta(1)
        midnight = tomorrow.replace(hour=0, minute=0, second=0)
        remaining_time = midnight - now
        return {
            "message": "You have exhausted today's submission limit!",
            "remaining_time": remaining_time,
        }

    remaining_submission_count = max_submissions_count - submissions_done_count
    remaining_submissions_this_month_count = (
        max_submissions_per_month_count - submissions_done_this_month_count
    )
    remaining_submissions_today_count = (
        max_submissions_per_day_count - submissions_done_today_count
    )
    remaining_submissions_this_month_count = min(
        remaining_submission_count, remaining_submissions_this_month_count
    )
    remaining_submissions_today_count = min(
        remaining_submissions_this_month_count,
        remaining_submissions_today_count,
    )
    return {
        "remaining_submissions_this_month_count": remaining_submissions_this_month_count,
        "remaining_submissions_today_count": remaining_submissions_today_count,
        "remaining_submissions_count": remaining_submission_count,
    }


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_remaining_submissions(request, challenge_pk):
    """
    API to get the number of remaining submission for all phases.
    Below is the sample response returned by the API

    {
        "participant_team": "Sample_Participant_Team",
        "participant_team_id": 2,
        "phases": [
            {
                "id": 1,
                "slug": "megan-phase-1",
                "name": "Megan Phase",
                "start_date": "2018-10-28T14:22:53.022639Z",
                "end_date": "2020-06-19T14:22:53.022660Z",
                "limits": {
                    "remaining_submissions_this_month_count": 9,
                    "remaining_submissions_today_count": 5,
                    "remaining_submissions_count": 29
                }
            },
            {
                "id": 2,
                "slug": "molly-phase-2",
                "name": "Molly Phase",
                "start_date": "2018-10-28T14:22:53Z",
                "end_date": "2020-06-19T14:22:53Z",
                "limits": {
                    "message": "You have exhausted this month's submission limit!",
                    "remaining_time": "1481076.929224"  // remaining_time is in seconds
                }
            }
        ]
    }
    """
    phases_data = {}
    challenge = get_challenge_model(challenge_pk)

    participant_team = get_participant_team_of_user_for_a_challenge(
        request.user, challenge_pk
    )
    if not participant_team:
        response_data = {"error": "You haven't participated in the challenge"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    challenge_phases = ChallengePhase.objects.filter(
        challenge=challenge
    ).order_by("pk")
    if not is_user_a_host_of_challenge(request.user, challenge_pk):
        challenge_phases = challenge_phases.filter(is_public=True)
    challenge_phases = list(challenge_phases)

    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # Aggregate from the submission side instead of annotating the phase
    # queryset. Annotating phases emits a LEFT JOIN whose only join predicate
    # is challenge_phase_id, so the participant_team check ends up inside
    # FILTER (WHERE ...) and is applied during aggregation, not to prune the
    # join. Postgres therefore reads every submission of the challenge to
    # count the handful belonging to one team. Driving the query from
    # submission puts participant_team_id in the WHERE clause, where its index
    # narrows the scan to this team's rows before any grouping happens.
    phase_counts = (
        Submission.objects.filter(
            participant_team=participant_team,
            challenge_phase_id__in=[phase.pk for phase in challenge_phases],
        )
        .exclude(status__in=submission_status_to_exclude)
        .values("challenge_phase_id")
        .annotate(
            submissions_count=Count("id"),
            submissions_this_month_count=Count(
                "id", filter=Q(submitted_at__gte=month_start)
            ),
            submissions_today_count=Count(
                "id", filter=Q(submitted_at__gte=today_start)
            ),
        )
    )
    counts_by_phase_id = {
        row["challenge_phase_id"]: row for row in phase_counts
    }

    phase_data_list = []
    for phase in challenge_phases:
        counts = counts_by_phase_id.get(phase.pk, {})
        limits = _compute_remaining_limits(
            phase,
            counts.get("submissions_count", 0),
            counts.get("submissions_this_month_count", 0),
            counts.get("submissions_today_count", 0),
            now,
        )
        phase_data_list.append(
            RemainingSubmissionDataSerializer(
                phase, context={"limits": limits}
            ).data
        )

    phases_data["phases"] = phase_data_list
    phases_data["participant_team"] = participant_team.team_name
    phases_data["participant_team_id"] = participant_team.id
    return Response(phases_data, status=status.HTTP_200_OK)


@api_view(["GET", "DELETE"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_submission_by_pk(request, submission_id):
    """
    API endpoint to fetch the details of a submission.
    Only the submission owner or the challenge hosts are allowed.
    """
    try:
        submission = Submission.objects.get(pk=submission_id)
    except Submission.DoesNotExist:
        response_data = {
            "error": "Submission {} does not exist".format(submission_id)
        }
        return Response(response_data, status=status.HTTP_404_NOT_FOUND)

    host_team = submission.challenge_phase.challenge.creator
    is_host = is_user_part_of_host_team(request.user, host_team)
    if request.user.id == submission.created_by_id or is_host:
        if request.method == "GET":
            challenge = submission.challenge_phase.challenge
            metadata_only = is_host and requests_code_upload_metadata(
                request, challenge
            )
            # Older remote workers forward all fields to the evaluator.
            omit_downloads = metadata_only or (
                is_host
                and challenge.remote_evaluation
                and not supports_private_files(request)
            )
            serializer = SubmissionSerializer(
                submission,
                context={"request": request, "omit_downloads": omit_downloads},
            )
            response_data = serializer.data
            if metadata_only:
                response_data["awaiting_scoring"] = bool(
                    challenge.is_static_dataset_code_upload
                    and submission.status == Submission.RUNNING
                    and submission.submission_input_file
                )
            elif is_host and supports_private_files(request):
                response_data["evaluation_attempt"] = (
                    submission.evaluation_attempt
                )
            return Response(
                response_data, headers={"Cache-Control": "private, no-store"}
            )

        elif request.method == "DELETE":
            submission.ignore_submission = True
            submission.save(update_fields=["ignore_submission", "modified_at"])
            serializer = SubmissionSerializer(
                submission, context={"request": request}
            )
            return Response(serializer.data)
    response_data = {
        "error": "Sorry, you are not authorized to access this submission."
    }
    return Response(response_data, status=status.HTTP_401_UNAUTHORIZED)


@extend_schema(
    methods=["PUT"],
    operation_id="update_submission",
    parameters=[
        OpenApiParameter(
            name="challenge_pk",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
    ],
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "challenge_phase": {
                    "type": "string",
                    "description": "Challenge Phase ID",
                },
                "submission": {
                    "type": "string",
                    "description": "Submission ID",
                },
                "stdout": {
                    "type": "string",
                    "description": "Submission output file content",
                },
                "stderr": {
                    "type": "string",
                    "description": "Submission error file content",
                },
                "submission_status": {
                    "type": "string",
                    "description": "Final status of submission (can take one of these values): CANCELLED/FAILED/FINISHED",
                },
                "result": {
                    "type": "array",
                    "description": "Submission results in array format. API will throw an error if any split and/or metric is missing",
                    "items": {
                        "type": "object",
                        "properties": {
                            "split1": {
                                "type": "string",
                                "description": "dataset split 1 codename",
                            },
                            "show_to_participant": {
                                "type": "boolean",
                                "description": "Boolean to decide if the results are shown to participant or not",
                            },
                            "accuracies": {
                                "type": "object",
                                "description": "Accuracies on different metrics",
                                "properties": {
                                    "metric1": {
                                        "type": "number",
                                        "description": "Numeric accuracy on metric 1",
                                    },
                                    "metric2": {
                                        "type": "number",
                                        "description": "Numeric accuracy on metric 2",
                                    },
                                },
                            },
                        },
                    },
                },
                "metadata": {
                    "type": "object",
                    "description": "It contains the metadata related to submission (only visible to challenge hosts)",
                    "properties": {
                        "foo": {
                            "type": "string",
                            "description": "Some data relevant to key",
                        }
                    },
                },
            },
        },
    },
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Submission result has been successfully updated",
            response={
                "type": "object",
                "properties": {
                    "success": {
                        "type": "string",
                        "description": "Submission result has been successfully updated",
                    }
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error message goes here",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@extend_schema(
    methods=["PATCH"],
    operation_id="update_submission",
    parameters=[
        OpenApiParameter(
            name="challenge_pk",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
    ],
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "submission": {
                    "type": "string",
                    "description": "Submission ID",
                },
                "job_name": {
                    "type": "string",
                    "description": "Job name for the running submission",
                },
                "submission_status": {
                    "type": "string",
                    "description": "Updated status of submission from submitted i.e. RUNNING",
                },
                "submission_time_limit": {
                    "type": "integer",
                    "description": (
                        "Optional: the time limit in seconds of the Job "
                        "being reported, as the worker created it. Without "
                        "it, EvalAI uses the limit recorded when the Job was "
                        "queued, or else pads the challenge's time limit."
                    ),
                },
            },
        },
    },
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Updated submission data",
            response={
                "type": "object",
                "properties": {
                    "updated_submission_data": {
                        "type": "object",
                        "description": "The updated submission data after the patch request",
                    },
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error message goes here",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@api_view(["PUT", "PATCH"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def update_submission(request, challenge_pk):
    """
    API endpoint to update submission related attributes

    Query Parameters:

     - ``challenge_phase``: challenge phase id, e.g. 123 (**required**)
     - ``submission``: submission id, e.g. 123 (**required**)
     - ``stdout``: Stdout after evaluation, e.g. "Evaluation completed in 2 minutes" (**required**)
     - ``stderr``: Stderr after evaluation, e.g. "Failed due to incorrect file format" (**required**)
     - ``environment_log``: Environment error after evaluation, e.g. "Failed due to attempted action being invalid" (**code upload challenge only**)
     - ``submission_status``: Status of submission after evaluation
        (can take one of the following values: `FINISHED`/`CANCELLED`/`FAILED`), e.g. FINISHED (**required**)
     - ``result``: contains accuracies for each metric, (**required**) e.g.
            [
                {
                    "split": "split1-codename",
                    "show_to_participant": True,
                    "accuracies": {
                        "metric1": 90
                    }
                },
                {
                    "split": "split2-codename",
                    "show_to_participant": False,
                    "accuracies": {
                        "metric1": 50,
                        "metric2": 40
                    }
                }
            ]
     - ``metadata``: Contains the metadata related to submission (only visible to challenge hosts) e.g:
            {
                "average-evaluation-time": "5 sec",
                "foo": "bar"
            }
    """
    if not is_user_a_staff(request.user) and not is_user_a_host_of_challenge(
        request.user, challenge_pk
    ):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if request.method == "PUT":
        challenge_phase_pk = request.data.get("challenge_phase")
        submission_pk = request.data.get("submission")
        submission_status = request.data.get("submission_status", "").lower()
        submission_result = request.data.get("result", "")
        metadata = request.data.get("metadata", "")
        submission = get_submission_model(submission_pk)
        # As for PATCH: the host is authorized for the URL's challenge only,
        # and must not change, or learn the Jobs of, another's submission.
        if submission.challenge_phase.challenge_id != int(challenge_pk):
            response_data = {
                "error": "Sorry, you are not authorized to make this request!"
            }
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
        previous_submission_status = submission.status

        public_results = []
        successful_submission = (
            True if submission_status == Submission.FINISHED else False
        )
        if submission_status not in [
            Submission.FAILED,
            Submission.CANCELLED,
            Submission.FINISHED,
        ]:
            response_data = {"error": "Sorry, submission status is invalid"}
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
        # The code-upload worker marks the FAILED it sends when a
        # submission's Job failed or is gone.
        job_failure = (
            submission_status == Submission.FAILED
            and str(request.data.get("job_failure", "")).lower() == "true"
        )

        if successful_submission:
            try:
                results = json.loads(submission_result)
            except (ValueError, TypeError) as exc:
                response_data = {
                    "error": "`result` key contains invalid data with error {}."
                    "Please try again with correct format.".format(str(exc))
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

            leaderboard_data_list = []
            for phase_result in results:
                split = phase_result.get("split")
                accuracies = phase_result.get("accuracies")
                show_to_participant = phase_result.get(
                    "show_to_participant", False
                )
                try:
                    challenge_phase_split = ChallengePhaseSplit.objects.get(
                        challenge_phase__pk=challenge_phase_pk,
                        dataset_split__codename=split,
                    )
                except ChallengePhaseSplit.DoesNotExist:
                    response_data = {
                        "error": "Challenge Phase Split does not exist with phase_id: {} and"
                        "split codename: {}".format(challenge_phase_pk, split)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                leaderboard_metrics = (
                    challenge_phase_split.leaderboard.schema.get("labels")
                )
                missing_metrics = []
                malformed_metrics = []
                for metric, value in accuracies.items():
                    if metric not in leaderboard_metrics:
                        missing_metrics.append(metric)

                    if not (
                        isinstance(value, float) or isinstance(value, int)
                    ):
                        malformed_metrics.append((metric, type(value)))

                if len(missing_metrics):
                    response_data = {
                        "error": "Following metrics are missing in the"
                        "leaderboard data: {}".format(missing_metrics)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                if len(malformed_metrics):
                    response_data = {
                        "error": "Values for following metrics are not of"
                        "float/int: {}".format(malformed_metrics)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                try:
                    leaderboard_data = get_leaderboard_data_model(
                        submission_pk, challenge_phase_split.pk
                    )
                except LeaderboardData.DoesNotExist:
                    leaderboard_data = None

                data = {"result": accuracies}
                if leaderboard_data is not None:
                    serializer = CreateLeaderboardDataSerializer(
                        leaderboard_data,
                        data=data,
                        partial=True,
                        context={
                            "challenge_phase_split": challenge_phase_split,
                            "submission": submission,
                            "request": request,
                        },
                    )
                else:
                    serializer = CreateLeaderboardDataSerializer(
                        data=data,
                        context={
                            "challenge_phase_split": challenge_phase_split,
                            "submission": submission,
                            "request": request,
                        },
                    )
                if serializer.is_valid():
                    leaderboard_data_list.append(serializer)
                else:
                    return Response(
                        serializer.errors, status=status.HTTP_400_BAD_REQUEST
                    )

                # Only after checking if the serializer is valid, append the
                # public split results to results file
                if show_to_participant:
                    public_results.append(accuracies)

        with transaction.atomic():
            # Read the row under a lock, before the uploads: a static upload
            # or a move to an On-Demand Job saved meanwhile is seen here and
            # kept by the save below, and one arriving now waits for this
            # report.
            submission = _locked_worker_submission(request, challenge_pk)
            if successful_submission:
                try:
                    with transaction.atomic():
                        for serializer in leaderboard_data_list:
                            serializer.save()
                except IntegrityError:
                    logger.error(
                        "Failed to update submission_id {} related metadata".format(
                            submission_pk
                        )
                    )
                    response_data = {
                        "error": "Failed to update submission_id {} related metadata".format(
                            submission_pk
                        )
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

            if job_failure:
                # A Job the submission no longer runs as is refused first,
                # whatever the submission's state: the worker then leaves
                # the submission's latest Job, and its message, to the next
                # poll, which reads the submission as it is now.
                failed_job_name = request.data.get("job_name")
                latest_job_name = get_job_that_superseded(
                    submission, failed_job_name
                )
                if latest_job_name:
                    logger.info(
                        "Submission %s now runs as Job %s; ignoring the "
                        "failure of Job %s.",
                        submission.pk,
                        latest_job_name,
                        failed_job_name,
                    )
                    response_data = {
                        "error": "Submission {} now runs as Job {}; the "
                        "failure of Job {} was not applied".format(
                            submission.pk, latest_job_name, failed_job_name
                        )
                    }
                    return Response(
                        response_data, status=status.HTTP_409_CONFLICT
                    )
                if is_job_failure_superseded(submission):
                    logger.info(
                        "Submission %s is %s%s; ignoring its Job's failure.",
                        submission.pk,
                        submission.status,
                        (
                            " with its predictions handed over for scoring"
                            if submission.submission_input_file
                            else ""
                        ),
                    )
                    response_data = {
                        "success": "The submission's outcome no longer "
                        "depends on its Job; the failure was ignored"
                    }
                    return Response(response_data, status=status.HTTP_200_OK)
            log_submission_artifact_upload_context(
                submission,
                "jobs.views.update_submission.put",
            )

            submission.status = submission_status
            submission.completed_at = timezone.now()
            _save_worker_logs(request, submission, include_environment=True)
            submission.submission_result_file.save(
                "submission_result.json",
                ContentFile(str(public_results)),
                save=False,
            )
            submission.submission_metadata_file.save(
                "submission_metadata_file.json",
                ContentFile(str(metadata)),
                save=False,
            )
            submission.save()
        trigger_eks_node_autoscale(
            challenge_pk,
            trigger_source="submission_status_changed",
            submission_pk=submission.id,
            submission_status=submission_status,
            previous_submission_status=previous_submission_status,
        )
        enqueue_submission_artifact_retention_tagging(
            submission,
            [
                submission.stdout_file.name,
                submission.stderr_file.name,
                submission.environment_log_file.name,
                submission.submission_result_file.name,
                submission.submission_metadata_file.name,
            ],
        )
        response_data = {
            "success": "Submission result has been successfully updated"
        }
        return Response(response_data, status=status.HTTP_200_OK)

    if request.method == "PATCH":
        submission_pk = request.data.get("submission")
        submission = get_submission_model(submission_pk)
        # Update submission_input_file for is_static_dataset_code_upload
        # submission evaluation
        if (
            request.FILES.get("submission_input_file")
            and submission.challenge_phase.challenge.is_static_dataset_code_upload
        ):
            # The host is authorized for the URL's challenge only, and the
            # predictions are queued on the submission's own challenge.
            if submission.challenge_phase.challenge_id != int(challenge_pk):
                response_data = {
                    "error": "Sorry, you are not authorized to make this "
                    "request!"
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )
            # The row stays locked until the upload is saved, so a second
            # upload, or the worker's report that the Job failed, waits for
            # it and then sees it.
            pending_since = timezone.now()
            with transaction.atomic():
                submission = Submission.objects.select_for_update().get(
                    pk=submission.pk
                )
                if submission.submission_input_file:
                    # Only a run's first upload is scored. A Job runs the
                    # submission again in a new Pod when Kubernetes ended
                    # the previous one, and the sidecar retries an upload
                    # whose response was lost: either can send the
                    # predictions again. A re-run creates a new submission
                    # and a resume clears the file, so a file that is set
                    # belongs to this run. The first upload queued it for
                    # scoring or, if that was not confirmed, the
                    # queue_pending_scoring_messages task does.
                    logger.info(
                        "Submission %s already has its predictions; "
                        "ignoring another upload.",
                        submission.pk,
                    )
                    response_data = SubmissionSerializer(
                        submission, context={"request": request}
                    ).data
                    return Response(response_data, status=status.HTTP_200_OK)
                # Only the predictions are saved: any other field in the
                # request, such as challenge_phase, would change where they
                # are scored.
                serializer = SubmissionSerializer(
                    submission,
                    data={
                        "submission_input_file": request.FILES[
                            "submission_input_file"
                        ]
                    },
                    context={
                        "request": request,
                    },
                    partial=True,
                )
                if not serializer.is_valid():
                    return Response(
                        serializer.errors, status=status.HTTP_400_BAD_REQUEST
                    )
                # Saved with the predictions: their scoring message is
                # pending until queue_for_scoring confirms it.
                serializer.save(scoring_publish_pending_since=pending_since)
            enqueue_submission_artifact_retention_tagging(
                serializer.instance,
                [serializer.instance.submission_input_file.name],
            )
            try:
                queue_for_scoring(submission, pending_since)
            except Exception:
                # The predictions are accepted: the
                # queue_pending_scoring_messages task queues them.
                logger.exception(
                    "Could not queue submission %s for scoring; it stays "
                    "pending for the queue_pending_scoring_messages task.",
                    submission.pk,
                )
            trigger_eks_node_autoscale(
                challenge_pk,
                trigger_source="submission_message_republished",
                submission_pk=submission.id,
                submission_status=submission.status,
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        # The host is authorized for the URL's challenge only. A status
        # report for another challenge's submission could otherwise change
        # it, move it to On-Demand on that challenge's capacity, and scale
        # the URL's challenge for it.
        if submission.challenge_phase.challenge_id != int(challenge_pk):
            response_data = {
                "error": "Sorry, you are not authorized to make this request!"
            }
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
        submission_status = request.data.get("submission_status", "").lower()
        job_name = request.data.get("job_name", "").lower()
        if submission_status not in [Submission.QUEUED, Submission.RUNNING]:
            response_data = {"error": "Sorry, submission status is invalid"}
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            submission = _locked_worker_submission(request, challenge_pk)
            jobs = submission.job_name
            previous_submission_status = submission.status
            moved_to_on_demand = is_move_to_on_demand(
                job_name, jobs[-1] if jobs else None
            )
            # The worker's copy of the challenge can be minutes old, so the
            # fallback must still be ready now: checked under a lock that
            # orders this move with a sync that stops moves.
            if moved_to_on_demand and not (
                can_move_to_on_demand(submission, job_name)
                and get_on_demand_fallback_nodegroup(
                    submission.challenge_phase.challenge, lock=True
                )
            ):
                logger.info(
                    "Submission %s is %s on Job %s; refusing to move it to "
                    "On-Demand Job %s.",
                    submission.pk,
                    submission.status,
                    jobs[-1] if jobs else None,
                    job_name,
                )
                response_data = {
                    "error": "The submission is no longer queued or running "
                    "on the Job this move replaces, or its challenge has no "
                    "ready On-Demand fallback nodegroup"
                }
                return Response(response_data, status=status.HTTP_409_CONFLICT)
            if job_name:
                jobs.append(job_name)

            now = timezone.now()
            data = {
                "status": submission_status,
                "started_at": str(now),
                "job_name": jobs,
            }
            serializer = SubmissionSerializer(
                submission,
                data=data,
                partial=True,
                context={"request": request},
            )
            if not serializer.is_valid():
                return Response(
                    serializer.errors, status=status.HTTP_400_BAD_REQUEST
                )
            job_time_limit, job_deadline_at = get_code_upload_job_timing(
                submission_status,
                now,
                request.data.get("submission_time_limit"),
                submission.job_time_limit,
                submission.job_deadline_at,
                submission.challenge_phase.challenge.submission_time_limit,
            )
            save_submission_fields(
                submission,
                {
                    **serializer.validated_data,
                    "job_time_limit": job_time_limit,
                    "job_deadline_at": job_deadline_at,
                },
            )
        trigger_eks_node_autoscale(
            challenge_pk,
            trigger_source=(
                "submission_moved_to_on_demand"
                if moved_to_on_demand
                else "submission_status_changed"
            ),
            submission_pk=submission.id,
            submission_status=submission_status,
            previous_submission_status=previous_submission_status,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema(
    methods=["PUT"],
    operation_id="update_submission",
    parameters=[
        OpenApiParameter(
            name="challenge_pk",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
    ],
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "challenge_phase": {
                    "type": "string",
                    "description": "Challenge Phase ID",
                },
                "submission": {
                    "type": "string",
                    "description": "Submission ID",
                },
                "stdout": {
                    "type": "string",
                    "description": "Submission output file content",
                },
                "stderr": {
                    "type": "string",
                    "description": "Submission error file content",
                },
                "submission_status": {
                    "type": "string",
                    "description": "Final status of submission (can be: CANCELLED/FAILED/FINISHED)",
                },
                "result": {
                    "type": "array",
                    "description": "Submission results in array format. An error is thrown if any split and/or metric is missing",
                    "items": {
                        "type": "object",
                        "properties": {
                            "split1": {
                                "type": "string",
                                "description": "Dataset split 1 codename",
                            },
                            "show_to_participant": {
                                "type": "boolean",
                                "description": "Flag to decide if the results are shown to participants",
                            },
                            "accuracies": {
                                "type": "object",
                                "description": "Accuracies on different metrics",
                                "properties": {
                                    "metric1": {
                                        "type": "number",
                                        "description": "Numeric accuracy on metric 1",
                                    },
                                    "metric2": {
                                        "type": "number",
                                        "description": "Numeric accuracy on metric 2",
                                    },
                                },
                            },
                        },
                    },
                },
                "metadata": {
                    "type": "object",
                    "description": "Metadata related to submission (only visible to challenge hosts)",
                    "properties": {
                        "foo": {
                            "type": "string",
                            "description": "Some data relevant to the key",
                        }
                    },
                },
            },
        }
    },
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Submission result has been successfully updated",
            response={
                "type": "object",
                "properties": {
                    "success": {
                        "type": "string",
                        "description": "Confirmation of successful submission update",
                    },
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error message if submission update fails",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@extend_schema(
    methods=["PATCH"],
    operation_id="update_submission",
    parameters=[
        OpenApiParameter(
            name="challenge_pk",
            location=OpenApiParameter.PATH,
            type=str,
            description="Challenge ID",
            required=True,
        ),
    ],
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "submission": {
                    "type": "string",
                    "description": "Submission ID",
                },
                "job_name": {
                    "type": "string",
                    "description": "Job name for the running submission",
                },
                "submission_status": {
                    "type": "string",
                    "description": "Updated status of submission from submitted (e.g., RUNNING)",
                },
            },
        }
    },
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Submission data successfully updated",
            response={
                "type": "object",
                "properties": {
                    "submission": {
                        "type": "string",
                        "description": "Updated submission ID",
                    },
                    "job_name": {
                        "type": "string",
                        "description": "Job name associated with the running submission",
                    },
                    "submission_status": {
                        "type": "string",
                        "description": "Status of the submission after update",
                    },
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error occurred while updating the submission",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@api_view(["PUT", "PATCH"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def update_partially_evaluated_submission(request, challenge_pk):
    """
    API endpoint to update submission related attributes

    Query Parameters:

     - ``challenge_phase``: challenge phase id, e.g. 123 (**required**)
     - ``submission``: submission id, e.g. 123 (**required**)
     - ``stdout``: Stdout after evaluation, e.g. "Evaluation completed in 2 minutes" (**required**)
     - ``stderr``: Stderr after evaluation, e.g. "Failed due to incorrect file format" (**required**)
     - ``submission_status``: Status of submission after evaluation
        (can take one of the following values: `FINISHED`/`CANCELLED`/`FAILED`/`PARTIALLY_EVALUATED`),
        e.g. FINISHED (**required**)
     - ``result``: contains accuracies for each metric, (**required**) e.g.
            [
                {
                    "split": "split1-codename",
                    "show_to_participant": True,
                    "accuracies": {
                        "metric1": 90
                    }
                },
                {
                    "split": "split2-codename",
                    "show_to_participant": False,
                    "accuracies": {
                        "metric1": 50,
                        "metric2": 40
                    }
                }
            ]
     - ``metadata``: Contains the metadata related to submission (only visible to challenge hosts) e.g:
            {
                "average-evaluation-time": "5 sec",
                "foo": "bar"
            }
    """
    if not is_user_a_host_of_challenge(request.user, challenge_pk):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    submission = _locked_worker_submission(request, challenge_pk)
    if request.method == "PUT":
        challenge_phase_pk = request.data.get("challenge_phase")
        submission_pk = request.data.get("submission")
        submission_status = request.data.get("submission_status", "").lower()
        submission_result = request.data.get("result", "")
        metadata = request.data.get("metadata", "")

        public_results = []
        successful_submission = (
            True
            if (
                submission_status == Submission.FINISHED
                or submission_status == Submission.PARTIALLY_EVALUATED
            )
            else False
        )
        if submission_status not in [
            Submission.FAILED,
            Submission.CANCELLED,
            Submission.FINISHED,
            Submission.PARTIALLY_EVALUATED,
        ]:
            response_data = {"error": "Sorry, submission status is invalid"}
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

        if successful_submission:
            try:
                results = json.loads(submission_result)
            except (ValueError, TypeError) as exc:
                response_data = {
                    "error": "`result` key contains invalid data with error {}."
                    "Please try again with correct format.".format(str(exc))
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

            leaderboard_data_list = []
            for phase_result in results:
                split = phase_result.get("split")
                accuracies = phase_result.get("accuracies")
                show_to_participant = phase_result.get(
                    "show_to_participant", False
                )
                try:
                    challenge_phase_split = ChallengePhaseSplit.objects.get(
                        challenge_phase__pk=challenge_phase_pk,
                        dataset_split__codename=split,
                    )
                except ChallengePhaseSplit.DoesNotExist:
                    response_data = {
                        "error": "Challenge Phase Split does not exist with phase_id: {} and"
                        "split codename: {}".format(challenge_phase_pk, split)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                leaderboard_metrics = (
                    challenge_phase_split.leaderboard.schema.get("labels")
                )
                missing_metrics = []
                malformed_metrics = []
                for metric, value in accuracies.items():
                    if metric not in leaderboard_metrics:
                        missing_metrics.append(metric)

                    if not (
                        isinstance(value, float) or isinstance(value, int)
                    ):
                        malformed_metrics.append((metric, type(value)))

                is_partial_evaluation_phase = challenge_phase_split.challenge_phase.is_partial_submission_evaluation_enabled
                if len(missing_metrics) and not is_partial_evaluation_phase:
                    response_data = {
                        "error": "Following metrics are missing in the"
                        "leaderboard data: {} of challenge phase: {}".format(
                            missing_metrics, challenge_phase_pk
                        )
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                if len(malformed_metrics):
                    response_data = {
                        "error": "Values for following metrics are not of"
                        "float/int: {}".format(malformed_metrics)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                try:
                    leaderboard_data = get_leaderboard_data_model(
                        submission_pk, challenge_phase_split.pk
                    )
                except LeaderboardData.DoesNotExist:
                    leaderboard_data = None

                data = {"result": accuracies}
                if leaderboard_data is not None:
                    serializer = CreateLeaderboardDataSerializer(
                        leaderboard_data,
                        data=data,
                        partial=True,
                        context={
                            "challenge_phase_split": challenge_phase_split,
                            "submission": submission,
                            "request": request,
                        },
                    )
                else:
                    serializer = CreateLeaderboardDataSerializer(
                        data=data,
                        context={
                            "challenge_phase_split": challenge_phase_split,
                            "submission": submission,
                            "request": request,
                        },
                    )
                if serializer.is_valid():
                    leaderboard_data_list.append(serializer)
                else:
                    return Response(
                        serializer.errors, status=status.HTTP_400_BAD_REQUEST
                    )

                # Only after checking if the serializer is valid, append the
                # public split results to results file
                if show_to_participant:
                    public_results.append(accuracies)

            try:
                with transaction.atomic():
                    for serializer in leaderboard_data_list:
                        serializer.save()
            except IntegrityError:
                logger.exception(
                    "Failed to update submission_id {} related metadata".format(
                        submission_pk
                    )
                )
                response_data = {
                    "error": "Failed to update submission_id {} related metadata".format(
                        submission_pk
                    )
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

        log_submission_artifact_upload_context(
            submission,
            "jobs.views.update_partially_evaluated_submission.put",
        )

        submission.status = submission_status
        submission.completed_at = timezone.now()
        _save_worker_logs(request, submission)
        submission.submission_result_file.save(
            "submission_result.json",
            ContentFile(str(public_results)),
            save=False,
        )
        submission.submission_metadata_file.save(
            "submission_metadata_file.json",
            ContentFile(str(metadata)),
            save=False,
        )
        submission.save(
            update_fields=[
                "status",
                "completed_at",
                "modified_at",
                "stdout_file",
                "stderr_file",
                "submission_result_file",
                "submission_metadata_file",
            ]
        )
        enqueue_submission_artifact_retention_tagging(
            submission,
            [
                submission.stdout_file.name,
                submission.stderr_file.name,
                submission.submission_result_file.name,
                submission.submission_metadata_file.name,
            ],
        )
        response_data = {
            "success": "Submission result has been successfully updated"
        }
        return Response(response_data, status=status.HTTP_200_OK)

    if request.method == "PATCH":
        submission_pk = request.data.get("submission")
        submission_status = request.data.get("submission_status", "").lower()
        job_name = request.data.get("job_name", "").lower()
        jobs = submission.job_name
        if job_name:
            submission.job_name = [*(jobs or []), job_name]
        if submission_status not in [
            Submission.RUNNING,
            Submission.PARTIALLY_EVALUATED,
            Submission.FINISHED,
        ]:
            response_data = {"error": "Sorry, submission status is invalid"}
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

        if submission_status == Submission.RUNNING:
            data = {
                "status": submission_status,
                "started_at": str(timezone.now()),
            }
            if job_name:
                data["job_name"] = submission.job_name
            serializer = SubmissionSerializer(
                submission,
                data=data,
                partial=True,
                context={"request": request},
            )
            if serializer.is_valid():
                save_submission_fields(submission, serializer.validated_data)
                return Response(serializer.data, status=status.HTTP_200_OK)
            else:
                return Response(
                    serializer.errors, status=status.HTTP_400_BAD_REQUEST
                )
        elif (
            submission_status == Submission.PARTIALLY_EVALUATED
            or submission_status == Submission.FINISHED
        ):
            challenge_phase_pk = request.data.get("challenge_phase")
            submission_result = request.data.get("result", "")

            try:
                results = json.loads(submission_result)
            except (ValueError, TypeError) as exc:
                response_data = {
                    "error": "`result` key contains invalid data with error {}."
                    "Please try again with correct format.".format(str(exc))
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

            public_results = []
            leaderboard_data_list = []
            for phase_result in results:
                split = phase_result.get("split")
                accuracies = phase_result.get("accuracies")
                show_to_participant = phase_result.get(
                    "show_to_participant", False
                )
                try:
                    challenge_phase_split = ChallengePhaseSplit.objects.get(
                        challenge_phase__pk=challenge_phase_pk,
                        dataset_split__codename=split,
                    )
                except ChallengePhaseSplit.DoesNotExist:
                    response_data = {
                        "error": "Challenge Phase Split does not exist with phase_id: {} and"
                        "split codename: {}".format(challenge_phase_pk, split)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                try:
                    leaderboard_data = get_leaderboard_data_model(
                        submission_pk, challenge_phase_split.pk
                    )
                except LeaderboardData.DoesNotExist:
                    response_data = {
                        "error": "Leaderboard Data does not exist with phase_id: {} and"
                        "submission id: {}".format(
                            challenge_phase_pk, submission_pk
                        )
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                updated_result = leaderboard_data.result
                leaderboard_metrics = (
                    challenge_phase_split.leaderboard.schema.get("labels")
                )
                missing_metrics = []
                malformed_metrics = []
                for metric, value in accuracies.items():
                    if metric not in leaderboard_metrics:
                        missing_metrics.append(metric)

                    if not (
                        isinstance(value, float) or isinstance(value, int)
                    ):
                        malformed_metrics.append((metric, type(value)))
                    updated_result[metric] = value

                is_partial_evaluation_phase = challenge_phase_split.challenge_phase.is_partial_submission_evaluation_enabled
                if len(missing_metrics) and not is_partial_evaluation_phase:
                    response_data = {
                        "error": "Following metrics are missing in the"
                        "leaderboard data: {} of challenge phase: {}".format(
                            missing_metrics, challenge_phase_pk
                        )
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                if len(malformed_metrics):
                    response_data = {
                        "error": "Values for following metrics are not of"
                        "float/int: {}".format(malformed_metrics)
                    }
                    return Response(
                        response_data, status=status.HTTP_400_BAD_REQUEST
                    )

                data = {"result": updated_result}
                serializer = CreateLeaderboardDataSerializer(
                    leaderboard_data,
                    data=data,
                    partial=True,
                    context={
                        "challenge_phase_split": challenge_phase_split,
                        "submission": submission,
                        "request": request,
                    },
                )
                if serializer.is_valid():
                    leaderboard_data_list.append(serializer)
                else:
                    return Response(
                        serializer.errors, status=status.HTTP_400_BAD_REQUEST
                    )

                # Only after checking if the serializer is valid, append the
                # public split results to results file
                if show_to_participant:
                    public_results.append(accuracies)

            try:
                with transaction.atomic():
                    for serializer in leaderboard_data_list:
                        serializer.save()
            except IntegrityError:
                logger.exception(
                    "Failed to update submission_id {} related metadata".format(
                        submission_pk
                    )
                )
                response_data = {
                    "error": "Failed to update submission_id {} related metadata".format(
                        submission_pk
                    )
                }
                return Response(
                    response_data, status=status.HTTP_400_BAD_REQUEST
                )

            log_submission_artifact_upload_context(
                submission,
                "jobs.views.update_partially_evaluated_submission.patch_to_finished",
            )

            submission.status = submission_status
            submission.completed_at = timezone.now()
            _save_worker_logs(request, submission)
            submission.submission_result_file.save(
                "submission_result.json",
                ContentFile(str(public_results)),
                save=False,
            )
            fields = [
                "status",
                "completed_at",
                "modified_at",
                "stdout_file",
                "stderr_file",
                "submission_result_file",
            ]
            if job_name:
                fields.append("job_name")
            submission.save(update_fields=fields)
            enqueue_submission_artifact_retention_tagging(
                submission,
                [
                    submission.stdout_file.name,
                    submission.stderr_file.name,
                    submission.submission_result_file.name,
                ],
            )
            response_data = {
                "success": "Submission result has been successfully updated"
            }
            return Response(response_data, status=status.HTTP_200_OK)
        response_data = {"error": "Sorry, submission status is invalid"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def re_run_submission(request, submission_pk):
    """
    API endpoint to re-run a submission.
    Only challenge host has access to this endpoint by default.
    Participants can submit if the challenge allows.
    """
    try:
        submission = Submission.objects.get(pk=submission_pk)
    except Submission.DoesNotExist:
        response_data = {
            "error": "Submission {} does not exist".format(submission_pk)
        }
        return Response(response_data, status=status.HTTP_404_NOT_FOUND)

    if submission.ignore_submission:
        response_data = {"error": "Deleted submissions can't be re-run"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    # get the challenge and challenge phase object
    challenge_phase = submission.challenge_phase
    challenge = challenge_phase.challenge

    if (
        not challenge.allow_participants_resubmissions
        and not is_user_a_staff_or_host(request.user, challenge.pk)
    ):
        response_data = {
            "error": "Only challenge hosts or admins are allowed to re-run a submission"
        }
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    if not challenge.is_active:
        response_data = {
            "error": "Challenge {} is not active".format(challenge.title)
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    with submission_publication():
        dispatch = prepare_submission_dispatch(challenge)
        if dispatch is None:
            return workers_updating_response()

        message = handle_submission_rerun(submission, Submission.CANCELLED)
        publish_submission_message(message, **dispatch)
    trigger_eks_node_autoscale(
        challenge.pk,
        trigger_source="submission_created",
        submission_pk=message.get("submission_pk"),
        submission_status=Submission.SUBMITTED,
    )
    response_data = {
        "success": "Submission is successfully submitted for re-running"
    }
    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def resume_submission(request, submission_pk):
    """
    API endpoint to resume a submission from failed or partially evaluated state.
    Only challenge host has access to this endpoint.
    """
    try:
        submission = Submission.objects.get(pk=submission_pk)
    except Submission.DoesNotExist:
        response_data = {
            "error": "Submission {} does not exist".format(submission_pk)
        }
        return Response(response_data, status=status.HTTP_404_NOT_FOUND)

    if submission.ignore_submission:
        response_data = {"error": "Deleted submissions can't be resumed"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if submission.status != Submission.FAILED:
        response_data = {"error": "Only failed submissions can be resumed"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if submission.status == Submission.RESUMING:
        response_data = {"error": "Submission is already resumed"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    # get the challenge and challenge phase object
    challenge_phase = submission.challenge_phase
    challenge = challenge_phase.challenge

    if (
        not challenge.allow_participants_resubmissions
        and not is_user_a_host_of_challenge(request.user, challenge.pk)
    ):
        response_data = {
            "error": "Only challenge hosts are allowed to resume a submission"
        }
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    if not challenge.is_active:
        response_data = {
            "error": "Challenge {} is not active".format(challenge.title)
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    if not challenge.remote_evaluation:
        response_data = {
            "error": "Challenge {} is not remote. Resuming is only supported for remote challenges.".format(
                challenge.title
            )
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    if not challenge.allow_resuming_submissions:
        response_data = {
            "error": "Challenge {} does not allow resuming submissions.".format(
                challenge.title
            )
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    with submission_publication():
        dispatch = prepare_submission_dispatch(challenge)
        if dispatch is None:
            return workers_updating_response()

        with transaction.atomic():
            locked_challenge = Challenge.objects.select_for_update().get(
                pk=challenge.pk
            )
            if (
                locked_challenge.is_endpoint_evaluation
                or not locked_challenge.remote_evaluation
            ):
                return Response(
                    {
                        "error": "Challenge evaluation mode has changed. Please retry."
                    },
                    status=status.HTTP_406_NOT_ACCEPTABLE,
                )
            previous_submission_status = submission.status
            message = handle_submission_resume(submission, Submission.RESUMING)
        publish_submission_message(message, **dispatch)
    trigger_eks_node_autoscale(
        challenge.pk,
        trigger_source="submission_status_changed",
        submission_pk=submission.pk,
        submission_status=Submission.RESUMING,
        previous_submission_status=previous_submission_status,
    )
    response_data = {"success": "Submission is successfully resumed"}
    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_submissions_for_challenge(request, challenge_pk):

    challenge = get_challenge_model(challenge_pk)

    if not is_user_a_staff(request.user) and not is_user_a_host_of_challenge(
        request.user, challenge.id
    ):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    submission_status = request.query_params.get("status", None)
    submitted_after = request.query_params.get("submitted_after", None)
    submitted_before = request.query_params.get("submitted_before", None)

    valid_submission_status = [
        Submission.SUBMITTED,
        Submission.RUNNING,
        Submission.QUEUED,
        Submission.RESUMING,
        Submission.FAILED,
        Submission.CANCELLED,
        Submission.FINISHED,
        Submission.SUBMITTING,
    ]
    if submission_status and submission_status not in valid_submission_status:
        response_data = {
            "error": "Invalid submission status {}".format(submission_status)
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    # expected format: YYYY-MM-DDTHH:MM:SSZ
    if submitted_after:
        submitted_after = dateparse.parse_datetime(submitted_after)
        if not submitted_after:
            response_data = {
                "error": "Invalid datetime format for 'submitted_after'"
            }
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if submitted_before:
        submitted_before = dateparse.parse_datetime(submitted_before)
        if not submitted_before:
            response_data = {
                "error": "Invalid datetime format for 'submitted_before'"
            }
            return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
    submissions_done_in_challenge = Submission.objects.filter(
        challenge_phase__challenge=challenge.id
    )

    if submission_status:
        submissions_done_in_challenge = submissions_done_in_challenge.filter(
            status=submission_status
        )

    if submitted_after:
        submissions_done_in_challenge = submissions_done_in_challenge.filter(
            submitted_at__gt=submitted_after
        )

    if submitted_before:
        submissions_done_in_challenge = submissions_done_in_challenge.filter(
            submitted_at__lt=submitted_before
        )

    serializer = SubmissionSerializer(
        submissions_done_in_challenge, many=True, context={"request": request}
    )

    return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema(
    methods=["GET"],
    operation_id="get_submission_message_from_queue",
    parameters=[
        OpenApiParameter(
            name="queue_name",
            location=OpenApiParameter.PATH,
            type=str,
            description="Queue Name",
            required=True,
        ),
    ],
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Successfully fetched the message from the queue",
            response={
                "type": "object",
                "properties": {
                    "body": {
                        "type": "object",
                        "description": "SQS message queue dict object",
                        "properties": {
                            "challenge_pk": {
                                "type": "integer",
                                "description": "Primary key for the challenge in the database",
                            },
                            "phase_pk": {
                                "type": "integer",
                                "description": "Primary key for the challenge phase in the database",
                            },
                            "submission_pk": {
                                "type": "integer",
                                "description": "Primary key for the submission in the database",
                            },
                            "submitted_image_uri": {
                                "type": "string",
                                "description": "The AWS ECR URL for the pushed docker image in docker-based challenges",
                            },
                        },
                    },
                    "receipt_handle": {
                        "type": "string",
                        "description": "SQS message receipt handle",
                    },
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error occurred while fetching the message",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@api_view(["GET"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_submission_message_from_queue(request, queue_name):
    """
    API to fetch submission message from AWS SQS queue.

    - Arguments:
        ``queue_name``: AWS SQS queue name

    - Returns:
        ``body``: The message body content as a key-value pair
        ``receipt_handle``: The message receipt handle
    """
    try:
        challenge = Challenge.objects.get(queue=queue_name)  # noqa
    except Challenge.DoesNotExist:
        response_data = {
            "error": "Challenge with queue name {} does not exist".format(
                queue_name
            )
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if not is_user_a_host_of_challenge(request.user, challenge.pk):
        response_data = {
            "error": "Sorry, you are not authorized to access this resource"
        }
        return Response(response_data, status=status.HTTP_401_UNAUTHORIZED)

    if (
        challenge.remote_evaluation
        and not supports_private_files(request)
        and not requests_code_upload_metadata(request, challenge)
    ):
        # Leave jobs available for an upgraded worker during rolling deploys.
        return Response(
            {"error": "Upgrade the remote worker before fetching jobs."},
            status=status.HTTP_409_CONFLICT,
        )
    queue = get_or_create_sqs_queue(queue_name, challenge)
    try:
        messages = queue.receive_messages()
        if len(messages):
            message_receipt_handle = messages[0].receipt_handle
            message_body = json.loads(messages[0].body)
            logger.info(
                "A submission is received with pk {}".format(
                    message_body.get("submission_pk")
                )
            )
        else:
            logger.info("No submission received")
            message_receipt_handle = None
            message_body = None

        response_data = {
            "body": message_body,
            "receipt_handle": message_receipt_handle,
        }
        return Response(response_data, status=status.HTTP_200_OK)
    except botocore.exceptions.ClientError as ex:
        response_data = {"error": ex}
        logger.exception("Exception raised: {}".format(ex))
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)


@extend_schema(
    methods=["POST"],
    operation_id="delete_submission_message_from_queue",
    parameters=[
        OpenApiParameter(
            name="queue_name",
            location=OpenApiParameter.PATH,
            type=str,
            description="Queue Name",
            required=True,
        ),
    ],
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "receipt_handle": {
                    "type": "string",
                    "description": "Receipt handle for the message to be deleted",
                },
            },
        }
    },
    responses={
        status.HTTP_200_OK: OpenApiResponse(
            description="Message deleted successfully from the queue",
            response={
                "type": "object",
                "properties": {
                    "success": {
                        "type": "string",
                        "description": "Message deletion confirmation",
                    }
                },
            },
        ),
        status.HTTP_400_BAD_REQUEST: OpenApiResponse(
            description="Error message goes here",
            response={
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Error message"}
                },
            },
        ),
    },
)
@api_view(["POST"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def delete_submission_message_from_queue(request, queue_name):
    """
    API to delete submission message from AWS SQS queue

    - Arguments:
        ``queue_name``  -- The unique authentication token provided by challenge hosts

    - Request Body:
        ``receipt_handle`` -- The receipt handle of the message to be deleted
    """
    try:
        challenge = Challenge.objects.get(queue=queue_name)
    except Challenge.DoesNotExist:
        response_data = {
            "error": "Challenge with queue name {} does not exists".format(
                queue_name
            )
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    challenge_pk = challenge.pk
    receipt_handle = request.data["receipt_handle"]
    if not receipt_handle:
        response_data = {
            "error": "Please add message receipt handle in the body"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if not is_user_a_host_of_challenge(request.user, challenge_pk):
        response_data = {
            "error": "Sorry, you are not authorized to access this resource"
        }
        return Response(response_data, status=status.HTTP_401_UNAUTHORIZED)

    queue = get_or_create_sqs_queue(queue_name, challenge)
    try:
        message = queue.Message(receipt_handle)
        message.delete()
        response_data = {
            "success": "Message deleted successfully from the queue: {}".format(
                queue_name
            )
        }
        return Response(response_data, status=status.HTTP_200_OK)
    except botocore.exceptions.ClientError as ex:
        response_data = {"error": ex}
        logger.exception(
            "SQS message is not deleted due to {}".format(response_data)
        )
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_signed_url_for_submission_related_file(request):
    """Authorize the stored file and re-filter diagnostics on every read."""
    submission, field = resolve_artifact(request.query_params)
    url = submission and ArtifactDownloads(request.user).url(
        request, submission, field
    )
    headers = {"Cache-Control": "private, no-store"}
    deleted = Response(
        {"error": "This file is no longer available."},
        status=status.HTTP_410_GONE,
        headers=headers,
    )
    if url and field not in LOG_FIELDS:
        if stored_file_missing(getattr(submission, field)):
            return deleted
        return Response({"signed_url": url}, headers=headers)
    if url:
        if (
            "submission" not in request.query_params
            and request.query_params.get("delivery") != "filtered"
            and request.query_params.get("download") != "1"
        ):
            return Response(
                {
                    "error": "Use delivery=filtered for log text or download=1 for a file."
                },
                status=status.HTTP_406_NOT_ACCEPTABLE,
                headers=headers,
            )
        text = filtered_log(submission, field)
        if text is not None:
            filename = f"submission-{submission.pk}-{field}.txt"
            if request.query_params.get("download") != "1":
                return Response(
                    {"filename": filename, "log": text}, headers=headers
                )
            response = HttpResponse(
                text, content_type="text/plain; charset=utf-8"
            )
            response["Content-Disposition"] = (
                f'attachment; filename="{filename}"'
            )
            response["Cache-Control"] = headers["Cache-Control"]
            response["X-Content-Type-Options"] = "nosniff"
            return response
        if stored_file_missing(getattr(submission, field)):
            return deleted
    return Response(
        {"error": "Submission file unavailable."},
        status=status.HTTP_404_NOT_FOUND,
        headers=headers,
    )


@api_view(["PATCH"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def update_leaderboard_data(request, leaderboard_data_pk):
    """API endpoint to update a metric in leaderboard data

    Arguments:
        request {HttpRequest} -- The request object
        leaderboard_data_pk {int} -- Primary key from leaderboard data table
    """

    try:
        leaderboard_data = LeaderboardData.objects.get(
            pk=leaderboard_data_pk, is_disabled=False
        )
    except LeaderboardData.DoesNotExist:
        response_data = {"error": "Leaderboard data does not exist"}
        return Response(response_data, status=status.HTTP_404_NOT_FOUND)

    challenge = (
        leaderboard_data.challenge_phase_split.challenge_phase.challenge
    )

    if not is_user_a_host_of_challenge(request.user, challenge.pk):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    data = request.data.get("leaderboard_data")
    if data is None:
        response_data = {"error": "leaderboard_data can't be blank"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    try:
        data = json.loads(data)
    except (ValueError, TypeError) as exc:
        response_data = {
            "error": "`leaderboard_data` key contains invalid data with error {}."
            "Please try again with correct format.".format(str(exc))
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
    leaderboard_metrics = leaderboard_data.leaderboard.schema.get("labels")
    missing_metrics = []
    extra_metrics = []
    malformed_metrics = []
    for metric in leaderboard_metrics:
        if metric not in data:
            missing_metrics.append(metric)

    for metric, value in data.items():
        if metric not in leaderboard_metrics:
            extra_metrics.append(metric)

        if not (isinstance(value, float) or isinstance(value, int)):
            malformed_metrics.append((metric, type(value)))

    if len(missing_metrics) and len(extra_metrics):
        response_data = {
            "error": "Following metrics {0} are missing and following metrics are invalid {1} in the "
            "leaderboard data".format(missing_metrics, extra_metrics)
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if len(missing_metrics):
        response_data = {
            "error": "Following metrics are missing in the "
            "leaderboard data: {}".format(missing_metrics)
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if len(extra_metrics):
        response_data = {
            "error": "Following metrics are invalid in the "
            "leaderboard data: {}".format(extra_metrics)
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if len(malformed_metrics):
        response_data = {
            "error": "Values for following metrics are not of"
            "float/int: {}".format(malformed_metrics)
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)
    result = {"result": data}
    serializer = LeaderboardDataSerializer(
        leaderboard_data,
        data=result,
        partial=True,
        context={"request": request},
    )
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_bearer_token(request, challenge_pk):
    """API to generate and return bearer token AWS EKS requests

    Arguments:
        request {HttpRequest} -- The request object
        challenge_pk {int} -- The challenge pk for which bearer token is to be generated

    Returns:
        Response object -- Response object with appropriate response code (200/400/404)
    """
    challenge = get_challenge_model(challenge_pk)

    if not is_user_a_host_of_challenge(request.user, challenge.id):
        response_data = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if not challenge.is_docker_based:
        response_data = {
            "error": "The challenge doesn't require uploading Docker images, hence there isn't a need for bearer token."
        }
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    try:
        challenge_evaluation_cluster = ChallengeEvaluationCluster.objects.get(
            challenge=challenge
        )
    except ChallengeEvaluationCluster.DoesNotExist:
        response_data = {
            "error": "Challenge evaluation cluster for the challenge with pk {} does not exist".format(
                challenge.pk
            )
        }
        return Response(response_data, status=status.HTTP_404_NOT_FOUND)

    cluster_name = challenge_evaluation_cluster.name
    bearer_token = generate_aws_eks_bearer_token(cluster_name, challenge)
    response_data = {
        "aws_eks_bearer_token": bearer_token,
        "cluster_name": cluster_name,
    }

    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_github_badge_data(
    request, challenge_phase_split_pk, participant_team_pk
):
    """
    Add API to get data for dynamically generating github badges
    Ref: https://shields.io/endpoint
    Arguments:
        request {HttpRequest} -- The request object
        phase_pk {[int]} -- Challenge phase primary key
        participant_team_pk {[int]} -- Participant team primary key

    Returns:
        {dict} -- A dict which contains keys schemaVersion, label, message and color of badge
    """
    challenge_phase_split = get_challenge_phase_split_model(
        challenge_phase_split_pk
    )
    challenge_obj = challenge_phase_split.challenge_phase.challenge
    data = {"schemaVersion": 1, "label": "EvalAI", "color": "blue"}

    (
        response_data,
        http_status_code,
    ) = calculate_distinct_sorted_leaderboard_data(
        request.user,
        challenge_obj,
        challenge_phase_split,
        only_public_entries=True,
        order_by=None,
    )
    if http_status_code == status.HTTP_400_BAD_REQUEST:
        return Response(response_data, status=http_status_code)

    for idx, team_data in enumerate(response_data):
        if team_data["submission__participant_team"] == int(
            participant_team_pk
        ):
            data["message"] = "{} Rank #{}".format(
                challenge_obj.title, idx + 1
            )
            break
        else:
            data["message"] = challenge_obj.title
    return Response(data, status=http_status_code)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def challenge_phase_submission_count_by_status(request, challenge_phase_pk):
    """
    API for fetching count of submissions by status for a challenge phase

    Arguments:
        request {HttpRequest} -- request object
        challenge_phase_pk {int} -- challenge phase pk

    Returns:
        Response object -- Response object with appropriate response code (200/400/404)
    """
    # check if the challenge phase exists or not
    challenge_phase = get_challenge_phase_model(challenge_phase_pk)

    challenge = challenge_phase.challenge

    if not is_user_a_host_of_challenge(request.user, challenge.pk):
        response_data = {
            "error": "Sorry, you are not authorized to make this request"
        }
        return Response(response_data, status=status.HTTP_401_UNAUTHORIZED)

    submissions = (
        Submission.objects.filter(challenge_phase=challenge_phase)
        .values("status")
        .annotate(count=Count("id"))
    )

    response_data = {"status": submissions}
    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def get_submission_file_presigned_url(request, challenge_phase_pk):
    """
    API to generate a presigned url to upload a submission file

    Arguments:
        request {HttpRequest} -- The request object
        challenge_phase_pk {int} -- Challenge phase primary key
    Returns:
         Response Object -- An object containing the presignd url and submission id, or an error message if some failure occurs
    """
    if settings.DEBUG:
        response_data = {
            "error": "Sorry, this feature is not available in development or test environment."
        }
        return Response(response_data)

    # Check if the challenge phase exists or not
    challenge_phase = get_challenge_phase_model(challenge_phase_pk)

    challenge = challenge_phase.challenge

    if challenge.is_endpoint_evaluation:
        return Response(
            {
                "error": (
                    "Multipart file uploads are not supported for "
                    "endpoint evaluation challenges."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )

    if not challenge.is_active:
        response_data = {"error": "Challenge is not active"}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    # Check if challenge phase is active
    if not challenge_phase.is_active:
        response_data = {
            "error": "Sorry, cannot accept submissions since challenge phase is not active"
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    paused = response_if_submissions_paused(challenge, challenge_phase)
    if paused is not None:
        return paused

    # Check if user is a challenge host or a participant
    is_host = is_user_a_host_of_challenge(request.user, challenge.pk)
    if not is_host:
        # Check if challenge phase is public and accepting solutions
        if not challenge_phase.is_public:
            response_data = {
                "error": "Sorry, cannot accept submissions since challenge phase is not public"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        if not challenge.approved_by_admin:
            response_data = {
                "error": "Challenge is not yet approved by admin."
            }
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        # if allowed email ids list exist, check if the user exist in that list
        # or not
        if challenge_phase.allowed_email_ids:
            if request.user.email not in challenge_phase.allowed_email_ids:
                response_data = {
                    "error": "Sorry, you are not allowed to participate in this challenge phase"
                }
                return Response(
                    response_data, status=status.HTTP_403_FORBIDDEN
                )
        # Ensure worker stack exists for participant submissions
        ensure_workers_for_submission(challenge)
    else:
        # Ensure the worker stack exists for host submissions
        ensure_workers_for_submission(challenge)

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )
    try:
        participant_team = ParticipantTeam.objects.get(pk=participant_team_id)
    except ParticipantTeam.DoesNotExist:
        response_data = {"error": "You haven't participated in the challenge"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    all_participants_email = participant_team.get_all_participants_email()
    for participant_email in all_participants_email:
        if participant_email in challenge.banned_email_ids:
            message = (
                "You're a part of {} team and it has been banned from this challenge. \
            Please contact the challenge host.".format(
                    participant_team.team_name
                )
            )
            response_data = {"error": message}
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    # Fetch the number of submissions under progress.
    submissions_in_progress_status = [
        Submission.SUBMITTED,
        Submission.SUBMITTING,
        Submission.RESUMING,
        Submission.QUEUED,
        Submission.RUNNING,
    ]
    submissions_in_progress = Submission.objects.filter(
        participant_team=participant_team_id,
        challenge_phase=challenge_phase,
        status__in=submissions_in_progress_status,
    ).count()

    if (
        submissions_in_progress
        >= challenge_phase.max_concurrent_submissions_allowed
    ):
        message = "You have {} submissions that are being processed. \
                   Please wait for them to finish and then try again."
        response_data = {"error": message.format(submissions_in_progress)}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    file_ext = os.path.splitext(request.data["file_name"])[-1]
    random_file_name = uuid.uuid4()
    # This file shall be replaced with the one uploaded through the presigned
    # url from the CLI
    input_file = SimpleUploadedFile(
        "{}{}".format(random_file_name, file_ext),
        b"file_content",
        content_type="text/plain",
    )
    submission_data = request.data.copy()

    # A multipart reservation has no completed input to select yet.
    if challenge_phase.is_restricted_to_select_one_submission:
        submission_data["is_public"] = False
    elif (
        submission_data.get("is_public") is None
        or not challenge_phase.leaderboard_public
    ):
        submission_data["is_public"] = challenge_phase.is_submission_public

    submission_data["input_file"] = input_file
    serializer = SubmissionSerializer(
        data=submission_data,
        context={
            "participant_team": participant_team,
            "challenge_phase": challenge_phase,
            "request": request,
        },
    )
    # Set default num of chunks to 1 if num of chunks is not specified
    num_file_chunks = 1
    if request.data.get("num_file_chunks"):
        num_file_chunks = int(request.data["num_file_chunks"])

    response = {}
    if serializer.is_valid():
        submission = reserve_multipart(serializer, challenge_phase)
        try:
            save_multipart_inputs(submission, serializer)
            marker = uuid.uuid4()
            file_key_on_s3 = "{}/{}".format(
                settings.MEDIAFILES_LOCATION, submission.input_file.name
            )
            response = generate_presigned_url_for_multipart_upload(
                file_key_on_s3,
                challenge.pk,
                num_file_chunks,
                upload_marker=marker,
                s3_tags=(
                    build_submission_artifact_s3_tags(submission)
                    if not challenge.use_host_credentials
                    else None
                ),
            )
        except Exception:
            cancel_reservation(submission)
            return Response(
                {"error": "Could not prepare upload."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if response.get("error"):
            cancel_reservation(submission)
            response_data = response
            response = Response(
                response_data, status=status.HTTP_400_BAD_REQUEST
            )
        else:
            if not record_signed_parts(submission, marker):
                return Response(
                    {"error": "Upload is no longer pending."},
                    status=status.HTTP_406_NOT_ACCEPTABLE,
                )
            response_data = {
                "presigned_urls": response.get("presigned_urls"),
                "upload_id": multipart_signer(submission).sign(
                    response["upload_id"]
                ),
                "submission_pk": submission.pk,
            }
            if not submission.is_public:
                response_data.update(deferred_visibility(challenge_phase))
            response = Response(response_data, status=status.HTTP_201_CREATED)
        return response
    response_data = {"error": serializer.errors}
    return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def finish_submission_file_upload(request, challenge_phase_pk, submission_pk):
    """
    API to complete multipart upload of presigned url submission

    Arguments:
        request {HttpRequest} -- The request object
        challenge_phase_pk {int} -- Challenge phase primary key
        submission_pk {int} -- Submission primary key
    Returns:
         Response Object -- An object containing the presignd url and submission id, or an error message if some failure occurs
    """
    if settings.DEBUG:
        response_data = {
            "error": "Sorry, this feature is not available in development or test environment."
        }
        return Response(response_data)

    # Check if the challenge phase exists or not
    challenge_phase = get_challenge_phase_model(challenge_phase_pk)

    challenge = challenge_phase.challenge

    if challenge.is_endpoint_evaluation:
        return Response(
            {
                "error": (
                    "Multipart file uploads are not supported for "
                    "endpoint evaluation challenges."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )

    if not challenge.is_active:
        response_data = {"error": "Challenge is not active"}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    # Check if challenge phase is active
    if not challenge_phase.is_active:
        response_data = {
            "error": "Sorry, cannot accept submissions since challenge phase is not active"
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    paused = response_if_submissions_paused(challenge, challenge_phase)
    if paused is not None:
        return paused

    # Check if user is a challenge host or a participant
    if not is_user_a_host_of_challenge(request.user, challenge.pk):
        # Check if challenge phase is public and accepting solutions
        if not challenge_phase.is_public:
            response_data = {
                "error": "Sorry, cannot accept submissions since challenge phase is not public"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        if not challenge.approved_by_admin:
            response_data = {
                "error": "Challenge is not yet approved by admin."
            }
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        # if allowed email ids list exist, check if the user exist in that list
        # or not
        if challenge_phase.allowed_email_ids:
            if request.user.email not in challenge_phase.allowed_email_ids:
                response_data = {
                    "error": "Sorry, you are not allowed to participate in this challenge phase"
                }
                return Response(
                    response_data, status=status.HTTP_403_FORBIDDEN
                )

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )
    try:
        participant_team = ParticipantTeam.objects.get(pk=participant_team_id)
    except ParticipantTeam.DoesNotExist:
        response_data = {"error": "You haven't participated in the challenge"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    all_participants_email = participant_team.get_all_participants_email()
    for participant_email in all_participants_email:
        if participant_email in challenge.banned_email_ids:
            message = (
                "You're a part of {} team and it has been banned from this challenge. \
            Please contact the challenge host.".format(
                    participant_team.team_name
                )
            )
            response_data = {"error": message}
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    if request.data.get("parts") is None:
        response_data = {"error": "Uploaded file Parts metadata is missing"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    if request.data.get("upload_id") is None:
        response_data = {"error": "Uploaded file UploadId is missing"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    try:
        file_parts = json.loads(request.data["parts"])
        if not isinstance(file_parts, list):
            raise ValueError
    except (TypeError, ValueError):
        return Response(
            {"error": "Invalid upload parts."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    upload_id = request.data["upload_id"]
    response = {}
    try:
        submission = get_submission_model(submission_pk)
        # Same ownership contract as send_submission_message: callers must
        # only finish uploads for their own team's submission in this phase.
        if submission.challenge_phase_id != challenge_phase.pk:
            response_data = {
                "error": "Submission does not belong to this challenge phase"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)
        if submission.participant_team_id != participant_team.pk:
            response_data = {
                "error": (
                    "Submission does not belong to your participant team"
                )
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)
        file_key_on_s3 = "{}/{}".format(
            settings.MEDIAFILES_LOCATION, submission.input_file.name
        )
        try:
            if not isinstance(upload_id, str):
                raise BadSignature
            original_id = multipart_signer(submission).unsign(upload_id)
        except BadSignature:
            recovery = {"error": "Invalid or outdated upload."}
            if submission.status in (
                Submission.SUBMITTED,
                Submission.SUBMITTING,
            ):
                recovery.update(
                    error="Invalid or outdated upload. Cancel this pending submission before starting a new upload.",
                    cancel_url=reverse(
                        "jobs:update_submission_meta",
                        kwargs={
                            "challenge_pk": challenge.pk,
                            "submission_pk": submission.pk,
                        },
                    ),
                )
            return Response(
                recovery,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if submission.status not in (
            Submission.SUBMITTING,
            Submission.SUBMITTED,
        ):
            return Response(
                {"error": "Upload is no longer pending."},
                status=status.HTTP_406_NOT_ACCEPTABLE,
            )
        if submission.multipart_upload_marker:
            bind_multipart_parts(submission, original_id, file_parts)
        data = {}
        if submission.multipart_completed_at is None:
            data = complete_s3_multipart_file_upload(
                file_parts,
                original_id,
                file_key_on_s3,
                challenge.pk,
                upload_marker=submission.multipart_upload_marker,
            )
        if data.get("error"):
            if data.pop("invalid_parts", False):
                release_invalid_parts(submission)
            if data.pop("missing_upload", False):
                # The owner decides whether to give up the reservation.
                data["cancel_url"] = reverse(
                    "jobs:update_submission_meta",
                    kwargs={
                        "challenge_pk": challenge.pk,
                        "submission_pk": submission.pk,
                    },
                )
            response_data = data
            response = Response(
                response_data, status=status.HTTP_400_BAD_REQUEST
            )
        else:
            if (
                submission.status == Submission.SUBMITTING
                and submission.multipart_completed_at is None
                and not Submission.objects.filter(
                    pk=submission.pk,
                    status=Submission.SUBMITTING,
                    multipart_manifest=submission.multipart_manifest,
                ).update(multipart_completed_at=timezone.now())
            ):
                return Response(
                    {"error": "Upload is no longer pending."},
                    status=status.HTTP_406_NOT_ACCEPTABLE,
                )
            response_data = {
                "upload_id": upload_id,
                "submission_pk": submission.pk,
            }
            if not submission.is_public:
                response_data.update(deferred_visibility(challenge_phase))
            response = Response(response_data, status=status.HTTP_201_CREATED)
    except Submission.DoesNotExist:
        response_data = {"error": "Submission does not exist"}
        response = Response(response_data, status=status.HTTP_400_BAD_REQUEST)
    return response


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def send_submission_message(request, challenge_phase_pk, submission_pk):
    """
    API to send a submisison message to the challenge specific SQS queue

    Arguments:
        request {HttpRequest} -- The request object
        challenge_phase_pk {int} -- Challenge phase primary key
        submission_pk {int} -- Submission primary key
    Returns:
         Response Object -- An object containing an empty dict and having a HTTP_200_0k status
    """
    try:
        challenge_phase = get_challenge_phase_model(challenge_phase_pk)
    except ChallengePhase.DoesNotExist:
        response_data = {"error": "Challenge Phase does not exist"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    challenge = challenge_phase.challenge

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )

    if not challenge.is_active:
        response_data = {"error": "Challenge is not active"}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    if not challenge_phase.is_active:
        response_data = {
            "error": "Sorry, cannot accept submissions since challenge phase is not active"
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    paused = response_if_submissions_paused(challenge, challenge_phase)
    if paused is not None:
        return paused

    is_host = is_user_a_host_of_challenge(request.user, challenge.pk)
    if not is_host:
        if not challenge_phase.is_public:
            response_data = {
                "error": "Sorry, cannot accept submissions since challenge phase is not public"
            }
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

        if not challenge.approved_by_admin:
            response_data = {
                "error": "Challenge is not yet approved by admin."
            }
            return Response(
                response_data, status=status.HTTP_406_NOT_ACCEPTABLE
            )

        if challenge_phase.allowed_email_ids:
            if request.user.email not in challenge_phase.allowed_email_ids:
                response_data = {
                    "error": "Sorry, you are not allowed to participate in this challenge phase"
                }
                return Response(
                    response_data, status=status.HTTP_403_FORBIDDEN
                )
        # Ensure worker stack exists for participant submissions
        ensure_workers_for_submission(challenge)
    else:
        # Ensure the worker stack exists for host submissions
        ensure_workers_for_submission(challenge)

    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        request.user, challenge.pk
    )
    try:
        participant_team = ParticipantTeam.objects.get(pk=participant_team_id)
    except ParticipantTeam.DoesNotExist:
        response_data = {"error": "You haven't participated in the challenge"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    all_participants_email = participant_team.get_all_participants_email()
    for participant_email in all_participants_email:
        if participant_email in challenge.banned_email_ids:
            message = (
                "You're a part of {} team and it has been banned from this challenge. \
            Please contact the challenge host.".format(
                    participant_team.team_name
                )
            )
            response_data = {"error": message}
            return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    try:
        submission = get_submission_model(submission_pk)
    except Submission.DoesNotExist:
        response_data = {"error": "Submission does not exist"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    # Reject cross-phase / cross-team enqueue. Without this check any
    # participant of the challenge can publish an arbitrary submission_pk
    # onto this phase's queue; the worker then evaluates that submission
    # under this phase's annotation/script and mutates its status.
    if submission.challenge_phase_id != challenge_phase.pk:
        response_data = {
            "error": "Submission does not belong to this challenge phase"
        }
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    if submission.participant_team_id != participant_team.pk:
        response_data = {
            "error": "Submission does not belong to your participant team"
        }
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    if submission.status == Submission.SUBMITTING:
        since = accept_multipart(submission)
        try:
            queued = queue_downloaded_submission(submission, since)
        except Exception:
            logger.warning(
                "Submission %s accepted for later publication.", submission.pk
            )
            queued = False
        # A rollout-aware publisher explicitly returns False for a deferred
        # delivery. Earlier publishers return None after a successful send.
        return Response(
            {},
            status=status.HTTP_202_ACCEPTED
            if queued is False
            else status.HTTP_200_OK,
        )
    if submission.status != Submission.SUBMITTED:
        return Response(
            {"error": "Upload is no longer pending."},
            status=status.HTTP_406_NOT_ACCEPTABLE,
        )
    if submission.multipart_completed_at is not None:
        # A repeated request must not publish an already accepted upload.
        return Response(
            {},
            status=status.HTTP_202_ACCEPTED
            if submission.scoring_publish_pending_since
            else status.HTTP_200_OK,
        )

    # Older reservations were stored directly as SUBMITTED.
    submission_message = {
        "submission_pk": submission.pk,
        "evaluation_attempt": submission.evaluation_attempt,
        "phase_pk": submission.challenge_phase_id,
        "challenge_pk": challenge.pk,
    }

    with submission_publication():
        dispatch = prepare_submission_dispatch(challenge)
        if dispatch is None:
            return workers_updating_response()
        publish_submission_message(submission_message, **dispatch)
    trigger_eks_node_autoscale(
        challenge.pk,
        trigger_source="submission_created",
        submission_pk=submission.pk,
        submission_status=Submission.SUBMITTED,
    )
    response_data = {}
    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["PATCH"])
@throttle_classes([WorkerRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def update_submission_started_at(request, submission_pk):
    """
    API Endpoint for updating the submission evaluation start time.

    A code-upload Job's init container calls this each time the Job starts a
    Pod. When Kubernetes ended the previous Pod, for example on a reclaimed
    Spot node, the Job runs the submission again in a new Pod, which gets the
    whole time limit from its own start. So when the challenge's host or
    staff, whose token the worker uses, calls this for a submission that is
    already running, the Job's deadline is recorded afresh from now, as a
    "running" report would.

    The start and the deadline are written in one targeted update, and only
    while the submission is still running, rather than by saving the whole
    submission. A status change made meanwhile, such as a host cancelling the
    submission, is never written over. The stale-submission task compares
    modified_at before it fails a submission, so it either sees the new
    deadline or finds the row changed.
    """
    try:
        submission = Submission.objects.get(
            id=submission_pk,
        )
    except Submission.DoesNotExist:
        response_data = {"error": "Submission does not exist"}
        return Response(response_data, status=status.HTTP_403_FORBIDDEN)

    challenge = submission.challenge_phase.challenge
    if not (
        is_user_a_staff(request.user)
        or is_user_a_host_of_challenge(request.user, challenge.pk)
    ):
        # The start time identifies the active evaluation, even for jobs
        # without a deadline. Apply the same check to both update paths.
        return Response(
            {"error": "Submission does not exist"},
            status=status.HTTP_403_FORBIDDEN,
        )

    now = timezone.now()
    refreshed = 0
    if (
        submission.status == Submission.RUNNING
        and submission.job_deadline_at is not None
    ):
        job_time_limit, job_deadline_at = get_code_upload_job_timing(
            Submission.RUNNING,
            now,
            None,
            submission.job_time_limit,
            submission.job_deadline_at,
            challenge.submission_time_limit,
        )
        refreshed = Submission.objects.filter(
            pk=submission.pk, status=Submission.RUNNING
        ).update(
            started_at=now,
            modified_at=now,
            job_time_limit=job_time_limit,
            job_deadline_at=job_deadline_at,
        )
    if not refreshed:
        Submission.objects.filter(pk=submission.pk).update(
            started_at=now, modified_at=now
        )
    submission.refresh_from_db()
    serializer = SubmissionSerializer(submission, context={"request": request})
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(["PATCH"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def update_submission_meta(request, challenge_pk, submission_pk):
    """Apply only role-appropriate actions to a submission in this challenge."""
    host = is_user_a_host_of_challenge(request.user, challenge_pk)
    submissions = Submission.objects.filter(
        pk=submission_pk,
        challenge_phase__challenge_id=challenge_pk,
    )
    if not host:
        teams = active_submission_teams(request.user, challenge_pk)
        submissions = submissions.filter(participant_team__in=teams)
    submission = submissions.select_for_update().first()
    if submission is None:
        return Response(
            {"error": "Submission does not exist"},
            status=status.HTTP_404_NOT_FOUND,
        )
    edit = SubmissionMetadataSerializer(
        submission,
        data=request.data,
        partial=True,
        context={"is_host": host},
    )
    edit.is_valid(raise_exception=True)
    edit.save()
    return Response(
        SubmissionSerializer(submission, context={"request": request}).data
    )
