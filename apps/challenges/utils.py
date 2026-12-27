import json
import logging
import os
import random
import string
import uuid

from base.utils import (
    get_boto3_client,
    get_model_object,
    mock_if_non_prod_aws,
    send_email,
)
from botocore.exceptions import ClientError, ParamValidationError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import EmailValidator
from participants.models import ParticipantTeam

from .models import (
    Challenge,
    ChallengePhase,
    ChallengePhaseSplit,
    ChallengePrize,
    ChallengeSponsor,
    DatasetSplit,
    Leaderboard,
)
from .serializers import ChallengePrizeSerializer, ChallengeSponsorSerializer

logger = logging.getLogger(__name__)

_invite_email_validator = EmailValidator()


def _is_valid_invite_email(email):
    try:
        _invite_email_validator(email)
        return True
    except ValidationError:
        return False


def parse_invite_email_list(emails):
    """
    Parse invite email payloads without using eval().

    Accepts a JSON array string, a Python list, or a comma-separated string.
    Returns a list of normalized email strings.
    """
    if emails is None:
        raise ValueError("Users email can't be blank")

    if isinstance(emails, list):
        email_list = emails
    elif isinstance(emails, str):
        emails = emails.strip()
        if not emails:
            raise ValueError("Users email can't be blank")
        try:
            parsed = json.loads(emails)
        except json.JSONDecodeError:
            email_list = [email.strip() for email in emails.split(",")]
        else:
            if not isinstance(parsed, list):
                raise ValueError("Invalid format for users email")
            email_list = parsed
    else:
        raise ValueError("Invalid format for users email")

    normalized_emails = []
    seen = set()
    for email in email_list:
        if not isinstance(email, str):
            raise ValueError("Invalid format for users email")
        email = email.strip()
        if not email or not _is_valid_invite_email(email):
            raise ValueError("Invalid format for users email")
        if email not in seen:
            normalized_emails.append(email)
            seen.add(email)

    if not normalized_emails:
        raise ValueError("Users email can't be blank")

    return normalized_emails


