import base64
import hashlib
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from email.utils import formataddr, parseaddr

import boto3
import botocore
import requests
import sendgrid
import sentry_sdk
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.utils.deconstruct import deconstructible
from pybars import Compiler
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination

from settings.common import SQS_RETENTION_PERIOD

logger = logging.getLogger(__name__)


def get_user_by_email(email):
    """Return a single User for the given email, or raise User.DoesNotExist.

    If duplicate-email users still exist (pre-merge), the oldest account
    (earliest date_joined) is returned deterministically.
    """
    user = (
        User.objects.filter(email__iexact=email)
        .order_by("date_joined")
        .first()
    )
    if user is None:
        raise User.DoesNotExist("User matching query does not exist.")
    return user


class StandardResultSetPagination(PageNumberPagination):
    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 1000


def paginated_queryset(queryset, request, pagination_class=None):
    """
    Return a paginated result for a queryset
    """
    # Create a new paginator instance for each request to avoid shared state
    if pagination_class is None:
        paginator = PageNumberPagination()
    else:
        paginator = pagination_class
    paginator.page_size = settings.REST_FRAMEWORK["PAGE_SIZE"]
    result_page = paginator.paginate_queryset(queryset, request)
    return (paginator, result_page)


def team_paginated_queryset(queryset, request, pagination_class=None):
    """
    Return a paginated result for a queryset
    """
    # Create a new paginator instance for each request to avoid shared state
    if pagination_class is None:
        paginator = PageNumberPagination()
    else:
        paginator = pagination_class
    paginator.page_size = settings.REST_FRAMEWORK["TEAM_PAGE_SIZE"]
    result_page = paginator.paginate_queryset(queryset, request)
    return (paginator, result_page)


@deconstructible
class RandomFileName:
    def __init__(self, path):
        self.path = path

    def __call__(self, instance, filename):
        extension = os.path.splitext(filename)[1]
        path = self.path
        if "id" in self.path and instance.pk:
            path = self.path.format(id=instance.pk)
        filename = f"{uuid.uuid4()}{extension}"
        filename = os.path.join(path, filename)
        return filename


@deconstructible
class SubmissionArtifactFileName:
    """Build S3-relative paths under ``media/submission_files/``.

    Uses ``challenge_phase_id`` when present so the nested layout is stable
    even if the cached ``challenge_phase`` relation is not populated (some
    querysets omit or defer the FK cache). Resolved ``(challenge_id, phase_id)``
    is memoized per instance across multiple ``FileField`` saves.
    """

    _phase_ctx_attr = "_submission_artifact_challenge_phase_ctx"

    def __call__(self, instance, filename):
        extension = os.path.splitext(filename)[1]
        submission_id = instance.pk or "pending"
        phase_id = getattr(instance, "challenge_phase_id", None)
        challenge_id = None

        if phase_id:
            ctx = getattr(instance, self._phase_ctx_attr, None)
            if isinstance(ctx, tuple) and ctx[1] == phase_id:
                challenge_id = ctx[0]
            else:
                from challenges.models import ChallengePhase

                challenge_id = (
                    ChallengePhase.objects.filter(pk=phase_id)
                    .values_list("challenge_id", flat=True)
                    .first()
                )
                setattr(
                    instance, self._phase_ctx_attr, (challenge_id, phase_id)
                )

        if challenge_id and phase_id:
            path = "/".join(
                [
                    "submission_files",
                    f"challenge_{challenge_id}",
                    f"phase_{phase_id}",
                    f"submission_{submission_id}",
                ]
            )
        else:
            if phase_id and not challenge_id:
                logger.warning(
                    "Submission artifact flat path: ChallengePhase id=%s has no "
                    "challenge_id row (submission pk=%s); check DB integrity.",
                    phase_id,
                    getattr(instance, "pk", None),
                )
            path = "/".join(
                ["submission_files", f"submission_{submission_id}"]
            )

        return f"{path}/{uuid.uuid4()}{extension}"


