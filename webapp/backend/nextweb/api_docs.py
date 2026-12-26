"""OpenAPI contracts for the Django side of the migrated browser endpoints.

The web gateway narrows methods, filters and headers further. Keep class-based
views and the original schema overrides on their own serializers by default.
"""

from drf_spectacular.openapi import AutoSchema
from drf_spectacular.utils import OpenApiParameter

TEXT = {"type": "string"}
INT = {"type": "integer"}
FLAG = {"type": "boolean"}
FILE = {"type": "string", "format": "binary"}
DATE = {"type": "string", "format": "date-time"}
OBJ = {"type": "object"}
LINK = {**TEXT, "nullable": True}


def obj(**fields):
    return {"type": "object", "properties": fields}


def many(item):
    return {"type": "array", "items": item}


def page(item):
    return obj(count=INT, next=LINK, previous=LINK, results=many(item))


def choice(*options):
    return {"type": "string", "enum": list(options)}


ID = obj(id=INT)
MESSAGE = obj(message=TEXT)
CHALLENGE = obj(
    id=INT,
    title=TEXT,
    creator=OBJ,
    description=TEXT,
    start_date=DATE,
    end_date=DATE,
    published=FLAG,
    approved_by_admin=FLAG,
    is_registration_open=FLAG,
    list_tags=many(TEXT),
)
TEAM = obj(
    id=INT, team_name=TEXT, members=many(OBJ), team_url=TEXT, created_by=TEXT
)
PHASE = obj(
    id=INT,
    name=TEXT,
    start_date=DATE,
    end_date=DATE,
    is_active=FLAG,
    eligible=FLAG,
)
SPLIT = obj(
    id=INT,
    challenge_phase=INT,
    dataset_split_name=TEXT,
    leaderboard_schema=OBJ,
)
SETTING = obj(
    challenge=OBJ,
    platform=OBJ,
    revision=TEXT,
    phases=many(OBJ),
    splits=many(OBJ),
    prizes=many(OBJ),
    sponsors=many(OBJ),
    activity=many(OBJ),
    evaluator=FLAG,
    local_evaluator={**choice("binary", "lines"), "nullable": True},
    local=FLAG,
)
TOPIC = obj(
    id=INT,
    title=TEXT,
    body=TEXT,
    author=TEXT,
    phase={**INT, "nullable": True},
    answered=FLAG,
    updated=DATE,
)
RUN = obj(
    id=INT,
    phase=TEXT,
    target=TEXT,
    kind=TEXT,
    decision=LINK,
    evaluator=TEXT,
    created=DATE,
    total=INT,
    pending=INT,
    ready=INT,
)
NOTICE = obj(
    id=INT, subject=TEXT, audience=TEXT, queued=INT, accepted=INT, failed=INT
)
NOTIFICATIONS = obj(challenge_updates=FLAG)
BINARY = {(200, "application/octet-stream"): FILE}

