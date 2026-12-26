"""Success envelopes for original function views without DRF serializer metadata.

The schema covers Django's URL table, including programmatic clients. A schema
entry cannot grant a browser access to that URL. The gateway has its own narrow
allowlist. Reuse the original serializers where possible. For results assembled
by hand, document the stable fields without assuming the user's permissions.
"""

from analytics.serializers import (
    ChallengePhaseSubmissionAnalyticsSerializer,
    ChallengePhaseSubmissionCountSerializer,
)
from challenges import serializers as challenge
from hosts import serializers as host
from jobs import serializers as jobs
from participants import serializers as participant
from rest_framework import serializers
from web import serializers as web

from .api_docs import (
    CHALLENGE,
    DATE,
    FILE,
    FLAG,
    INT,
    LINK,
    MESSAGE,
    OBJ,
    PHASE,
    SPLIT,
    TEAM,
    TEXT,
    many,
    obj,
    page,
)


class PhaseReadSerializer(challenge.ChallengePhaseSerializer):
    is_active = serializers.BooleanField(read_only=True)


class PhaseWriteSerializer(challenge.ChallengePhaseCreateSerializer):
    is_active = serializers.BooleanField(read_only=True)


class AssessmentSerializer(jobs.LeaderboardDataSerializer):
    participant_team_name = serializers.CharField(read_only=True)
    leaderboard_schema = serializers.JSONField(read_only=True)


class MappingSerializer(challenge.PWCChallengeLeaderboardSerializer):
    challenge_id = serializers.IntegerField(read_only=True)
    leaderboard = serializers.ListField(read_only=True)
    leaderboard_decimal_precision = serializers.IntegerField(read_only=True)
    is_leaderboard_order_descending = serializers.BooleanField(read_only=True)


COUNT = {**OBJ, "additionalProperties": INT}
SUBMISSION = obj(
    id=INT,
    submitted_at=DATE,
    status=TEXT,
    method_name=LINK,
    is_public=FLAG,
    participant_team=INT,
    challenge_phase=INT,
)
HOST = obj(id=INT, user=INT, team_name=INT, status=TEXT)
STAR = obj(is_starred=FLAG, count=INT)
ACTION = obj(message=TEXT, action=TEXT)
SUCCESS = obj(success=TEXT)
UPLOAD = obj(file_name=TEXT, num_file_chunks=INT)
PARTS = obj(upload_id=TEXT, parts=many(OBJ))
CSV = {(200, "text/csv"): FILE}
PHASE_LIMITS = obj(
    id=INT,
    name=TEXT,
    slug=TEXT,
    start_date=DATE,
    end_date=DATE,
    limits=obj(
        remaining_submissions_this_month_count=INT,
        remaining_submissions_today_count=INT,
        remaining_submissions_count=INT,
        message=TEXT,
        remaining_time={},
    ),
)
PARTICIPANT_DOWNLOAD = obj(
    participant_teams=many(
        obj(
            team_name=TEXT,
            team_members=many(TEXT),
            team_members_email_ids=many(TEXT),
        )
    ),
    count=INT,
)
LEADERBOARD = obj(id=INT, schema=OBJ)
SPLIT_CONFIG = obj(
    id=INT, challenge_phase=INT, dataset_split=INT, visibility=INT
)
TEAM_EDIT = obj(team_name=TEXT, team_url=TEXT)


def lookup(view, method):
    cls = type(view)
    if cls.__module__ == "nextweb.original" and cls.__name__ == "Restricted":
        cls = cls.__bases__[0]
    # Scope by module as well as name to avoid annotating third-party views.
    return ROUTES.get((cls.__module__, cls.__name__, method))


ROUTES = {}


def register(app, names, method, responses, request=None):
    for name in names.split():
        ROUTES[(app + ".views", name, method)] = (responses, request)


def read(app, names, schema):
    register(app, names, "GET", {200: schema})


def write(app, names, response, body=None, *, method="POST", status=200):
    register(app, names, method, {status: response}, body)