def get_model_object(model_name):
    def get_model_by_pk(pk):
        try:
            model_object = model_name.objects.get(pk=pk)
            return model_object
        except model_name.DoesNotExist as exc:
            raise NotFound(
                f"{model_name.__name__} {pk} does not exist"
            ) from exc

    get_model_by_pk.__name__ = f"get_{model_name.__name__.lower()}_object"
    return get_model_by_pk


def encode_data(data):
    """
    Turn `data` into a hash and an encoded string,
    suitable for use with `decode_data`.
    """
    encoded = []
    for i in data:
        encoded.append(base64.encodestring(i).split("=")[0])
    return encoded


def decode_data(data):
    """
    The inverse of `encode_data`.
    """
    decoded = []
    for i in data:
        decoded.append(base64.decodestring(i + "=="))
    return decoded


def _fetch_sendgrid_template(api_key, template_id):
    """Fetch the active version's HTML and subject from a SendGrid dynamic template.

    Arguments:
        api_key {string} -- SendGrid API key
        template_id {string} -- SendGrid dynamic template ID (e.g. d-xxxx)

    Returns:
        tuple -- (html_content, subject) with Handlebars placeholders
    """
    sg = sendgrid.SendGridAPIClient(api_key=api_key)
    response = sg.client.templates._(template_id).get()
    template = json.loads(response.body)
    for version in template.get("versions", []):
        if version.get("active"):
            return version["html_content"], version.get("subject", "")
    raise ValueError(
        "No active version found for template {}".format(template_id)
    )


def _render_handlebars(template_str, data):
    """Compile and render a Handlebars template string with the given data."""
    compiler = Compiler()
    template = compiler.compile(template_str)
    return template(data)


def email_rate_cache_key(recipient):
    """
    Cache key for the per-recipient email limit. memcached refuses keys
    over 250 characters, and an address can be 254, so the key uses its
    digest.
    """
    digest = hashlib.sha256(
        recipient.strip().lower().encode("utf-8")
    ).hexdigest()
    return "email_rate:{}".format(digest)


def send_email(
    sender=settings.DEFAULT_FROM_EMAIL,
    recipient=None,
    template_id=None,
    template_data=None,
):
    """Fetch a SendGrid dynamic template, render it, and send via Django email backend (SES in prod).

    Keyword Arguments:
        sender {string} -- Email of sender (default: {settings.DEFAULT_FROM_EMAIL})
        recipient {string} -- Recipient email address
        template_id {string} -- SendGrid dynamic template id
        template_data {dict} -- Dictionary to substitute Handlebars
            placeholders in subject and email body

    Returns:
        bool -- True if the message was handed to the backend, False if it
        was suppressed (bounce list, rate limit, missing args) or the send
        raised. Callers that need delivery confirmation must check this.
    """
    if template_data is None:
        template_data = {}
    if not recipient or not template_id:
        error = ValueError(
            "send_email called with missing recipient={!r} or template_id={!r}".format(
                recipient, template_id
            )
        )
        sentry_sdk.capture_exception(error)
        return False

    from accounts.models import Profile

    if Profile.objects.filter(
        user__email__iexact=recipient, email_bounced=True
    ).exists():
        logger.info(
            "Suppressed email to bounced address %s (template=%s).",
            recipient,
            template_id,
        )
        return False

    max_per_minute = getattr(
        settings, "EMAIL_RATE_LIMIT_PER_RECIPIENT_PER_MINUTE", 10
    )
    cache_key = email_rate_cache_key(recipient)
    current = cache.get(cache_key, 0)
    if current >= max_per_minute:
        logger.warning(
            "Email rate limit exceeded for recipient=%s (limit=%d/min)",
            recipient,
            max_per_minute,
        )
        sentry_sdk.capture_message(
            f"Email rate limit exceeded for {recipient}",
            level="warning",
        )
        return False
    cache.set(cache_key, current + 1, timeout=60)

    try:
        api_key = os.environ.get("SENDGRID_API_KEY")
        if not api_key:
            raise EnvironmentError("SENDGRID_API_KEY is not set")

        html_content, subject_template = _fetch_sendgrid_template(
            api_key, template_id
        )
        rendered_html = _render_handlebars(html_content, template_data)
        rendered_subject = _render_handlebars(subject_template, template_data)

        sender_name, sender_addr = parseaddr(str(sender))
        if not sender_addr:
            sender_addr = sender
        from_header = (
            formataddr((sender_name, sender_addr))
            if sender_name
            else sender_addr
        )

        msg = EmailMultiAlternatives(
            subject=rendered_subject,
            body="",
            from_email=from_header,
            to=[recipient],
        )
        msg.attach_alternative(rendered_html, "text/html")
        msg.send()
        logger.info(
            "Email sent successfully via %s to=%s, subject=%r",
            settings.EMAIL_BACKEND,
            recipient,
            rendered_subject,
        )
        return True
    except Exception:
        sentry_sdk.capture_exception()
        logger.exception(
            "Email send failed for recipient=%s, template=%s",
            recipient,
            template_id,
        )
        return False


