"""Add the web endpoints without moving the original API, admin or CLI."""

from django.urls import include, path

from evalai.urls import urlpatterns as original_urls

from . import (
    announcements,
    assets,
    catalog,
    control,
    creation,
    discovery,
    discussions,
    entries,
    history,
    invitations,
    original,
    public,
    rankings,
    registration,
    runs,
    session,
    teams,
    upload,
)

challenge_urls = [
    path("schedule/", rankings.schedule),
    path("rankings/<int:sid>/", rankings.rankings),
    path("runs/", runs.runs),
    path("runs/<int:rid>/", runs.review),
    path("announcements/", announcements.announcements),
    path("topics/", discussions.topics),
    path("topics/<int:tid>/", discussions.thread),
    path("topics/<int:tid>/replies/<int:rid>/", discussions.remove_reply),
    path("settings/", control.preferences),
    path("request-approval/", control.request_approval),
    path("activity/", control.worker_activity),
    path("files/", assets.change_file),
    path("cover/", assets.cover),
    path("phases/<int:pid>/submit/", upload.Upload.as_view()),
    path("phases/<int:pid>/submit-link/", upload.UploadLink.as_view()),
    path("phases/<int:pid>/history/", history.history),
    path("entries/counts/", history.counts),
    path("entries/<int:sid>/rerun/", upload.Rerun.as_view()),
    path("entries/<int:sid>/resume/", upload.Resume.as_view()),
    path("participation/", registration.participation),
    path("teams/counts/", registration.counts),
    path("teams/<int:tid>/approval/", registration.approval),
    path("entries/<int:sid>/", entries.entry_action),
    path("entries/<int:sid>/files/<str:kind>/", entries.artifact),
]
urlpatterns = [
    path("internal/cli/api/", include("nextweb.cli")),
    *original.urlpatterns,
    path("api/challenges/challenge/all/approved/public", catalog.catalog),
    path("api/challenges/featured/", catalog.catalog, {"featured": True}),
    path("api/challenges/challenge/<int:pk>/", catalog.detail),
    path("api/next/catalog/", catalog.cards),
    path("api/next/catalog/featured/", catalog.cards, {"featured": True}),
    path("api/next/hosted/", catalog.hosted),
    path("api/hosts/challenge_host_team/", teams.host_teams),
    path(
        "api/participants/participant_team", teams.ParticipantTeams.as_view()
    ),
    path(
        "api/participants/participant_team/<int:pk>/invite",
        teams.ParticipantInvite.as_view(),
    ),
    path("api/next/challenges/<int:cid>/", include(challenge_urls)),
    path("api/next/teams/<int:tid>/create/", creation.create),
    path("api/hosts/challenge_host_team/<int:pk>", teams.host_detail),
    path(
        "api/hosts/challenge_host_teams/<int:pk>/invite",
        teams.HostInvite.as_view(),
    ),
    path("api/next/index/", discovery.index),
    path("api/next/notifications/", announcements.notifications),
    path("api/next/contact/", public.contact),
    path("api/next/verified/", public.verified),
    path("api/next/submission-files/", entries.lookup),
    path("api/challenges/<int:cid>/send-invitation/", invitations.invite),
    path(
        "api/challenges/<slug:invitation_key>/accept-invitation/",
        invitations.accept,
    ),
    path("api/accounts/user/update_email/", session.change_address),
    path("api/accounts/user/resend_email_verification/", session.resend),
    path("api/auth/login/", session.SignIn.as_view()),
    path("api/auth/login", session.SignIn.as_view()),
    *original_urls,
]