# Response fields listed here are stable across roles. Hosts receive additional
# fields when authorized. Some views also vary by action, phase or split.
READS = {
    "catalog.catalog": page(CHALLENGE),
    "catalog.cards": page(
        obj(
            id=INT,
            title=TEXT,
            creator=obj(id=INT, team_name=TEXT),
            start_date=DATE,
            end_date=DATE,
            short_description=LINK,
            domain=LINK,
            domain_name=LINK,
            image=LINK,
            list_tags=many(TEXT),
            has_prize=FLAG,
            published=FLAG,
            approved_by_admin=FLAG,
        )
    ),
    "catalog.hosted": page(
        obj(
            id=INT,
            title=TEXT,
            creator=OBJ,
            approved_by_admin=FLAG,
            published=FLAG,
            is_approval_requested=FLAG,
            start_date=DATE,
            end_date=DATE,
        )
    ),
    "catalog.detail": CHALLENGE,
    "discovery.index": {
        "type": "object",
        "additionalProperties": obj(
            team_count=INT,
            phase_count=INT,
            submission_count=INT,
            starred=FLAG,
            joined=FLAG,
        ),
    },
    "public.verified": obj(verified=FLAG, pending_email=LINK),
    "announcements.notifications": NOTIFICATIONS,
    "announcements.announcements": many(NOTICE),
    "rankings.schedule": obj(
        phases=many(PHASE),
        splits=many(SPLIT),
        can_review=FLAG,
        is_challenge_host=FLAG,
        datetime_now=DATE,
        participant_team={**TEAM, "nullable": True},
        approved=FLAG,
    ),
    "rankings.rankings": obj(
        rows=many(
            obj(
                rank=INT,
                team=LINK,
                scores=many({}),
                masked=FLAG,
                own=FLAG,
                public=FLAG,
            )
        ),
        descending=FLAG,
        precision=INT,
        can_review=FLAG,
    ),
    "control.preferences": SETTING,
    "control.worker_activity": obj(recent=many(OBJ), local=FLAG, remote=FLAG),
    "history.history": page(
        obj(
            id=INT,
            method_name=LINK,
            is_public=FLAG,
            status=TEXT,
            submitted_at=DATE,
            scores=many(OBJ),
        )
    ),
    "history.counts": {
        "type": "object",
        "additionalProperties": {
            "type": "object",
            "additionalProperties": INT,
        },
    },
    "registration.counts": {"type": "object", "additionalProperties": INT},
    "registration.participation": obj(
        count=INT,
        local_sample=FLAG,
        local_cli_available=FLAG,
        local_evaluator={**choice("binary", "lines"), "nullable": True},
        public=OBJ,
    ),
    "entries.lookup": obj(challenge=INT, submission=INT, file=TEXT),
    "runs.runs": many(RUN),
    "runs.review": RUN,
    "discussions.topics": obj(count=INT, results=many(TOPIC)),
    "discussions.thread": obj(**TOPIC["properties"], replies=many(OBJ)),
    "teams.host_teams": page(TEAM),
    "teams.host_detail": TEAM,
    "teams.ParticipantTeams": page(TEAM),
    "invitations.accept": obj(challenge_id=INT, registration=FLAG),
}
WRITES = {
    "public.contact": {201: MESSAGE},
    "control.request_approval": {200: obj(requested=FLAG)},
    "control.preferences": {200: SETTING},
    "creation.create": {
        200: obj(title=TEXT, phases=INT, splits=INT),
        201: obj(id=INT, title=TEXT),
    },
    "assets.change_file": {200: obj(updated=FLAG)},
    "discussions.topics": {201: ID},
    "discussions.thread": {201: ID},
    "entries.entry_action": {200: ID},
    "registration.approval": {200: obj(approved=FLAG)},
    "upload.Upload": {201: obj(id=INT, status=TEXT)},
    "upload.UploadLink": {
        200: obj(message=TEXT, is_public=FLAG, visibility_message=TEXT)
    },
    "upload.Rerun": {200: OBJ},
    "upload.Resume": {200: OBJ},
    "runs.runs": {
        200: obj(revision=TEXT, selected=INT, counts=OBJ, entries=many(OBJ)),
        201: RUN,
    },
    "runs.review": {200: RUN},
    "announcements.notifications": {200: NOTIFICATIONS},
    "announcements.announcements": {
        200: obj(**NOTICE["properties"], revision=TEXT)
    },
    "session.change_address": {200: MESSAGE},
    "session.resend": {200: MESSAGE},
    "invitations.invite": {200: obj(success=TEXT, invalid_emails=many(TEXT))},
    "invitations.accept": {200: OBJ},
    "teams.ParticipantTeams": {201: TEAM},
    "teams.host_detail": {200: TEAM},
    "teams.HostInvite": {202: OBJ},
    "teams.ParticipantInvite": {202: OBJ},
    "original.Join": {201: None},
}
FILE_REQUESTS = {
    "assets.change_file": obj(
        image=FILE,
        test_annotation=FILE,
        evaluation_script=FILE,
        phase=INT,
        confirmation=TEXT,
    ),
    "upload.Upload": obj(
        input_file=FILE,
        status=choice("submitting"),
        method_name=TEXT,
        method_description=TEXT,
        project_url=TEXT,
        publication_url=TEXT,
        submission_metadata=TEXT,
        is_public=FLAG,
    ),
}
REQUESTS = {
    "control.preferences": obj(
        challenge=OBJ,
        revision=TEXT,
        phase=OBJ,
        split=OBJ,
        sponsors=many(OBJ),
        prizes=many(OBJ),
    ),
    "entries.entry_action": obj(
        method_name=TEXT,
        method_description=TEXT,
        is_baseline=FLAG,
        is_public=FLAG,
        is_verified_by_host=FLAG,
        is_flagged=FLAG,
        replace=INT,
        status=choice("cancelled"),
    ),
    "upload.UploadLink": obj(
        file_url=TEXT,
        method_name=TEXT,
        method_description=TEXT,
        project_url=TEXT,
        publication_url=TEXT,
    ),
    "registration.approval": obj(approved=FLAG),
    "teams.host_detail": obj(team_name=TEXT, team_url=TEXT),
    "teams.ParticipantTeams": obj(team_name=TEXT, team_url=TEXT),
    "teams.HostInvite": obj(email=TEXT),
    "teams.ParticipantInvite": obj(email=TEXT),
    "runs.review": obj(action=choice("release", "discard")),
    "announcements.notifications": NOTIFICATIONS,
    "session.change_address": obj(email=TEXT),
    "invitations.invite": obj(emails=many(TEXT)),
    "invitations.accept": obj(first_name=TEXT, last_name=TEXT, password=TEXT),
}


