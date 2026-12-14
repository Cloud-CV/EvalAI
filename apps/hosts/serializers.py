from base.utils import get_user_by_email
from django.contrib.auth.models import User
from django.db.models import Prefetch
from rest_framework import serializers

from .models import ChallengeHost, ChallengeHostTeam


class ChallengeHostTeamSerializer(serializers.ModelSerializer):
    created_by = serializers.SlugRelatedField(
        slug_field="username", queryset=User.objects.all()
    )

    def __init__(self, *args, **kwargs):
        super(ChallengeHostTeamSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            request = context.get("request")
            kwargs["data"]["created_by"] = request.user.username

    class Meta:
        model = ChallengeHostTeam
        fields = ("id", "team_name", "created_by", "team_url")


class ChallengeHostSerializer(serializers.ModelSerializer):
    status = serializers.ChoiceField(choices=ChallengeHost.STATUS_OPTIONS)
    permissions = serializers.ChoiceField(
        choices=ChallengeHost.PERMISSION_OPTIONS
    )
    user = serializers.SlugRelatedField(
        slug_field="username", queryset=User.objects.all()
    )

    def __init__(self, *args, **kwargs):
        super(ChallengeHostSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge_host_team = context.get("challenge_host_team")
            request = context.get("request")
            kwargs["data"]["team_name"] = challenge_host_team.pk
            kwargs["data"]["user"] = request.user.username

    class Meta:
        model = ChallengeHost
        fields = ("id", "user", "team_name", "status", "permissions")


class InviteHostToTeamSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def __init__(self, *args, **kwargs):
        super(InviteHostToTeamSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            self.challenge_host_team = context.get("challenge_host_team")
            self.user = context.get("request").user

    def validate_email(self, value):
        if value == self.user.email:
            raise serializers.ValidationError("A host cannot invite himself")
        try:
            get_user_by_email(value)
        except User.DoesNotExist:
            raise serializers.ValidationError("User does not exist")
        return value

    def save(self):
        email = self.validated_data.get("email")
        return ChallengeHost.objects.get_or_create(
            user=get_user_by_email(email),
            status=ChallengeHost.ACCEPTED,
            team_name=self.challenge_host_team,
            permissions=ChallengeHost.WRITE,
        )


def with_members(host_teams):
    """
    Load what HostTeamDetailSerializer shows with the teams themselves: each
    team's creator, and its members with their users, oldest first. Without
    it, the serializer reads these once per team and once per member.
    """
    return host_teams.select_related("created_by").prefetch_related(
        Prefetch(
            "challengehost_set",
            queryset=ChallengeHost.objects.select_related("user").order_by(
                "id"
            ),
        )
    )


class HostTeamDetailSerializer(serializers.ModelSerializer):
    """Serialize teams loaded with with_members()."""

    members = serializers.SerializerMethodField()
    created_by = serializers.SlugRelatedField(
        slug_field="username", queryset=User.objects.all()
    )

    class Meta:
        model = ChallengeHostTeam
        fields = ("id", "team_name", "created_by", "members", "team_url")

    def get_members(self, obj):
        serializer = ChallengeHostSerializer(
            obj.challengehost_set.all(), many=True
        )
        return serializer.data