def get_challenge_host_team_membership_error(request, challenge_host_team_pk):
    """
    Return a 401 Response if the user is not a member of the host team.
    """
    from hosts.utils import is_user_part_of_host_team
    from rest_framework import status
    from rest_framework.response import Response

    if not is_user_part_of_host_team(request.user, challenge_host_team_pk):
        return Response(
            {"error": "Sorry, you do not belong to this Host Team!"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return None


def get_challenge_host_required_error(request):
    """
    Return a 401 Response if the user is not a member of any challenge host team.
    """
    from hosts.models import ChallengeHost
    from rest_framework import status
    from rest_framework.response import Response

    if not ChallengeHost.objects.filter(
        user=request.user,
        status__in=[ChallengeHost.ACCEPTED, ChallengeHost.SELF],
    ).exists():
        return Response(
            {
                "error": "Sorry, you are not authorized to perform this operation!"
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return None


def get_challenge_modification_error(request, challenge_pk):
    """
    Return a 401 Response if the user is not a host of the given challenge.
    """
    from hosts.utils import is_user_a_host_of_challenge
    from rest_framework import status
    from rest_framework.response import Response

    if not is_user_a_host_of_challenge(request.user, challenge_pk):
        return Response(
            {
                "error": "Sorry, you are not authorized to perform this operation!"
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return None


def get_leaderboard_modification_error(request, leaderboard_pk):
    """
    Return a 401 Response if the user cannot modify the given leaderboard.
    """
    return get_challenge_host_required_error(
        request
    ) or get_phase_splits_modification_error(
        request, leaderboard_id=leaderboard_pk
    )


def get_dataset_split_modification_error(request, dataset_split_pk):
    """
    Return a 401 Response if the user cannot modify the given dataset split.
    """
    return get_challenge_host_required_error(
        request
    ) or get_phase_splits_modification_error(
        request, dataset_split_id=dataset_split_pk
    )


def get_phase_splits_modification_error(request, **filters):
    """
    Return a 401 Response unless the user is a host of every challenge that
    has a phase split matching the filters.
    """
    challenge_ids = (
        ChallengePhaseSplit.objects.filter(**filters)
        .values_list("challenge_phase__challenge_id", flat=True)
        .distinct()
    )
    for challenge_id in challenge_ids:
        host_error = get_challenge_modification_error(request, challenge_id)
        if host_error:
            return host_error
    return None


def get_phase_split_links_error(request, validated_data):
    """
    Return a 401 Response if a phase split would link to another host's
    challenge phase, leaderboard or dataset split.
    """
    phase = validated_data.get("challenge_phase")
    host_error = phase and get_challenge_modification_error(
        request, phase.challenge_id
    )
    for field in ("leaderboard", "dataset_split"):
        if not host_error and field in validated_data:
            host_error = get_phase_splits_modification_error(
                request, **{field: validated_data[field]}
            )
    return host_error


get_challenge_model = get_model_object(Challenge)

get_challenge_phase_model = get_model_object(ChallengePhase)

get_leaderboard_model = get_model_object(Leaderboard)

get_dataset_split_model = get_model_object(DatasetSplit)

get_challenge_phase_split_model = get_model_object(ChallengePhaseSplit)

get_participant_model = get_model_object(ParticipantTeam)


def can_read_phase(user, challenge_phase):
    """
    Return whether the user may read the phase. A phase that is not public is
    only for the challenge's hosts and EvalAI staff, so views answer everyone
    else as if it did not exist.
    """
    from hosts.utils import is_user_a_staff_or_host

    return challenge_phase.is_public or is_user_a_staff_or_host(
        user, challenge_phase.challenge_id
    )


def get_missing_keys_from_dict(dictionary, keys):
    """
    Function to get a list of missing keys from a python dict.

    Parameters:
    dict: keys-> 'dictionary': A python dictionary.
                 'keys': List of keys to check for in the dictionary.

    Returns:
    list: A list of keys missing from the dictionary object.
    """
    missing_keys = []
    for key in keys:
        if key not in dictionary.keys():
            missing_keys.append(key)
    return missing_keys


def get_file_content(file_path, mode):
    if os.path.isfile(file_path):
        with open(file_path, mode) as file_content:
            return file_content.read()


def read_file_data_as_content_file(file_path, mode, name):
    content_file = ContentFile(get_file_content(file_path, mode), name)
    return content_file


def convert_to_aws_ecr_compatible_format(string):
    """Make string compatible with AWS ECR repository naming

    Arguments:
        string {string} -- Desired ECR repository name

    Returns:
        string -- Valid ECR repository name
    """
    return string.replace(" ", "-").lower()


def convert_to_aws_federated_user_format(string):
    """Make string compatible with AWS ECR repository naming

    Arguments:
        string {string} -- Desired ECR repository name

    Returns:
        string -- Valid ECR repository name
    """
    string = string.replace(" ", "-")
    result = ""
    for ch in string:
        if ch.isalnum() or ch in ["=", ",", ".", "@", "-"]:
            result += ch
    return result


def get_aws_credentials_for_challenge(challenge_pk):
    """
    Return the AWS credentials for a challenge using challenge pk
    Arguments:
        challenge_pk {int} -- challenge pk for which credentails are to be fetched
    Returns:
        aws_key {dict} -- Dict containing aws keys for a challenge
    """
    return get_aws_credentials_from_challenge(
        get_challenge_model(challenge_pk)
    )


def get_aws_credentials_from_challenge(challenge):
    """
    Return the AWS credentials a challenge object's own fields select.

    Unlike get_aws_credentials_for_challenge, the challenge is not read from
    the database, so settings not saved yet can be checked.

    Arguments:
        challenge {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        aws_key {dict} -- Dict containing aws keys for a challenge
    """
    if challenge.use_host_credentials:
        # TODO - Add storage bucket name field in django models
        aws_keys = {
            "AWS_ACCOUNT_ID": challenge.aws_account_id,
            "AWS_ACCESS_KEY_ID": challenge.aws_access_key_id,
            "AWS_SECRET_ACCESS_KEY": challenge.aws_secret_access_key,
            "AWS_REGION": challenge.aws_region,
            "AWS_STORAGE_BUCKET_NAME": "",
        }
    else:
        aws_keys = {
            "AWS_ACCOUNT_ID": settings.AWS_ACCOUNT_ID,
            "AWS_ACCESS_KEY_ID": settings.AWS_ACCESS_KEY_ID,
            "AWS_SECRET_ACCESS_KEY": settings.AWS_SECRET_ACCESS_KEY,
            "AWS_REGION": settings.AWS_REGION,
            "AWS_STORAGE_BUCKET_NAME": settings.AWS_STORAGE_BUCKET_NAME,
        }
    return aws_keys


def generate_presigned_url(file_key_on_s3, challenge_pk):
    """
    Function to get the presigned url to upload a file to s3
    Arguments:
        file_key_on_s3 {string} -- The S3 key for the file to be uploaded
        challenge_pk {int} -- challenge pk for which credentails are to be fetched
    Returns:
        response_data {dict} -- Dict containing the presigned_url or the error if request failed
    """
    if settings.DEBUG or settings.TEST:
        return

    try:
        aws_keys = get_aws_credentials_for_challenge(challenge_pk)

        s3 = get_boto3_client("s3", aws_keys)
        response = s3.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": aws_keys["AWS_STORAGE_BUCKET_NAME"],
                "Key": file_key_on_s3,
            },
            ExpiresIn=settings.PRESIGNED_URL_EXPIRY_TIME,
            HttpMethod="PUT",
        )
        response_data = {"presigned_url": response}
        return response_data
    except Exception:
        logger.error("Could not sign upload")
        response_data = {"error": "Could not fetch presigned url."}
        return response_data


def generate_presigned_url_for_multipart_upload(
    file_key_on_s3,
    challenge_pk,
    num_parts,
    s3_tags=None,
    *,
    upload_marker=None,
):
    """
    Function to get the presigned urls to upload a file to s3 in chunks
    Arguments:
        file_key_on_s3 {string} -- The S3 key for the file to be uploaded
        challenge_pk {int} -- challenge pk for which credentails are to be fetched
    Returns:
        response_data {dict} -- Dict containing the presigned_urls or the error if request failed
    """
    if settings.DEBUG:
        return
    response_data = {}
    try:
        aws_keys = get_aws_credentials_for_challenge(challenge_pk)

        s3 = get_boto3_client("s3", aws_keys)
        create_multipart_upload_kwargs = {
            "Bucket": aws_keys["AWS_STORAGE_BUCKET_NAME"],
            "Key": file_key_on_s3,
        }
        if upload_marker:
            create_multipart_upload_kwargs["Metadata"] = {
                "evalai-upload": str(upload_marker)
            }
        if s3_tags:
            from jobs.s3_retention import encode_s3_tagging

            create_multipart_upload_kwargs["Tagging"] = encode_s3_tagging(
                s3_tags
            )
        response = s3.create_multipart_upload(**create_multipart_upload_kwargs)

        upload_id = response["UploadId"]
        presigned_urls = []
        for part_number in range(1, num_parts + 1):
            presigned_url = s3.generate_presigned_url(
                ClientMethod="upload_part",
                Params={
                    "Bucket": aws_keys["AWS_STORAGE_BUCKET_NAME"],
                    "Key": file_key_on_s3,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=settings.PRESIGNED_URL_EXPIRY_TIME,
            )
            presigned_urls.append(
                {"partNumber": part_number, "url": presigned_url}
            )
        response_data = {
            "presigned_urls": presigned_urls,
            "upload_id": upload_id,
        }
    except Exception:
        logger.error("Could not start multipart upload")
        response_data = {"error": "Could not fetch presigned urls."}
    return response_data


def complete_s3_multipart_file_upload(
    parts, upload_id, file_key_on_s3, challenge_pk, *, upload_marker=None
):
    """
    Function to complete the multipart upload of s3 files using presigned urls
    Arguments:
        parts {List} -- List of S3 ETag and PartNumber for each uploaded chunk
        upload_id {string} -- Unique upload id for multipart file upload
        file_key_on_s3 {string} -- The S3 key for the file to be uploaded
        challenge_pk {int} -- challenge pk for which credentails are to be fetched
    Returns:
        response_data {dict} -- Dict containing the presigned_urls or the error if request failed
    """
    if settings.DEBUG:
        return
    response_data = {}
    try:
        aws_keys = get_aws_credentials_for_challenge(challenge_pk)

        s3 = get_boto3_client("s3", aws_keys)
        location = {
            "Bucket": aws_keys["AWS_STORAGE_BUCKET_NAME"],
            "Key": file_key_on_s3,
        }
        try:
            response_data = s3.complete_multipart_upload(
                **location,
                MultipartUpload={"Parts": parts},
                UploadId=upload_id,
            )
        except (ClientError, ParamValidationError) as exc:
            if not upload_marker:
                raise
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if isinstance(exc, ParamValidationError) or code in {
                "InvalidPart",
                "InvalidPartOrder",
                "EntityTooSmall",
                "InvalidArgument",
                "BadDigest",
            }:
                return {
                    "error": "Invalid upload parts.",
                    "invalid_parts": True,
                }
            if code != "NoSuchUpload":
                raise
            # S3 preserves initiation metadata on the completed object. The
            # placeholder and other uploads at this key lack this marker.
            try:
                completed = s3.head_object(**location)
            except ClientError as missing:
                if missing.response.get("Error", {}).get("Code") not in {
                    "404",
                    "NotFound",
                    "NoSuchKey",
                }:
                    raise
                completed = {}
            if (
                completed.get("Metadata", {}).get("evalai-upload")
                != str(upload_marker)
                or completed.get("ContentLength", 0) <= 0
            ):
                return {
                    "error": "Upload missing. Cancel this pending submission before starting a new upload.",
                    "missing_upload": True,
                }
            return {}
    except Exception:
        logger.error("Could not complete multipart upload")
        response_data = {"error": "Could not fetch presigned urls."}
    return response_data


def get_or_create_ecr_repository(name, aws_keys):
    """Get or create AWS ECR Repository

    Arguments:
        name {string} -- name of ECR repository

    Keyword Arguments:
        aws_keys {dict} -- AWS keys where the ECR repositories will be created

    Returns:
        tuple -- Contains repository dict and boolean field to represent whether ECR repository was created
        Eg: (
                {
                    'repositoryArn': 'arn:aws:ecr:us-east-1:1234567890:repository/some-repository-name',
                    'registryId': '1234567890',
                    'repositoryName': 'some-repository-name',
                    'repositoryUri': '1234567890.dkr.ecr.us-east-1.amazonaws.com/some-repository-name',
                    'createdAt': datetime.datetime(2019, 2, 6, 9, 12, 5, tzinfo=tzlocal())
                },
                False
            )
    """
    repository, created = None, False
    client = get_boto3_client("ecr", aws_keys)
    try:
        response = client.describe_repositories(
            registryId=aws_keys.get("AWS_ACCOUNT_ID"), repositoryNames=[name]
        )
        repository = response["repositories"][0]
    except ClientError as e:
        if (
            e.response["Error"]["Code"] == "RepositoryNotFoundException"
            or e.response["Error"]["Code"] == "400"
        ):
            response = client.create_repository(repositoryName=name)
            repository = response["repository"]
            created = True
        else:
            logger.exception(e)
    return (repository, created)


def create_federated_user(name, repository, aws_keys):
    """Create AWS federated user

    Arguments:
        name {string} -- Name of participant team for which federated user is to be created
        repository {string} -- Name of the AWS ECR repository to which user should be granted permission

    Returns:
        dict -- Dict containing user related credentials such as access_key_id, access_secret etc.
        Eg:
        {
            'Credentials': {
                'AccessKeyId': 'ABCDEFGHIJKLMNOPQRTUVWXYZ',
                'SecretAccessKey': 'NMgBB75gfVBCDEFGHIJK8g00qVyyzQW+4XjJGQALMNOPQRSTUV',
                'SessionToken': 'FQoGZX.....',
                'Expiration': datetime.datetime(2019, 2, 7, 5, 43, 58, tzinfo=tzutc())
            },
            'FederatedUser': {
                'FederatedUserId': '1234567890:test-user',
                'Arn': 'arn:aws:sts::1234567890:federated-user/test-user'
            },
            'PackedPolicySize': 28,
            'ResponseMetadata': {
                'RequestId': 'fb47f78b-2a92-11e9-84b9-33527429b818',
                'HTTPStatusCode': 200,
                'HTTPHeaders': {
                'x-amzn-requestid': 'fb47f78b-2a92-11e9-84b9-33527429b818',
                'content-type': 'text/xml',
                'content-length': '1245',
                'date': 'Thu, 07 Feb 2019 04:43:57 GMT'
                },
                'RetryAttempts': 0
            }
        }
    """
    AWS_ACCOUNT_ID = aws_keys.get("AWS_ACCOUNT_ID")
    AWS_REGION = aws_keys.get("AWS_REGION")
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "ecr:*",
                "Resource": "arn:aws:ecr:{}:{}:repository/{}".format(
                    AWS_REGION, AWS_ACCOUNT_ID, repository
                ),
            },
            {
                "Effect": "Allow",
                "Action": ["ecr:GetAuthorizationToken"],
                "Resource": "*",
            },
        ],
    }
    client = get_boto3_client("sts", aws_keys)
    response = client.get_federation_token(
        Name=convert_to_aws_federated_user_format(name),
        Policy=json.dumps(policy),
        DurationSeconds=43200,
    )
    return response


@mock_if_non_prod_aws("mock_ecr")
@mock_if_non_prod_aws("mock_sts")
def get_aws_credentials_for_submission(challenge, participant_team):
    """
    Method to generate AWS Credentails for CLI's Push
    Wrappers:
        - mock_ecr: To mock ECR requests to generate ecr credemntials
        - mock_sts: To mock STS requests to generated federated user
    Args:
        - challenge: Challenge model
        - participant_team: Participant Team Model
    Returns:
        - dict: {
            "federated_user"
            "docker_repository_uri"
        }
    """
    aws_keys = get_aws_credentials_for_challenge(challenge.pk)
    ecr_repository_name = "{}-participant-team-{}".format(
        challenge.slug, participant_team.pk
    )
    ecr_repository_name = convert_to_aws_ecr_compatible_format(
        ecr_repository_name
    )
    repository, _created = get_or_create_ecr_repository(
        ecr_repository_name, aws_keys
    )
    name = str(uuid.uuid4())[:32]
    docker_repository_uri = repository["repositoryUri"]
    federated_user = create_federated_user(name, ecr_repository_name, aws_keys)
    return {
        "federated_user": federated_user,
        "docker_repository_uri": docker_repository_uri,
    }


def is_user_in_allowed_email_domains(email, challenge_pk):
    challenge = get_challenge_model(challenge_pk)
    email_domain = email.split("@")[-1].lower()
    for domain in challenge.allowed_email_domains:
        if email_domain.endswith(domain.lower()):
            return True
    return False


def is_user_in_blocked_email_domains(email, challenge_pk):
    challenge = get_challenge_model(challenge_pk)
    email_domain = email.split("@")[-1].lower()
    for domain in challenge.blocked_email_domains:
        if email_domain.endswith(domain.lower()):
            return True
    return False


def get_participants_with_incomplete_profiles(participant_team):
    """
    Check if all team members have complete profiles.

    Arguments:
        participant_team {ParticipantTeam} -- The participant team to check

    Returns:
        list -- List of usernames of team members with incomplete profiles
    """
    from accounts.models import Profile
    from participants.models import Participant

    incomplete_profiles = []
    participants = Participant.objects.filter(
        team=participant_team
    ).select_related("user", "user__profile")

    for participant in participants:
        try:
            profile = participant.user.profile
            if not profile.is_complete:
                incomplete_profiles.append(participant.user.username)
        except Profile.DoesNotExist:
            incomplete_profiles.append(participant.user.username)

    return incomplete_profiles


def get_unique_alpha_numeric_key(length):
    """
    Returns unique alpha numeric key of length
    Arguments:
        length {int} -- length of unique key to generate
    Returns:
        key {string} -- unique alpha numeric key of length
    """
    return "".join(
        [
            random.choice(string.ascii_letters + string.digits)
            for i in range(length)
        ]
    )


def get_challenge_template_data(challenge):
    """
    Returns a dict for sendgrid email template data
    Arguments:
        challenge {Class Object} -- Challenge model object
    Returns:
        template_data {dict} -- a dict for sendgrid email template data
    """
    challenge_url = "{}/web/challenges/challenge-page/{}".format(
        settings.EVALAI_API_SERVER, challenge.id
    )
    challenge_manage_url = "{}/web/challenges/challenge-page/{}/manage".format(
        settings.EVALAI_API_SERVER, challenge.id
    )
    template_data = {
        "CHALLENGE_NAME": challenge.title,
        "CHALLENGE_URL": challenge_url,
        "CHALLENGE_MANAGE_URL": challenge_manage_url,
    }
    return template_data


def send_emails(emails, template_id, template_data):
    """
    Sends email to list of users using provided template
    Arguments:
        emails {list} -- recepient email ids
        template_id {string} -- sendgrid template id
        template_data {dict} -- sendgrid email template data
    """
    for email in emails:
        send_email(
            sender=settings.DEFAULT_FROM_EMAIL,
            recipient=email,
            template_id=template_id,
            template_data=template_data,
        )


def send_subscription_plans_email(challenge):
    """
    Sends email with subscription plan details to challenge hosts
    via SendGrid when they request approval.

    Arguments:
        challenge {Class Object} -- Challenge model object
    """
    if settings.DEBUG:
        return

    challenge_url = "{}/web/challenges/challenge-page/{}".format(
        settings.EVALAI_API_SERVER, challenge.pk
    )
    challenge_manage_url = "{}/web/challenges/challenge-page/{}/manage".format(
        settings.EVALAI_API_SERVER, challenge.pk
    )

    template_data = {
        "CHALLENGE_NAME": challenge.title,
        "CHALLENGE_URL": challenge_url,
        "CHALLENGE_MANAGE_URL": challenge_manage_url,
        "HOST_TEAM_NAME": challenge.creator.team_name,
    }
    if challenge.image:
        template_data["CHALLENGE_IMAGE_URL"] = challenge.image.url

    template_id = settings.SENDGRID_SETTINGS.get("TEMPLATES").get(
        "SUBSCRIPTION_PLANS_EMAIL"
    )

    emails = challenge.creator.get_all_challenge_host_email()
    for email in emails:
        send_email(
            sender=settings.DEFAULT_FROM_EMAIL,
            recipient=email,
            template_id=template_id,
            template_data=template_data,
        )


def parse_submission_meta_attributes(submission):
    """
    Extracts submission attributes into Dict
    Arguments:
        submission {dict} -- Serialized submission object
    Returns:
        submission_meta_attributes {dict} -- a dict of submission meta attributes
    """
    submission_meta_attributes = {}
    metadata = submission.get("submission_metadata")
    if isinstance(metadata, dict):
        metadata = metadata.get("attributes")
    if not isinstance(metadata, list):
        return {}
    for meta_attribute in metadata:
        if (
            not isinstance(meta_attribute, dict)
            or "name" not in meta_attribute
        ):
            continue
        if meta_attribute.get("type") == "checkbox":
            submission_meta_attributes[meta_attribute["name"]] = (
                meta_attribute.get("values")
            )
        else:
            submission_meta_attributes[meta_attribute["name"]] = (
                meta_attribute.get("value")
            )
    return submission_meta_attributes


def add_tags_to_challenge(yaml_file_data, challenge):
    if "tags" in yaml_file_data:
        tags_data = yaml_file_data["tags"]
        new_tags = set(tags_data)
        # Remove tags not present in the YAML file
        challenge.list_tags = [
            tag for tag in challenge.list_tags if tag in new_tags
        ]

        # Add new tags to the challenge
        for tag_name in new_tags:
            if tag_name not in challenge.list_tags:
                challenge.list_tags.append(tag_name)
    else:
        # Remove all existing tags if no tags are defined in the YAML file
        challenge.list_tags = []


def add_domain_to_challenge(yaml_file_data, challenge):
    if "domain" in yaml_file_data:
        domain_value = yaml_file_data["domain"]
        valid_domains = [choice[0] for choice in challenge.DOMAIN_OPTIONS]
        if domain_value in valid_domains:
            challenge.domain = domain_value
            challenge.save()
        else:
            message = f"Invalid domain value: {domain_value}, valid values are: {valid_domains}"
            response_data = {"error": message}
            return response_data
    else:
        challenge.domain = None
        challenge.save()


def add_prizes_to_challenge(yaml_file_data, challenge):
    if "prizes" in yaml_file_data:
        prizes_data = yaml_file_data["prizes"]
        rank_set = set()
        for prize in prizes_data:
            if "rank" not in prize or "amount" not in prize:
                message = "Prize rank or amount not found in YAML data."
                response_data = {"error": message}
                return response_data

            # Check for duplicate rank.
            rank = prize["rank"]
            if rank in rank_set:
                message = f"Duplicate rank {rank} found in YAML data."
                response_data = {"error": message}
                return response_data
            rank_set.add(rank)

            rank = prize["rank"]
            amount = prize["amount"]
            description = prize["description"]

            prize_obj = ChallengePrize.objects.filter(
                rank=rank, challenge=challenge
            ).first()
            if prize_obj:
                data = {
                    "amount": amount,
                    "description": description,
                }
                serializer = ChallengePrizeSerializer(
                    prize_obj,
                    data=data,
                    context={
                        "challenge": challenge,
                    },
                    partial=True,
                )
            else:
                data = {
                    "challenge": challenge,
                    "amount": amount,
                    "rank": rank,
                    "description": description,
                }
                serializer = ChallengePrizeSerializer(
                    data=data,
                    context={
                        "challenge": challenge,
                    },
                )
            if serializer.is_valid():
                challenge.has_prize = True
                challenge.save()
                serializer.save()
            else:
                message = serializer.errors
                challenge.has_prize = False
                challenge.save()
    else:
        challenge.has_prize = False
        challenge.save()


def add_sponsors_to_challenge(yaml_file_data, challenge):
    if "sponsors" in yaml_file_data:
        sponsors_data = yaml_file_data["sponsors"]
        sponsor_name_set = set()

        for sponsor in sponsors_data:
            # Checking if the sponsors already exists in the database.
            sponsor_name_set.add(sponsor["name"])
            check_sponsor_status = ChallengeSponsor.objects.filter(
                name=sponsor["name"], challenge=challenge
            ).exists()
            if not check_sponsor_status:
                if "name" not in sponsor or "website" not in sponsor:
                    message = "Sponsor name or url not found in YAML data."
                    response_data = {"error": message}
                    return response_data
                data = {
                    "name": sponsor["name"],
                    "website": sponsor["website"],
                }
                serializer = ChallengeSponsorSerializer(
                    data=data,
                    context={
                        "challenge": challenge,
                    },
                )
            if serializer.is_valid():
                serializer.save()
                challenge.has_sponsors = True
                challenge.save()
            else:
                message = serializer.errors
                challenge.has_sponsors = False
                challenge.save()
                raise response_data

        # Check if the sponsor exist in database. but not in the YAML file.
        existing_sponsors = ChallengeSponsor.objects.filter(
            challenge=challenge
        )
        existing_sponsors_names = [
            sponsor.name for sponsor in existing_sponsors
        ]
        for existing_sponsor in existing_sponsors_names:
            if (
                existing_sponsor is not None
                and existing_sponsor not in sponsor_name_set
            ):
                ChallengeSponsor.objects.filter(
                    challenge=challenge, name=existing_sponsor
                ).delete()

    else:
        challenge.has_sponsors = False
        challenge.save()


def get_submissions_csv_filename(challenge, challenge_phase):
    """
    Generate CSV filename for submissions export with challenge and phase information

    Args:
        challenge: Challenge instance
        challenge_phase: ChallengePhase instance

    Returns:
        str: Formatted filename in format: all_submissions_{challenge_name}_{challenge_id}_{phase_name}_{phase_id}.csv
    """
    challenge_name = challenge.title.replace(" ", "_").replace("/", "_")
    phase_name = challenge_phase.name.replace(" ", "_").replace("/", "_")
    return f"all_submissions_{challenge_name}_{challenge.pk}_{phase_name}_{challenge_phase.pk}.csv"


def extract_team_member_info(submission):
    """
    Extract team member information from a submission efficiently using prefetched data

    Args:
        submission: Submission instance with prefetched participant team data

    Returns:
        tuple: (team_members, team_emails, team_affiliations) as lists
            - team_members: List of team member usernames
            - team_emails: List of team member email addresses
            - team_affiliations: List of team member affiliations
    """
    participants = submission.participant_team.participants.all()
    team_members = []
    team_emails = []
    team_affiliations = []

    for participant in participants:
        team_members.append(participant.user.username)
        team_emails.append(participant.user.email)
        team_affiliations.append(
            participant.user.profile.affiliation
            if hasattr(participant.user, "profile")
            else ""
        )

    return team_members, team_emails, team_affiliations