read("accounts", "get_auth_token", obj(token=TEXT, expires_at=DATE))
read("accounts", "refresh_auth_token", obj(token=TEXT))
write("accounts", "disable_user", None)
read("analytics", "get_submission_count", jobs.SubmissionCountSerializer)
read(
    "analytics", "get_participant_team_count", obj(participant_team_count=INT)
)
read("analytics", "get_participant_count", obj(participant_count=INT))
read(
    "analytics",
    "get_challenge_phase_submission_count_by_team",
    ChallengePhaseSubmissionCountSerializer,
)
read(
    "analytics",
    "get_last_submission_time",
    jobs.LastSubmissionDateTimeSerializer,
)
read(
    "analytics",
    "get_challenge_phase_submission_analysis",
    ChallengePhaseSubmissionAnalyticsSerializer,
)
read(
    "analytics",
    "get_last_submission_datetime_analysis",
    obj(
        last_submission_timestamp_in_challenge=DATE,
        last_submission_timestamp_in_challenge_phase={
            **DATE,
            "nullable": True,
        },
        challenge_phase=INT,
        message=TEXT,
    ),
)
register(
    "analytics",
    "download_all_participants",
    "GET",
    {
        **CSV,
        (200, "application/json"): PARTICIPANT_DOWNLOAD,
    },
)

read("web", "our_team", web.TeamSerializer(many=True))
read("web", "contact_us", obj(name=TEXT, email=TEXT))
write("web", "contact_us", MESSAGE, web.ContactSerializer, status=201)
write("web", "subscribe", MESSAGE, web.SubscribeSerializer, status=201)
write("web", "add_team_member", MESSAGE, web.TeamSerializer, status=201)

read("participants", "get_participant_team_challenge_list", page(CHALLENGE))
read("participants", "participant_team_detail", TEAM)
read(
    "participants",
    "get_participant_team_details_for_challenge",
    participant.ParticipantTeamSerializer,
)
read(
    "participants",
    "get_teams_and_corresponding_challenges_for_a_participant",
    obj(challenge_participant_team_list=many(OBJ), datetime_now=DATE),
)
for verb in ("PUT", "PATCH"):
    write(
        "participants",
        "participant_team_detail",
        participant.ParticipantTeamSerializer,
        TEAM_EDIT,
        method=verb,
    )
    write(
        "hosts",
        "challenge_host_detail",
        host.ChallengeHostSerializer,
        host.ChallengeHostSerializer,
        method=verb,
    )
write(
    "participants",
    "delete_participant_from_team remove_self_from_participant_team",
    None,
    method="DELETE",
    status=204,
)
write("participants", "remove_participant_team_from_challenge", None)

read("hosts", "challenge_host_team_list", page(TEAM))
read("hosts", "challenge_host_list", page(HOST))
read("hosts", "challenge_host_detail", host.ChallengeHostSerializer)
write(
    "hosts",
    "challenge_host_team_list create_challenge_host_team",
    host.ChallengeHostTeamSerializer,
    TEAM_EDIT,
    status=201,
)
write(
    "hosts",
    "challenge_host_list",
    host.ChallengeHostSerializer,
    host.ChallengeHostSerializer,
    status=201,
)
write(
    "hosts",
    "challenge_host_detail remove_self_from_challenge_host_team",
    None,
    method="DELETE",
    status=204,
)

