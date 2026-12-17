from base.admin import ImportExportTimeStampedAdmin
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import StreamingHttpResponse

from .membership_review import membership_review_rows
from .models import ChallengeHost, ChallengeHostTeam


@admin.register(ChallengeHostTeam)
class ChallengeHostTeamModelAdmin(ImportExportTimeStampedAdmin):
    raw_id_fields = ["created_by"]
    list_display = ("id", "team_name", "created_by", "team_url")
    search_fields = ("id", "team_name", "created_by__username")
    actions = ["review_memberships"]

    def has_review_memberships_permission(self, request):
        return (
            self.admin_site.has_permission(request)
            and self.has_view_permission(request)
            and request.user.has_perm("hosts.view_challengehost")
        )

    def review_memberships(self, request, queryset):
        if not self.has_review_memberships_permission(request):
            raise PermissionDenied
        response = StreamingHttpResponse(
            membership_review_rows(queryset),
            content_type="text/csv; charset=utf-8",
        )
        response["Content-Disposition"] = (
            'attachment; filename="host-membership-review.csv"'
        )
        response["Cache-Control"] = "private, no-store"
        return response

    review_memberships.allowed_permissions = ("review_memberships",)
    review_memberships.short_description = (
        "Download membership review for selected teams (CSV)"
    )


@admin.register(ChallengeHost)
class ChallengeHostAdmin(ImportExportTimeStampedAdmin):
    raw_id_fields = ["user", "team_name"]
    list_display = ("id", "user", "team_name", "status", "permissions")
    list_filter = ("status", "permissions")
    search_fields = ("id", "user__username", "team_name__team_name")
