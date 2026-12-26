"""Local staff can complete a review without provisioning real cloud workers."""

from challenges.admin import ChallengeAdmin
from challenges.models import Challenge
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django.db import transaction

from .approval import missing_phases
from .models import HostChange


class LocalChallengeAdmin(ChallengeAdmin):
    action_form = ActionForm
    actions = [
        "approve_local_requests",
        "freeze_selected_challenges",
        "unfreeze_selected_challenges",
        "pause_selected_challenge_submissions",
        "unpause_selected_challenge_submissions",
    ]

    @admin.action(
        permissions=["change"], description="Approve selected local requests"
    )
    @transaction.atomic
    def approve_local_requests(self, request, queryset):
        approved = 0
        for challenge in (
            Challenge.objects.filter(
                pk__in=queryset.values("pk"),
                is_approval_requested=True,
                is_disabled=False,
                approved_by_admin=False,
            )
            .select_for_update()
            .order_by("pk")
        ):
            if not self.has_change_permission(
                request, challenge
            ) or missing_phases(challenge):
                continue
            challenge.approved_by_admin = True
            challenge.save(update_fields=["approved_by_admin", "modified_at"])
            HostChange.objects.create(
                challenge=challenge,
                actor=request.user,
                event="Approved by local staff",
            )
            self.log_change(request, challenge, "Approved local request")
            approved += 1
        self.message_user(
            request,
            f"Approved {approved} local request(s). Visibility is unchanged.",
            level=messages.SUCCESS if approved else messages.WARNING,
        )


if getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False) and settings.TEST:
    admin.site.unregister(Challenge)
    admin.site.register(Challenge, LocalChallengeAdmin)