read(
    "challenges",
    "challenge_list get_all_challenges get_all_participated_challenges get_challenges_based_on_teams",
    page(CHALLENGE),
)
read("challenges", "challenge_detail get_challenge_by_queue_name", CHALLENGE)
read(
    "challenges",
    "get_participant_teams_for_challenge",
    obj(participant_teams=many(TEAM)),
)
read(
    "challenges",
    "participant_team_detail_for_challenge",
    obj(approved=FLAG, participant_team=TEAM),
)
read("challenges", "challenge_phase_list", page(PHASE))
read(
    "challenges",
    "challenge_phase_detail get_challenge_phase_by_pk get_challenge_phase_by_slug",
    PhaseReadSerializer,
)
read("challenges", "get_challenge_phases_by_challenge_pk", many(PHASE))
read(
    "challenges",
    "get_challenge_phase_environment_url",
    obj(environment_url=TEXT),
)
read("challenges", "challenge_phase_split_list", many(SPLIT))
read(
    "challenges",
    "get_all_challenges_submission_metrics",
    {**OBJ, "additionalProperties": COUNT},
)
read("challenges", "get_challenge_submission_metrics_by_pk", COUNT)
read("challenges", "get_domain_choices", many(many(TEXT)))
read(
    "challenges",
    "get_prizes_by_challenge",
    challenge.ChallengePrizeSerializer(many=True),
)
read(
    "challenges",
    "get_sponsors_by_challenge",
    challenge.ChallengeSponsorSerializer(many=True),
)
read(
    "challenges",
    "get_all_challenge_templates",
    challenge.ChallengeTemplateSerializer(many=True),
)
read("challenges", "pwc_task_dataset", MappingSerializer(many=True))
read("challenges", "get_leaderboard_data", AssessmentSerializer(many=True))
read("challenges", "star_challenge", STAR)
register("challenges", "star_challenge", "POST", {200: STAR, 201: STAR})
register(
    "challenges",
    "request_worker_cleanup",
    "POST",
    {200: obj(status=TEXT), 202: obj(status=TEXT)},
)
read("challenges", "request_challenge_approval_by_pk", MESSAGE)
write("challenges", "challenge_list", CHALLENGE, CHALLENGE, status=201)
write(
    "challenges",
    "challenge_phase_list",
    PHASE,
    PhaseWriteSerializer,
    status=201,
)
for verb in ("PUT", "PATCH"):
    write("challenges", "challenge_detail", CHALLENGE, CHALLENGE, method=verb)
    write(
        "challenges",
        "challenge_phase_detail",
        PHASE,
        PhaseWriteSerializer,
        method=verb,
    )
write(
    "challenges",
    "challenge_detail challenge_phase_detail",
    None,
    method="DELETE",
    status=204,
)
write(
    "challenges",
    "disable_challenge remove_participant_team_from_approved_list",
    None,
    status=204,
)
write("challenges", "deregister_participant_team_from_challenge", SUCCESS)
write(
    "challenges", "add_participant_team_to_approved_list", SUCCESS, status=201
)
write(
    "challenges",
    "pause_challenge_submissions pause_challenge_phase_submissions",
    obj(is_submission_paused=FLAG),
)
write(
    "challenges",
    "invite_users_to_challenge",
    obj(success=TEXT, invalid_emails=many(TEXT)),
    obj(emails=many(TEXT)),
)
write(
    "challenges",
    "update_challenge_tags_and_domain",
    None,
    obj(domain=TEXT, list_tags=many(TEXT)),
    method="PATCH",
)
write(
    "challenges",
    "update_challenge_approval",
    MESSAGE,
    obj(challenge_pk=INT, approved_by_admin=FLAG),
)
write(
    "challenges", "update_challenge_attributes", MESSAGE, obj(challenge_pk=INT)
)
write(
    "challenges",
    "modify_leaderboard_data",
    MESSAGE,
    obj(
        leaderboard=INT,
        submission=INT,
        challenge_phase_split=INT,
        leaderboard_data={},
        is_disabled=FLAG,
    ),
    method="PUT",
)
for resource, schema in (
    ("leaderboard", LEADERBOARD),
    ("dataset_split", challenge.DatasetSplitSerializer),
    ("challenge_phase_split", SPLIT_CONFIG),
):
    read("challenges", "get_or_update_" + resource, schema)
    write(
        "challenges",
        "get_or_update_" + resource,
        schema,
        schema,
        method="PATCH",
    )
    write("challenges", "create_" + resource, schema, schema, status=201)
for verb in ("GET", "POST"):
    register(
        "challenges",
        "download_all_submissions",
        verb,
        CSV,
        OBJ if verb == "POST" else None,
    )
write(
    "challenges",
    "create_challenge_using_zip_file",
    SUCCESS,
    {"multipart/form-data": obj(zip_configuration=FILE, template_id=INT)},
    status=201,
)
write(
    "challenges",
    "validate_challenge_config",
    obj(Success=TEXT),
    obj(GITHUB_REPOSITORY=TEXT),
)
register(
    "challenges",
    "create_or_update_github_challenge",
    "POST",
    {200: obj(Success=TEXT), 201: obj(Success=TEXT)},
    obj(GITHUB_REPOSITORY=TEXT),
)
write(
    "challenges",
    "get_annotation_file_presigned_url",
    obj(presigned_urls=many(TEXT), upload_id=TEXT),
    UPLOAD,
)
register(
    "challenges",
    "finish_annotation_file_upload",
    "POST",
    {200: obj(upload_id=TEXT, challenge_phase_pk=INT), 201: OBJ},
    PARTS,
)

