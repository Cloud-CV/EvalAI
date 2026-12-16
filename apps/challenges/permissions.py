from hosts.utils import is_user_a_host_of_challenge
from rest_framework import permissions


class IsChallengeCreator(permissions.BasePermission):
    """
    Permission class for edit/delete a challenge.
    """

    message = "Sorry, you are not allowed to perform this operation!"

    def has_permission(self, request, view):

        if request.method in permissions.SAFE_METHODS:
            return True
        if request.method in ["DELETE", "PATCH", "PUT", "POST"]:
            return is_user_a_host_of_challenge(
                request.user, request.parser_context["kwargs"]["challenge_pk"]
            )
        return False