def get_url_from_hostname(hostname):
    if settings.DEBUG or settings.TEST:
        scheme = "http"
    else:
        scheme = "https"
    url = f"{scheme}://{hostname}"
    return url


def get_boto3_client(resource, aws_keys, config=None):
    """
    Returns the boto3 client for a resource in AWS
    Arguments:
        resource {str} -- Name of the resource for which
            client is to be created
        aws_keys {dict} -- AWS keys which are to be used
        config {botocore.config.Config} -- timeouts and retries, if not
            the defaults
    Returns:
        Boto3 client object for the resource
    """
    try:
        client = boto3.client(
            resource,
            region_name=aws_keys["AWS_REGION"],
            aws_access_key_id=aws_keys["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=aws_keys["AWS_SECRET_ACCESS_KEY"],
            config=config,
        )
        return client
    except Exception as e:  # pylint: disable=broad-exception-caught
        # Provider errors can contain configuration values.
        logger.error(
            "Could not initialize the AWS client (%s).", type(e).__name__
        )
    return None


def _get_sqs_resource_and_queue_name(queue_name, challenge=None):
    """Build an SQS resource and normalize the queue name for lookup/create."""
    is_fifo = queue_name.endswith(".fifo")

    if settings.DEBUG or settings.TEST:
        queue_name = (
            "evalai_submission_queue.fifo"
            if is_fifo
            else "evalai_submission_queue"
        )
        sqs = boto3.resource(
            "sqs",
            endpoint_url=os.environ.get("AWS_SQS_ENDPOINT", "http://sqs:9324"),
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "x"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "x"),
        )
    else:
        if challenge and challenge.use_host_sqs:
            sqs = boto3.resource(
                "sqs",
                region_name=challenge.queue_aws_region,
                aws_secret_access_key=challenge.aws_secret_access_key,
                aws_access_key_id=challenge.aws_access_key_id,
            )
        else:
            sqs = boto3.resource(
                "sqs",
                region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                # Without keys, boto3 uses the server's IAM role.
                aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY")
                or None,
                aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID") or None,
            )

    if queue_name == "":
        queue_name = "evalai_submission_queue"
        is_fifo = False

    return sqs, queue_name, is_fifo


def get_sqs_queue(queue_name, challenge=None):
    """
    Look up an existing SQS queue; never create one.

    Raises:
        botocore.exceptions.ClientError: if the queue does not exist or
            another AWS error occurs.
    """
    sqs, queue_name, _ = _get_sqs_resource_and_queue_name(
        queue_name, challenge
    )
    return sqs.get_queue_by_name(QueueName=queue_name)


def get_or_create_sqs_queue(queue_name, challenge=None):
    sqs, queue_name, is_fifo = _get_sqs_resource_and_queue_name(
        queue_name, challenge
    )

    try:
        queue = sqs.get_queue_by_name(QueueName=queue_name)
    except botocore.exceptions.ClientError as ex:
        if (
            ex.response["Error"]["Code"]
            != "AWS.SimpleQueueService.NonExistentQueue"
        ):
            logger.exception("Cannot get queue: %s", queue_name)
        sqs_retention_period = (
            SQS_RETENTION_PERIOD
            if challenge is None
            else str(challenge.sqs_retention_period)
        )
        attributes = {"MessageRetentionPeriod": sqs_retention_period}
        if is_fifo:
            attributes["FifoQueue"] = "true"
        queue = sqs.create_queue(
            QueueName=queue_name,
            Attributes=attributes,
        )
    return queue