# Operational and queue APIs are internal to the original service.
read(
    "challenges", "get_broker_urls get_broker_url_by_challenge_pk", many(TEXT)
)
read(
    "challenges", "get_aws_credentials_for_participant_team", obj(success=OBJ)
)
read(
    "challenges",
    "get_challenge_evaluation_cluster_details",
    challenge.ChallengeEvaluationClusterSerializer,
)
read("challenges", "get_worker_logs", obj(logs={}))
read("challenges", "get_ec2_instance_details", ACTION)
read(
    "challenges",
    "get_challenge_autoscale_meta",
    obj(
        challenge_pk=INT,
        is_docker_based=FLAG,
        remote_evaluation=FLAG,
        scale_up_cap=INT,
    ),
)
read(
    "challenges",
    "get_challenge_pending_submission_count",
    obj(challenge_pk=INT),
)
read(
    "challenges",
    "get_autoscale_eligible_challenges",
    obj(challenge_pks=many(INT), count=INT),
)
write(
    "challenges",
    "manage_worker delete_ec2_instance_by_challenge_pk manage_ec2_instance",
    ACTION,
    method="PUT",
)
write(
    "challenges",
    "create_ec2_instance_by_challenge_pk",
    ACTION,
    obj(worker_image_url=TEXT, worker_instance_type=TEXT, ec2_storage=INT),
    method="PUT",
)
write(
    "challenges",
    "scale_resources_by_challenge_pk",
    obj(Success=TEXT),
    obj(worker_cpu_cores=INT, worker_memory=INT),
    method="PUT",
)
write(
    "challenges",
    "update_evaluation_module_error",
    MESSAGE,
    obj(evaluation_module_error=TEXT, task_def_arn=TEXT),
    method="PATCH",
)
write(
    "challenges",
    "clear_challenge_worker_state",
    obj(message=TEXT, challenge_pk=INT, workers=INT, task_def_arn=LINK),
)

read(
    "jobs",
    "get_remaining_submissions",
    obj(
        participant_team=TEXT,
        participant_team_id=INT,
        phases=many(PHASE_LIMITS),
    ),
)
read("jobs", "challenge_submission", page(SUBMISSION))
register(
    "jobs",
    "challenge_submission",
    "POST",
    {200: MESSAGE, 201: SUBMISSION},
    {
        "multipart/form-data": obj(
            input_file=FILE, method_name=TEXT, is_public=FLAG
        ),
        "application/json": obj(file_url=TEXT, is_public=FLAG),
    },
)
read("jobs", "get_submission_by_pk", SUBMISSION)
write("jobs", "get_submission_by_pk", SUBMISSION, method="DELETE")
read("jobs", "get_submissions_for_challenge", many(SUBMISSION))
read(
    "jobs", "get_signed_url_for_submission_related_file", obj(signed_url=TEXT)
)
read(
    "jobs",
    "get_bearer_token",
    obj(aws_eks_bearer_token=TEXT, cluster_name=TEXT),
)
read(
    "jobs",
    "get_github_badge_data",
    obj(schemaVersion=INT, label=TEXT, color=TEXT, message=TEXT),
)
read("jobs", "challenge_phase_submission_count_by_status", obj(status={}))
write(
    "jobs",
    "change_submission_data_and_visibility",
    SUBMISSION,
    obj(is_public=FLAG, is_baseline=FLAG),
    method="PATCH",
)
write("jobs", "update_submission_meta", SUBMISSION, OBJ, method="PATCH")
write("jobs", "update_submission_started_at", SUBMISSION, method="PATCH")
write("jobs", "re_run_submission resume_submission", SUCCESS)
write(
    "jobs",
    "update_leaderboard_data",
    AssessmentSerializer,
    obj(leaderboard_data={}),
    method="PATCH",
)
register(
    "jobs",
    "get_submission_file_presigned_url",
    "POST",
    {
        200: obj(presigned_urls=many(TEXT), upload_id=TEXT, submission_pk=INT),
        201: OBJ,
    },
    UPLOAD,
)
register(
    "jobs",
    "finish_submission_file_upload",
    "POST",
    {200: obj(upload_id=TEXT, submission_pk=INT), 201: OBJ},
    PARTS,
)
write("jobs", "send_submission_message", OBJ)
