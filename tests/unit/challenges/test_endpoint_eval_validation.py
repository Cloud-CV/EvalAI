import json

from challenges.admin import ChallengeAdminForm
from challenges.models import Challenge, ChallengePhase
from challenges.serializers import ZipChallengeSerializer
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict
from django.test import TestCase
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from participants.models import ParticipantTeam
from rest_framework import serializers


class EndpointEvalValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            username="endpoint_host", email="endpoint_host@evalai.com"
        )
        self.host_team = ChallengeHostTeam.objects.create(
            team_name="Endpoint Hosts", created_by=self.user
        )
        self.participant_team = ParticipantTeam.objects.create(
            team_name="Endpoint Participants", created_by=self.user
        )
        self.challenge = Challenge.objects.create(
            title="Endpoint Challenge",
            creator=self.host_team,
            queue="endpoint-eval-queue",
            evaluation_script=SimpleUploadedFile(
                "evaluation_script.zip", b"Dummy script"
            ),
        )
        self.phase = ChallengePhase.objects.create(
            name="Test Phase",
            description="Endpoint test phase",
            codename="test",
            challenge=self.challenge,
        )

    def _admin_form(self, **changes):
        data = {
            key: value
            for key, value in model_to_dict(self.challenge).items()
            if value is not None
        }
        data.update(changes)
        return ChallengeAdminForm(data=data, instance=self.challenge)

    def _create_active_submission(self):
        return Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.phase,
            created_by=self.user,
            status=Submission.SUBMITTED,
            input_file=SimpleUploadedFile("sub.json", b"{}"),
        )

    def test_admin_form_normalizes_valid_endpoint_config(self):
        form = self._admin_form(
            is_endpoint_evaluation=True,
            endpoint_eval_config=json.dumps({"concurrency": 4}),
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["endpoint_eval_config"]["concurrency"], 4
        )
        self.assertEqual(
            form.cleaned_data["endpoint_eval_config"]["protocol"],
            "openai_chat_completions",
        )

    def test_admin_form_rejects_conflicting_mode_and_bad_config(self):
        conflict = self._admin_form(
            is_endpoint_evaluation=True,
            remote_evaluation=True,
        )
        self.assertFalse(conflict.is_valid())

        bad_cfg = self._admin_form(
            is_endpoint_evaluation=True,
            endpoint_eval_config=json.dumps({"unknown_key": 1}),
        )
        self.assertFalse(bad_cfg.is_valid())

    def test_admin_form_blocks_mode_toggle_with_active_submission(self):
        self._create_active_submission()
        form = self._admin_form(
            is_endpoint_evaluation=True,
            endpoint_eval_config=json.dumps({"concurrency": 2}),
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot change is_endpoint_evaluation while submissions "
            "are queued or running.",
            form.non_field_errors(),
        )

    def test_admin_form_clears_config_when_disabling_endpoint_mode(self):
        self.challenge.is_endpoint_evaluation = True
        self.challenge.endpoint_eval_config = {
            "protocol": "openai_chat_completions",
            "concurrency": 2,
        }
        self.challenge.save()

        form = self._admin_form(is_endpoint_evaluation=False)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["endpoint_eval_config"])

    def test_zip_serializer_enables_and_normalizes_endpoint_config(self):
        serializer = ZipChallengeSerializer(
            self.challenge,
            data={
                "is_endpoint_evaluation": True,
                "endpoint_eval_config": {"concurrency": 3},
            },
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertTrue(updated.is_endpoint_evaluation)
        self.assertEqual(updated.endpoint_eval_config["concurrency"], 3)
        self.assertEqual(
            updated.endpoint_eval_config["protocol"],
            "openai_chat_completions",
        )

    def test_zip_serializer_rejects_conflicting_mode_and_bad_config(self):
        conflict = ZipChallengeSerializer(
            self.challenge,
            data={
                "is_endpoint_evaluation": True,
                "is_docker_based": True,
            },
            partial=True,
        )
        self.assertFalse(conflict.is_valid())

        bad_cfg = ZipChallengeSerializer(
            self.challenge,
            data={
                "is_endpoint_evaluation": True,
                "endpoint_eval_config": {"bad_key": True},
            },
            partial=True,
        )
        self.assertFalse(bad_cfg.is_valid())

    def test_zip_serializer_disables_endpoint_mode_and_clears_config(self):
        self.challenge.is_endpoint_evaluation = True
        self.challenge.endpoint_eval_config = {
            "protocol": "openai_chat_completions",
            "concurrency": 2,
        }
        self.challenge.save()

        serializer = ZipChallengeSerializer(
            self.challenge,
            data={"is_endpoint_evaluation": False},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertFalse(updated.is_endpoint_evaluation)
        self.assertIsNone(updated.endpoint_eval_config)

    def test_zip_serializer_blocks_mode_toggle_with_active_submission(self):
        self._create_active_submission()
        serializer = ZipChallengeSerializer(
            self.challenge,
            data={"is_endpoint_evaluation": True},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())

        direct = ZipChallengeSerializer(self.challenge)
        with self.assertRaises(serializers.ValidationError):
            direct.update(self.challenge, {"is_endpoint_evaluation": True})

    def test_zip_serializer_non_mode_update_succeeds(self):
        serializer = ZipChallengeSerializer(
            self.challenge,
            data={"title": "Updated Endpoint Challenge"},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.title, "Updated Endpoint Challenge")