def get_slug(param):
    slug = param.replace(" ", "-").lower()
    slug = re.sub(r"\W+", "-", slug)
    # The max-length for slug is 200, but 180 is used here so as to append pk
    slug = slug[:180]
    return slug


def get_queue_name(param, challenge_pk, use_fifo=False):
    """
    Generate unique SQS queue name of max length 80 for a challenge

    Arguments:
        param {string} -- challenge title
        challenge_pk {int} -- challenge primary key
        use_fifo {bool} -- append .fifo suffix for FIFO queues

    Returns:
        {string} -- unique queue name
    """
    fifo_suffix = ".fifo" if use_fifo else ""
    max_len = 80 - len(fifo_suffix)
    max_challenge_title_len = 50

    env = settings.ENVIRONMENT
    queue_name = param.replace(" ", "-").lower()[:max_challenge_title_len]
    queue_name = re.sub(r"\W+", "-", queue_name)

    queue_name = f"{queue_name}-{challenge_pk}-{env}-{uuid.uuid4()}"[:max_len]
    return f"{queue_name}{fifo_suffix}"


def send_slack_notification(webhook=settings.SLACK_WEB_HOOK_URL, message=""):
    """
    Send slack notification to any workspace
    Keyword Arguments:
        webhook {string} -- slack webhook URL
            (default: {settings.SLACK_WEB_HOOK_URL})
        message {str} -- JSON/Text message to be sent to slack (default: {""})
    """
    try:
        data = {
            "attachments": [{"color": "ffaf4b", "fields": message["fields"]}],
            "icon_url": "https://eval.ai/dist/images/evalai-logo-single.png",
            "text": message["text"],
            "username": "EvalAI",
        }
        return requests.post(
            webhook,
            data=json.dumps(data),
            headers={"Content-Type": "application/json"},
            timeout=(3, 5),
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Request errors may include the webhook URL or payload.
        logger.error(
            "Could not send Slack notification (%s).", type(exc).__name__
        )
    return None


def mock_if_non_prod_aws(aws_mocker_name):
    """Wrap a function in moto's ``aws_mocker_name`` mock outside production.

    moto is a dev/test dependency (requirements/dev.txt), so it is imported
    only when DEBUG or TEST is set; production images do not install it.
    """

    def decorator(func):
        if not (settings.DEBUG or settings.TEST):
            return func
        import moto  # pylint: disable=import-outside-toplevel

        return getattr(moto, aws_mocker_name)(func)

    return decorator


@contextmanager
def suppress_autotime(model, fields):
    _original_values = {}
    # pylint: disable=protected-access
    for field in model._meta.local_fields:
        if field.name in fields:
            _original_values[field.name] = {
                "auto_now": field.auto_now,
                "auto_now_add": field.auto_now_add,
            }
            field.auto_now = False
            field.auto_now_add = False
    try:
        yield
    finally:
        for field in model._meta.local_fields:
            if field.name in fields:
                field.auto_now = _original_values[field.name]["auto_now"]
                field.auto_now_add = _original_values[field.name][
                    "auto_now_add"
                ]


def is_model_field_changed(model_obj, field_name):
    """
    Function to check if a model field is changed or not

    Args:
        model_obj ([Model Class Object]): Models.model class object
        field_name ([str]): Field which needs to be checked

    Return:
        {bool} : True/False if the model is changed or not
    """
    prev = getattr(model_obj, f"_original_{field_name}")
    curr = getattr(model_obj, field_name)
    if prev != curr:
        return True
    return False


def is_user_a_staff(user):
    """
    Function to check if a user is staff or not

    Args:
        user ([User Class Object]): User model class object

    Return:
        {bool} : True/False if the user is staff or not
    """
    return user.is_staff