class BrowserSchema(AutoSchema):
    @property
    def handler(self):
        cls = type(self.view)
        return (
            f"{cls.__module__.removeprefix('nextweb.')}.{cls.__name__}"
            if cls.__module__.startswith("nextweb.")
            else None
        )

    def get_operation_id(self):
        handler = self.handler
        if handler and handler not in {
            "original.Restricted",
            "session.SignIn",
        }:
            if handler == "catalog.catalog" and "featured" in self.path:
                handler = "catalog.featured"
            if handler == "catalog.cards" and "featured" in self.path:
                handler = "catalog.featured_cards"
            return (
                "web_" + handler.replace(".", "_") + "_" + self.method.lower()
            )
        if handler == "session.SignIn" and not self.path.endswith("/"):
            return "auth_login_without_slash"
        from .legacy_docs import lookup

        if self.method == "GET" and lookup(self.view, self.method):
            cls = type(self.view)
            if handler == "original.Restricted":
                cls = cls.__bases__[0]
            return cls.__name__
        return super().get_operation_id()

    def get_response_serializers(self):
        handler = self.handler
        if handler == "entries.artifact":
            return BINARY
        if handler == "assets.cover":
            return {(200, "image/jpeg", "image/webp", "image/png"): FILE}
        if handler == "discussions.thread" and self.method == "PATCH":
            return {200: obj(pin={**INT, "nullable": True})}
        if (
            handler
            in {
                "discussions.thread",
                "discussions.remove_reply",
                "registration.participation",
                "control.preferences",
            }
            and self.method == "DELETE"
        ):
            return {204: None}
        if self.method == "GET" and handler in READS:
            return {200: READS[handler]}
        if self.method != "GET" and handler in WRITES:
            return WRITES[handler]
        from .legacy_docs import lookup

        contract = lookup(self.view, self.method)
        if contract:
            return contract[0]
        return super().get_response_serializers()

    def get_request_serializer(self):
        from .legacy_docs import lookup

        contract = lookup(self.view, self.method)
        if contract:
            body = contract[1]
            if isinstance(body, dict) and "type" in body:
                return {"application/json": body}
            return body
        handler = self.handler
        if not handler:
            return super().get_request_serializer()
        if handler in FILE_REQUESTS:
            return {"multipart/form-data": FILE_REQUESTS[handler]}
        if handler == "creation.create":
            from .creation import Draft

            return {
                "application/json": Draft,
                "multipart/form-data": obj(
                    mode=choice("validate", "create"), zip_configuration=FILE
                ),
            }
        from web.serializers import ContactSerializer

        from .discussions import Message, Question
        from .run_plan import RunRequest

        known = {
            **REQUESTS,
            "runs.runs": RunRequest,
            "public.contact": ContactSerializer,
            "discussions.topics": Question,
            "discussions.thread": Message
            if self.method == "POST"
            else obj(pin={**INT, "nullable": True}),
            "announcements.announcements": obj(
                mode=choice("preview", "test", "send"),
                audience=choice("approved", "pending", "active"),
                subject=TEXT,
                message=TEXT,
                previous_end=DATE,
                revision=TEXT,
                id=INT,
            ),
        }
        if handler in known:
            return {"application/json": known[handler]}
        if handler in WRITES:
            return None
        return super().get_request_serializer()

    def get_override_parameters(self):
        parameters = super().get_override_parameters()
        if self.method == "GET":
            from .discussions import Filters
            from .history import HistoryFilters

            return parameters + {
                "entries.lookup": [
                    OpenApiParameter("submission", int),
                    OpenApiParameter("field"),
                    OpenApiParameter("bucket"),
                    OpenApiParameter("key"),
                ],
                "rankings.rankings": [
                    OpenApiParameter("metric"),
                    OpenApiParameter("include_private", enum=["0", "1"]),
                ],
                "history.history": [
                    HistoryFilters,
                    OpenApiParameter("page", int),
                ],
                "discussions.topics": [Filters],
            }.get(self.handler, [])
        return parameters


def action_names(result, **kwargs):
    """Several old @extend_schema decorators share an id across distinct actions."""
    for path, operations in result["paths"].items():
        for method, operation in operations.items():
            name = operation.get("operationId")
            if name == "download_all_submissions" and method == "post":
                operation["operationId"] = "download_selected_submissions"
            elif name == "update_allowed_email_ids" and method == "delete":
                operation["operationId"] = "remove_allowed_email_ids"
            elif name == "update_submission":
                action = "patch" if method == "patch" else "update"
                partial = (
                    "partially_evaluated_"
                    if "partially_evaluated" in path
                    else ""
                )
                operation["operationId"] = f"{action}_{partial}submission"
    return result
