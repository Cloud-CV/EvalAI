"""Private staging endpoints for liveness and session authentication."""

import hashlib

from base.views import health_check
from django.conf import settings
from django.contrib.auth import logout
from django.contrib.sessions.backends.cache import SessionStore
from django.core.cache import cache, caches
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import (
    sensitive_post_parameters,
    sensitive_variables,
)
from django.views.decorators.http import (
    require_GET,
    require_POST,
    require_safe,
)

from .gate import authenticate_session, stage_only


def secure(request):
    stage_only()
    if (
        not request.is_secure()
        or request.get_host() != settings.PRIVATE_AUTHORITY
        or request.META.get("QUERY_STRING")
    ):
        raise PermissionDenied


def within_limit(username):
    value = username.strip().casefold().encode()
    key = "private-access:login:" + hashlib.sha256(value).hexdigest()
    try:
        return cache.add(key, 1, 300) or 1 <= cache.incr(key) <= 6
    except Exception:  # Cache availability is required for authentication.
        return False


def confirm_absent(request, key):
    # Django 2.2 drops Memcached's delete result. An atomic add can only
    # succeed if the exact old entry is absent and the cache is reachable.
    # The one-second placeholder has no authentication data.
    original = SessionStore(session_key=key)
    try:
        sessions = caches[settings.SESSION_CACHE_ALIAS]
        if sessions.add(original.cache_key, {}, timeout=1):
            return True
    except Exception:
        pass
    # Prevent SessionMiddleware from discarding the cookie needed to retry.
    request.session = original
    return False


@never_cache
@require_GET
def session(request):
    secure(request)
    key = request.session.session_key
    signed_in = request.user.is_authenticated and request.user.is_active
    # A failed cache read also looks like a missing session to Django.
    if (
        key
        and not request.session.session_key
        and not confirm_absent(request, key)
    ):
        return HttpResponse(status=503)
    return JsonResponse({"csrf": get_token(request), "signedIn": signed_in})


@never_cache
@require_POST
@csrf_protect
@sensitive_post_parameters()
@sensitive_variables()
def change(request, operation):
    secure(request)
    if (
        request.META.get("HTTP_ORIGIN")
        != "https://" + settings.PRIVATE_AUTHORITY
        or request.content_type != "application/x-www-form-urlencoded"
    ):
        return HttpResponse(status=403)

    data = request.POST
    fields = {"username", "password"} if operation == "login" else {"intent"}
    if set(data) != fields or any(
        len(data.getlist(key)) != 1 or not data[key] for key in data
    ):
        return HttpResponse(status=400)
    if operation == "logout":
        if data["intent"] != "logout":
            return HttpResponse(status=400)
        key = request.session.session_key
        try:
            logout(request)
        except OSError:
            request.session = SessionStore(session_key=key)
            return HttpResponse(status=503)
        if key and not confirm_absent(request, key):
            return HttpResponse(status=503)
    else:
        if not within_limit(data["username"]):
            return HttpResponse(status=429)
        try:
            authenticate_session(request)
        except PermissionDenied:
            return HttpResponse(status=403)
    return HttpResponse(status=204)


urlpatterns = [
    path("api/health/", require_safe(health_check)),
    path("access/session", session),
    path("access/login", change, {"operation": "login"}),
    path("access/logout", change, {"operation": "logout"}),
]
