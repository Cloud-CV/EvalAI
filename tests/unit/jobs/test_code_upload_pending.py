import importlib
import os
import shutil
from datetime import timedelta
from unittest import mock

from challenges.aws_utils import (
    _resolve_nodegroup_name,
    get_spot_quota_exceeded,
    record_spot_launch_failures,
)
from challenges.models import (
    Challenge,
    ChallengeEvaluationCluster,
    ChallengePhase,
)
from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.code_upload_pending import (
    STALE_GRACE,
    UNKNOWN_TIME_LIMIT_MARGIN,
    can_move_to_on_demand,
    get_code_upload_job_timing,
    get_code_upload_pending_breakdown,
    get_stale_pending_submissions,
    has_live_worker,
    is_move_to_on_demand,
)
from jobs.models import Submission
from jobs.tasks import (
    SPOT_LAUNCH_LOOKBACK,
    STALE_SUBMISSION_STDERR,
    alert_on_failed_spot_launches,
    fail_stale_code_upload_submissions,
)
from participants.models import ParticipantTeam

MEDIA_ROOT = "/tmp/evalai-code-upload-pending"
TIME_LIMIT_SECONDS = 2 * 60 * 60
MAX_QUEUE_WAIT_SECONDS = 48 * 60 * 60


@override_settings(
    MEDIA_ROOT=MEDIA_ROOT,
    CODE_UPLOAD_MAX_QUEUE_WAIT_SECONDS=MAX_QUEUE_WAIT_SECONDS,
)
class CodeUploadPendingTestCase(TestCase):
    def setUp(self):
        os.makedirs(MEDIA_ROOT, exist_ok=True)
        self.now = timezone.now()
        self.user = User.objects.create(
            username="host", email="host@test.com", password="password"
        )
        self.participant_team = ParticipantTeam.objects.create(
            team_name="Participant Team", created_by=self.user
        )
        host_team = ChallengeHostTeam.objects.create(
            team_name="Host Team", created_by=self.user
        )
        self.challenge = Challenge.objects.create(
            title="Code Upload Challenge",
            description="Description",
            terms_and_conditions="Terms",
            submission_guidelines="Guidelines",
            creator=host_team,
            start_date=self.now - timedelta(days=10),
            end_date=self.now + timedelta(days=10),
            is_docker_based=True,
            is_static_dataset_code_upload=True,
            remote_evaluation=False,
            submission_time_limit=TIME_LIMIT_SECONDS,
            workers=1,
        )
        self.phase = ChallengePhase.objects.create(
            name="Phase",
            description="Description",
            leaderboard_public=False,
            is_public=True,
            start_date=self.now - timedelta(days=10),
            end_date=self.now + timedelta(days=10),
            challenge=self.challenge,
            codename="phase",
            test_annotation=SimpleUploadedFile(
                "annotation.txt", b"annotation", content_type="text/plain"
            ),
        )

    def tearDown(self):
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def make_submission(self, status, **fields):
        """Create a submission, then set fields that save() would override."""
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.phase,
            created_by=self.user,
            status=Submission.SUBMITTED,
            input_file=SimpleUploadedFile(
                "image.json", b"{}", content_type="application/json"
            ),
        )
        Submission.objects.filter(pk=submission.pk).update(
            status=status, **fields
        )
        submission.refresh_from_db()
        return submission

    def ago(self, **kwargs):
        return self.now - timedelta(**kwargs)

    # Deadlines: the waiting/queued limit is time limit + queue wait + grace
    # (51 hours here), and the running limit is time limit + grace (3 hours).
    def waiting_limit(self):
        return (
            timedelta(seconds=TIME_LIMIT_SECONDS + MAX_QUEUE_WAIT_SECONDS)
            + STALE_GRACE
        )

    def running_limit(self):
        return timedelta(seconds=TIME_LIMIT_SECONDS) + STALE_GRACE

    def breakdown(self):
        return get_code_upload_pending_breakdown(self.challenge, now=self.now)


@override_settings(CODE_UPLOAD_MAX_QUEUE_WAIT_SECONDS=100)
class JobTimingTest(SimpleTestCase):
    NOW = timezone.now()
    WAIT = timedelta(seconds=100)
    PAD = UNKNOWN_TIME_LIMIT_MARGIN

    def timing(
        self,
        status,
        reported=None,
        recorded_limit=None,
        recorded_deadline=None,
        challenge=60,
    ):
        return get_code_upload_job_timing(
            status,
            self.NOW,
            reported,
            recorded_limit,
            recorded_deadline,
            challenge,
        )

    def test_a_reported_limit_is_the_jobs_own(self):
        """Queued Jobs may also wait for a GPU; running ones have only their
        limit left. It wins even over a limit recorded before a restart."""
        for reported in (7200, "7200"):
            with self.subTest(reported=reported):
                self.assertEqual(
                    self.timing(Submission.QUEUED, reported),
                    (7200, self.NOW + timedelta(seconds=7200) + self.WAIT),
                )
                self.assertEqual(
                    self.timing(
                        Submission.RUNNING, reported, recorded_limit=86400
                    ),
                    (7200, self.NOW + timedelta(seconds=7200)),
                )

    def test_running_reuses_the_limit_reported_when_queued(self):
        self.assertEqual(
            self.timing(Submission.RUNNING, None, recorded_limit=86400),
            (86400, self.NOW + timedelta(seconds=86400)),
        )

    def test_an_unknown_limit_pads_the_challenges(self):
        """The worker may have started before the host lowered the limit."""
        for reported in (None, "", "soon", -5):
            with self.subTest(reported=reported):
                self.assertEqual(
                    self.timing(Submission.QUEUED, reported),
                    (
                        None,
                        self.NOW
                        + timedelta(seconds=60)
                        + self.PAD
                        + self.WAIT,
                    ),
                )
                self.assertEqual(
                    self.timing(Submission.RUNNING, reported),
                    (None, self.NOW + timedelta(seconds=60) + self.PAD),
                )

    def test_an_unknown_running_deadline_never_moves_earlier(self):
        """A limit lowered between the queued and running reports of an
        older worker must not bring the deadline forward."""
        queued_deadline = self.NOW + timedelta(days=5)
        self.assertEqual(
            self.timing(Submission.RUNNING, recorded_deadline=queued_deadline),
            (None, queued_deadline),
        )
        later = self.NOW + timedelta(seconds=60) + self.PAD
        self.assertEqual(
            self.timing(
                Submission.RUNNING,
                recorded_deadline=self.NOW - timedelta(days=1),
            ),
            (None, later),
        )


class RecordDeadlinesOfRunningJobsTest(CodeUploadPendingTestCase):
    """Migration 0029 records deadlines for Jobs already in flight."""

    def migrate(self):
        migration = importlib.import_module(
            "jobs.migrations.0029_submission_job_time_limit_and_deadline"
        )
        migration.record_deadlines_of_running_jobs(django_apps, None)

    def test_records_padded_deadlines_for_jobs_in_flight(self):
        """Their worker's limit is unknown, so the challenge's is padded."""
        running = self.make_submission(
            Submission.RUNNING, started_at=self.ago(hours=1)
        )
        queued = self.make_submission(
            Submission.QUEUED, started_at=self.ago(hours=1)
        )
        rerun = self.make_submission(
            Submission.RUNNING,
            started_at=None,
            rerun_resumed_at=self.ago(hours=2),
        )

        self.migrate()

        padded = (
            timedelta(seconds=TIME_LIMIT_SECONDS) + UNKNOWN_TIME_LIMIT_MARGIN
        )
        wait = timedelta(seconds=MAX_QUEUE_WAIT_SECONDS)
        for submission, deadline in (
            (running, self.ago(hours=1) + padded),
            (queued, self.ago(hours=1) + padded + wait),
            (rerun, self.ago(hours=2) + padded),
        ):
            with self.subTest(status=submission.status):
                submission.refresh_from_db()
                self.assertIsNone(submission.job_time_limit)
                self.assertEqual(submission.job_deadline_at, deadline)

    def test_a_later_lower_limit_no_longer_makes_them_stale(self):
        running = self.make_submission(
            Submission.RUNNING, started_at=self.ago(hours=1, minutes=30)
        )
        self.migrate()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            submission_time_limit=60
        )
        self.challenge.refresh_from_db()

        self.assertFalse(
            get_stale_pending_submissions(self.challenge, now=self.now)
            .filter(pk=running.pk)
            .exists()
        )
        self.assertEqual(self.breakdown()["pending_submissions"], 1)

    def test_a_limit_lowered_before_the_migration_is_padded(self):
        """A 24 hour Job started 3 hours ago, after which the host lowered the
        limit to 1 hour: it is not stuck, and is judged so only once the
        lowered limit, the margin and the grace have all passed."""
        Challenge.objects.filter(pk=self.challenge.pk).update(
            submission_time_limit=60 * 60
        )
        self.challenge.refresh_from_db()
        in_flight = self.make_submission(
            Submission.RUNNING, started_at=self.ago(hours=3)
        )
        abandoned = self.make_submission(
            Submission.RUNNING,
            started_at=self.now
            - timedelta(hours=1)
            - UNKNOWN_TIME_LIMIT_MARGIN
            - STALE_GRACE
            - timedelta(minutes=1),
        )

        self.migrate()

        self.assertEqual(
            list(
                get_stale_pending_submissions(
                    self.challenge, now=self.now
                ).values_list("pk", flat=True)
            ),
            [abandoned.pk],
        )
        in_flight.refresh_from_db()
        self.assertEqual(in_flight.status, Submission.RUNNING)

    def test_leaves_other_submissions_alone(self):
        recorded = self.now + timedelta(days=1)
        has_deadline = self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(hours=1),
            job_time_limit=5,
            job_deadline_at=recorded,
        )
        waiting = self.make_submission(Submission.SUBMITTED)
        other_challenge = self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(hours=1),
            challenge_phase=self.other_phase(),
        )

        self.migrate()

        has_deadline.refresh_from_db()
        self.assertEqual(has_deadline.job_time_limit, 5)
        self.assertEqual(has_deadline.job_deadline_at, recorded)
        for submission in (waiting, other_challenge):
            submission.refresh_from_db()
            self.assertIsNone(submission.job_deadline_at)

    def other_phase(self):
        """A phase of a challenge that is not Docker-based."""
        challenge = Challenge.objects.create(
            title="Prediction Upload Challenge",
            description="Description",
            terms_and_conditions="Terms",
            submission_guidelines="Guidelines",
            creator=self.challenge.creator,
            start_date=self.ago(days=10),
            end_date=self.now + timedelta(days=10),
            is_docker_based=False,
            submission_time_limit=TIME_LIMIT_SECONDS,
        )
        return ChallengePhase.objects.create(
            name="Phase",
            description="Description",
            leaderboard_public=False,
            is_public=True,
            start_date=self.ago(days=10),
            end_date=self.now + timedelta(days=10),
            challenge=challenge,
            codename="other",
            test_annotation=SimpleUploadedFile(
                "annotation.txt", b"annotation", content_type="text/plain"
            ),
        )


class PendingBreakdownTest(CodeUploadPendingTestCase):
    def test_counts_every_fresh_pending_submission_with_a_worker(self):
        self.make_submission(Submission.SUBMITTED)
        self.make_submission(Submission.QUEUED, started_at=self.ago(hours=1))
        self.make_submission(Submission.RUNNING, started_at=self.ago(hours=1))
        self.make_submission(Submission.RESUMING)
        self.make_submission(Submission.FINISHED)

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 4)
        self.assertEqual(
            result["status_counts"],
            {"running": 1, "submitted": 1, "queued": 1, "resuming": 1},
        )
        self.assertEqual(
            result["excluded"],
            {"awaiting_scoring": 0, "stale": 0, "waiting_for_worker": 0},
        )
        self.assertTrue(result["has_worker"])

    def test_without_a_worker_only_submissions_with_a_job_count(self):
        # Nothing can create a Job for submitted or resuming submissions, but
        # queued and running ones already have a Job that Kubernetes runs.
        for workers in (None, 0):
            with self.subTest(workers=workers):
                Submission.objects.all().delete()
                Challenge.objects.filter(pk=self.challenge.pk).update(
                    workers=workers
                )
                self.challenge.refresh_from_db()
                self.make_submission(Submission.SUBMITTED)
                self.make_submission(Submission.RESUMING)
                self.make_submission(
                    Submission.QUEUED, started_at=self.ago(minutes=5)
                )
                self.make_submission(
                    Submission.RUNNING, started_at=self.ago(minutes=5)
                )

                result = self.breakdown()

                self.assertEqual(result["pending_submissions"], 2)
                self.assertEqual(result["excluded"]["waiting_for_worker"], 2)
                self.assertFalse(result["has_worker"])

    def test_ec2_workers_count_as_live(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            workers=None, uses_ec2_worker=True
        )
        self.challenge.refresh_from_db()
        self.assertTrue(has_live_worker(self.challenge))
        self.make_submission(Submission.SUBMITTED)

        self.assertEqual(self.breakdown()["pending_submissions"], 1)

    def test_stale_submissions_are_not_counted(self):
        just_inside = timedelta(minutes=1)
        just_outside = timedelta(minutes=1)
        fresh = [
            self.make_submission(
                Submission.SUBMITTED,
                submitted_at=self.now - self.waiting_limit() + just_inside,
            ),
            self.make_submission(
                Submission.QUEUED,
                started_at=self.now - self.waiting_limit() + just_inside,
            ),
            self.make_submission(
                Submission.RUNNING,
                started_at=self.now - self.running_limit() + just_inside,
            ),
        ]
        stale = [
            self.make_submission(
                Submission.SUBMITTED,
                submitted_at=self.now - self.waiting_limit() - just_outside,
            ),
            self.make_submission(
                Submission.RESUMING,
                submitted_at=self.ago(days=30),
                rerun_resumed_at=self.now
                - self.waiting_limit()
                - just_outside,
            ),
            self.make_submission(
                Submission.QUEUED,
                started_at=self.now - self.waiting_limit() - just_outside,
            ),
            self.make_submission(
                Submission.RUNNING,
                started_at=self.now - self.running_limit() - just_outside,
            ),
        ]

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], len(fresh))
        self.assertEqual(result["excluded"]["stale"], len(stale))
        self.assertCountEqual(
            get_stale_pending_submissions(
                self.challenge, now=self.now
            ).values_list("pk", flat=True),
            [submission.pk for submission in stale],
        )

    def test_a_rerun_is_not_stale_because_of_the_originals_start_time(self):
        # A re-run copies the original submission, started_at included, and
        # sets rerun_resumed_at. Waiting time counts from the re-run.
        self.make_submission(
            Submission.SUBMITTED,
            submitted_at=self.ago(days=30),
            started_at=self.ago(days=30),
            rerun_resumed_at=self.ago(minutes=5),
        )

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 1)
        self.assertEqual(result["excluded"]["stale"], 0)

    def test_a_recorded_deadline_outlasts_a_lowered_time_limit(self):
        """A host lowering the limit does not shorten a Job already made."""
        started = self.ago(hours=3)
        running = self.make_submission(
            Submission.RUNNING,
            started_at=started,
            job_deadline_at=started + timedelta(hours=24),
        )
        queued = self.make_submission(
            Submission.QUEUED,
            started_at=started,
            job_deadline_at=started + timedelta(hours=72),
        )
        Challenge.objects.filter(pk=self.challenge.pk).update(
            submission_time_limit=60 * 60
        )
        self.challenge.refresh_from_db()

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 2)
        self.assertFalse(
            get_stale_pending_submissions(self.challenge, now=self.now)
            .filter(pk__in=[running.pk, queued.pk])
            .exists()
        )

    def test_stale_once_past_the_recorded_deadline_and_grace(self):
        past = self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(minutes=10),
            job_deadline_at=self.now - STALE_GRACE - timedelta(minutes=1),
        )
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(days=3),
            job_deadline_at=self.now - STALE_GRACE + timedelta(minutes=1),
        )

        self.assertEqual(
            list(
                get_stale_pending_submissions(
                    self.challenge, now=self.now
                ).values_list("pk", flat=True)
            ),
            [past.pk],
        )

    def test_every_count_comes_from_one_query(self):
        """Separate queries could see different submissions and add up to a
        false zero, which would scale the nodegroup down."""
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=None)
        self.challenge.refresh_from_db()
        self.make_submission(Submission.SUBMITTED)
        self.make_submission(Submission.RUNNING, started_at=self.ago(days=3))

        with self.assertNumQueries(1):
            result = self.breakdown()

        self.assertEqual(result["status_counts"]["submitted"], 1)
        self.assertEqual(result["status_counts"]["running"], 1)
        self.assertEqual(result["excluded"]["stale"], 1)
        self.assertEqual(result["excluded"]["waiting_for_worker"], 1)

    def test_static_submission_waiting_for_scoring_is_not_counted(self):
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(minutes=20),
            submission_input_file="submission_files/predictions.pkl",
        )
        self.make_submission(
            Submission.RUNNING, started_at=self.ago(minutes=5)
        )

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 1)
        self.assertEqual(result["excluded"]["awaiting_scoring"], 1)

    def test_uploaded_file_does_not_matter_for_other_challenges(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_static_dataset_code_upload=False
        )
        self.challenge.refresh_from_db()
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(minutes=20),
            submission_input_file="submission_files/predictions.pkl",
        )

        self.assertEqual(self.breakdown()["pending_submissions"], 1)

    def test_each_submission_is_excluded_once(self):
        # Waiting for scoring takes precedence over stale, and stale over
        # waiting for a worker, so the count never goes negative.
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=None)
        self.challenge.refresh_from_db()
        old = self.now - self.waiting_limit() - timedelta(hours=1)
        self.make_submission(
            Submission.RUNNING,
            started_at=old,
            submission_input_file="submission_files/predictions.pkl",
        )
        self.make_submission(Submission.SUBMITTED, submitted_at=old)
        self.make_submission(Submission.SUBMITTED)

        result = self.breakdown()

        self.assertEqual(
            result["excluded"],
            {"awaiting_scoring": 1, "stale": 1, "waiting_for_worker": 1},
        )
        self.assertEqual(result["pending_submissions"], 0)

    def test_stale_list_leaves_out_submissions_waiting_for_scoring(self):
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(days=5),
            submission_input_file="submission_files/predictions.pkl",
        )

        self.assertFalse(
            get_stale_pending_submissions(
                self.challenge, now=self.now
            ).exists()
        )


class IsMoveToOnDemandTest(SimpleTestCase):
    def test_only_a_new_on_demand_job_is_a_move(self):
        self.assertTrue(
            is_move_to_on_demand("submission-1-on-demand", "submission-1")
        )
        self.assertTrue(is_move_to_on_demand("submission-1-on-demand", None))
        # The same Job reported again, as when it starts running.
        self.assertFalse(
            is_move_to_on_demand(
                "submission-1-on-demand", "submission-1-on-demand"
            )
        )
        self.assertFalse(is_move_to_on_demand("submission-1", None))
        self.assertFalse(is_move_to_on_demand("", "submission-1"))

    @staticmethod
    def _submission(status, jobs, static=False, predictions=""):
        submission = mock.MagicMock()
        submission.status = status
        submission.job_name = jobs
        submission.challenge_phase.challenge.is_static_dataset_code_upload = (
            static
        )
        submission.submission_input_file = predictions
        return submission

    def test_moves_only_from_the_spot_job_of_a_pending_submission(self):
        job = "submission-1-on-demand"
        for status in (Submission.QUEUED, Submission.RUNNING):
            self.assertTrue(
                can_move_to_on_demand(
                    self._submission(status, ["submission-1"]), job
                )
            )
        # A host's rerun or an admin cancelled it, or it ended meanwhile.
        for status in (
            Submission.CANCELLED,
            Submission.FAILED,
            Submission.FINISHED,
            Submission.SUBMITTED,
        ):
            self.assertFalse(
                can_move_to_on_demand(
                    self._submission(status, ["submission-1"]), job
                )
            )
        # Its latest Job is no longer the Spot Job the move replaces.
        self.assertFalse(
            can_move_to_on_demand(
                self._submission(Submission.RUNNING, ["submission-2"]), job
            )
        )
        self.assertFalse(
            can_move_to_on_demand(
                self._submission(Submission.RUNNING, []), job
            )
        )

    def test_a_static_run_that_handed_its_predictions_over_stays(self):
        self.assertFalse(
            can_move_to_on_demand(
                self._submission(
                    Submission.RUNNING,
                    ["submission-1"],
                    static=True,
                    predictions="predictions.json",
                ),
                "submission-1-on-demand",
            )
        )


class OnDemandPendingTest(CodeUploadPendingTestCase):
    """Submissions whose current Job the worker moved to a Spot challenge's
    On-Demand fallback nodegroup, which the Lambda scales for them."""

    def test_counts_submissions_whose_latest_job_is_on_demand(self):
        recent = self.ago(minutes=5)
        self.make_submission(
            Submission.QUEUED,
            started_at=recent,
            job_name=["submission-1", "submission-1-on-demand"],
        )
        self.make_submission(
            Submission.RUNNING,
            started_at=recent,
            job_name=["submission-2-on-demand"],
        )
        self.make_submission(
            Submission.RUNNING, started_at=recent, job_name=["submission-3"]
        )
        self.make_submission(Submission.QUEUED, started_at=recent, job_name=[])
        self.make_submission(
            Submission.QUEUED, started_at=recent, job_name=None
        )

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 5)
        self.assertEqual(result["pending_on_demand_submissions"], 2)

    def test_only_the_latest_job_counts(self):
        # Moved to On-Demand once, then resumed onto a new Spot Job.
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(minutes=5),
            job_name=[
                "submission-1",
                "submission-1-on-demand",
                "submission-1",
            ],
        )

        self.assertEqual(self.breakdown()["pending_on_demand_submissions"], 0)

    def test_resumed_submission_waits_for_a_spot_job(self):
        self.make_submission(
            Submission.RESUMING, job_name=["submission-1-on-demand"]
        )

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 1)
        self.assertEqual(result["pending_on_demand_submissions"], 0)

    def test_submissions_that_need_no_node_are_not_counted(self):
        self.make_submission(
            Submission.RUNNING,
            started_at=self.now - self.running_limit() - timedelta(minutes=1),
            job_name=["submission-1-on-demand"],
        )
        self.make_submission(
            Submission.RUNNING,
            started_at=self.ago(minutes=5),
            submission_input_file="submission_files/predictions.pkl",
            job_name=["submission-2-on-demand"],
        )

        result = self.breakdown()

        self.assertEqual(result["pending_submissions"], 0)
        self.assertEqual(result["pending_on_demand_submissions"], 0)


@mock.patch("jobs.tasks.send_slack_notification")
@mock.patch("jobs.tasks.trigger_eks_node_autoscale")
class FailStaleCodeUploadSubmissionsTest(CodeUploadPendingTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_fails_stuck_submissions_and_releases_their_nodes(
        self, mock_autoscale, mock_slack
    ):
        stuck = self.make_submission(
            Submission.RUNNING, started_at=self.ago(days=3)
        )
        fresh = self.make_submission(
            Submission.RUNNING, started_at=self.ago(minutes=5)
        )

        failed = fail_stale_code_upload_submissions()

        self.assertEqual(failed, 1)
        stuck.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stuck.status, Submission.FAILED)
        self.assertIsNotNone(stuck.completed_at)
        with stuck.stderr_file.open("rb") as stderr:
            self.assertEqual(
                stderr.read().decode(),
                STALE_SUBMISSION_STDERR.format(status="running"),
            )
        self.assertEqual(fresh.status, Submission.RUNNING)
        mock_autoscale.assert_called_once_with(
            self.challenge.pk, trigger_source="stale_submissions_failed"
        )
        mock_slack.assert_called_once()
        self.assertIn(
            "{} (was running)".format(stuck.pk),
            mock_slack.call_args.kwargs["message"]["fields"][0]["value"],
        )

    def test_leaves_a_submission_whose_status_changed_meanwhile(
        self, mock_autoscale, mock_slack
    ):
        stuck = self.make_submission(
            Submission.RUNNING, started_at=self.ago(days=3)
        )
        found_stuck = list(
            get_stale_pending_submissions(self.challenge, now=self.now)
        )
        # The sidecar reports a result between the query and the update.
        Submission.objects.filter(pk=stuck.pk).update(
            status=Submission.FINISHED
        )

        with mock.patch(
            "jobs.tasks.get_stale_pending_submissions",
            return_value=found_stuck,
        ):
            failed = fail_stale_code_upload_submissions()

        self.assertEqual(failed, 0)
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Submission.FINISHED)
        mock_autoscale.assert_not_called()
        mock_slack.assert_not_called()

    def test_leaves_a_submission_that_uploaded_its_predictions_meanwhile(
        self, mock_autoscale, mock_slack
    ):
        """The status stays "running" after an upload, so it alone cannot
        show that the submission changed."""
        for saved in (True, False):
            with self.subTest(saved=saved):
                stuck = self.make_submission(
                    Submission.RUNNING, started_at=self.ago(days=3)
                )
                found_stuck = list(
                    get_stale_pending_submissions(self.challenge, now=self.now)
                )
                if saved:
                    # The upload endpoint saves the submission, which
                    # updates modified_at.
                    stuck.submission_input_file = "submission_files/p.json"
                    stuck.save()
                else:
                    Submission.objects.filter(pk=stuck.pk).update(
                        submission_input_file="submission_files/p.json"
                    )

                with mock.patch(
                    "jobs.tasks.get_stale_pending_submissions",
                    return_value=found_stuck,
                ), mock.patch(
                    "jobs.tasks._discard_staged_stderr"
                ) as mock_discard:
                    failed = fail_stale_code_upload_submissions()

                self.assertEqual(failed, 0)
                stuck.refresh_from_db()
                self.assertEqual(stuck.status, Submission.RUNNING)
                self.assertFalse(stuck.stderr_file)
                mock_discard.assert_called_once()
                mock_autoscale.assert_not_called()

    def test_a_stderr_write_failure_still_fails_and_releases_the_node(
        self, mock_autoscale, mock_slack
    ):
        stuck = self.make_submission(
            Submission.RUNNING, started_at=self.ago(days=3)
        )

        with mock.patch(
            "django.db.models.fields.files.FieldFile.save",
            side_effect=OSError("storage unavailable"),
        ):
            failed = fail_stale_code_upload_submissions()

        self.assertEqual(failed, 1)
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Submission.FAILED)
        self.assertFalse(stuck.stderr_file)
        mock_autoscale.assert_called_once_with(
            self.challenge.pk, trigger_source="stale_submissions_failed"
        )
        mock_slack.assert_called_once()

    def test_skips_remote_and_non_docker_challenges(
        self, mock_autoscale, mock_slack
    ):
        stuck = self.make_submission(
            Submission.RUNNING, started_at=self.ago(days=3)
        )
        for changes in (
            {"remote_evaluation": True},
            {"is_docker_based": False},
        ):
            with self.subTest(**changes):
                Challenge.objects.filter(pk=self.challenge.pk).update(
                    **{
                        "is_docker_based": True,
                        "remote_evaluation": False,
                        **changes,
                    }
                )

                self.assertEqual(fail_stale_code_upload_submissions(), 0)
                stuck.refresh_from_db()
                self.assertEqual(stuck.status, Submission.RUNNING)

    def test_alerts_when_submissions_wait_without_a_worker(
        self, mock_autoscale, mock_slack
    ):
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=None)
        self.make_submission(Submission.SUBMITTED)

        fail_stale_code_upload_submissions()

        mock_slack.assert_called_once()
        message = mock_slack.call_args.kwargs["message"]
        self.assertEqual(
            message["text"],
            "Submissions are waiting, but the challenge has no worker",
        )
        self.assertIn(
            "deleted or never started", message["fields"][0]["value"]
        )

    def test_no_worker_alert_repeats_only_after_the_interval(
        self, mock_autoscale, mock_slack
    ):
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=0)
        self.make_submission(Submission.SUBMITTED)

        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
                }
            }
        ):
            cache.clear()
            fail_stale_code_upload_submissions()
            fail_stale_code_upload_submissions()

        mock_slack.assert_called_once()
        self.assertIn(
            "stopped",
            mock_slack.call_args.kwargs["message"]["fields"][0]["value"],
        )

    def test_no_worker_alert_is_retried_until_slack_takes_it(
        self, mock_autoscale, mock_slack
    ):
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=0)
        self.make_submission(Submission.SUBMITTED)
        # The post fails outright (send_slack_notification returns None),
        # then Slack answers with an error, then it accepts the alert.
        mock_slack.side_effect = [
            None,
            mock.Mock(ok=False),
            mock.Mock(ok=True),
        ]

        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
                }
            }
        ):
            cache.clear()
            for _ in range(4):
                fail_stale_code_upload_submissions()

        # Tried again after each failure; quiet once it was delivered.
        self.assertEqual(mock_slack.call_count, 3)

    def test_no_worker_alert_skips_ended_and_disabled_challenges(
        self, mock_autoscale, mock_slack
    ):
        self.make_submission(Submission.SUBMITTED)
        for changes in (
            {"end_date": self.ago(days=1)},
            {"is_disabled": True},
        ):
            with self.subTest(**changes):
                Challenge.objects.filter(pk=self.challenge.pk).update(
                    workers=None,
                    end_date=self.now + timedelta(days=10),
                    is_disabled=False,
                )
                Challenge.objects.filter(pk=self.challenge.pk).update(
                    **changes
                )

                fail_stale_code_upload_submissions()

                mock_slack.assert_not_called()

    def test_an_error_on_one_challenge_is_logged_not_raised(
        self, mock_autoscale, mock_slack
    ):
        self.make_submission(Submission.RUNNING, started_at=self.ago(days=3))

        with mock.patch(
            "jobs.tasks._fail_stale_submissions",
            side_effect=RuntimeError("boom"),
        ):
            self.assertEqual(fail_stale_code_upload_submissions(), 0)


LOCMEM_CACHE = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
}
QUOTA_FAILURE = {
    "count": 3,
    "first_failed_at": timezone.now().replace(hour=15, minute=4),
    "reason": "Could not launch Spot Instances. MaxSpotInstanceCountExceeded "
    "- Max spot instance count exceeded.",
    "error_codes": ["MaxSpotInstanceCountExceeded"],
    "quota_refused": True,
}
QUOTA_FAILURE["quota_reason"] = QUOTA_FAILURE["reason"]


@override_settings(CACHES=LOCMEM_CACHE)
@mock.patch("jobs.tasks.read_spot_launch_failures")
@mock.patch("jobs.tasks.send_slack_notification")
class AlertOnFailedSpotLaunchesTest(CodeUploadPendingTestCase):
    """A Spot challenge whose Spot nodes fail to start is reported once."""

    def setUp(self):
        super().setUp()
        cache.clear()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            worker_capacity_type="SPOT"
        )
        # Most tests run the task several times in a row; the lock, which
        # holds off a second run for minutes, is tested on its own.
        patcher = mock.patch("jobs.tasks.SPOT_LAUNCH_CHECK_LOCK_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def with_ready_fallback(self):
        """Give the challenge the ready fallback the worker can move to."""
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge,
            name="cluster",
            nodegroup_name="nodegroup",
            fallback_nodegroup_name="nodegroup-on-demand",
            fallback_nodegroup_ready=True,
        )
        patcher = mock.patch(
            "challenges.aws_utils."
            "_resolve_eks_node_autoscale_lambda_function_name",
            return_value="autoscale-lambda",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_launches_are_alerted_with_the_quota_advice(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        self.assertEqual(alert_on_failed_spot_launches(), 1)

        checked, since = mock_failures.call_args[0]
        self.assertEqual(checked.pk, self.challenge.pk)
        self.assertAlmostEqual(
            since,
            timezone.now() - SPOT_LAUNCH_LOOKBACK,
            delta=timedelta(minutes=1),
        )
        message = mock_slack.call_args.kwargs["message"]
        self.assertEqual(message["text"], "Spot nodes cannot start")
        value = message["fields"][0]["value"]
        self.assertIn("3 Spot node launch(es) failed since 15:04 UTC", value)
        self.assertIn("MaxSpotInstanceCountExceeded - Max spot", value)
        self.assertIn("Spot vCPU quota", value)

    def test_the_alert_says_submissions_move_only_with_a_ready_fallback(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)
        cluster = ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge,
            name="cluster",
            nodegroup_name="nodegroup",
            fallback_nodegroup_name="nodegroup-on-demand",
            fallback_nodegroup_ready=True,
        )

        with mock.patch(
            "challenges.aws_utils."
            "_resolve_eks_node_autoscale_lambda_function_name",
            return_value="autoscale-lambda",
        ):
            alert_on_failed_spot_launches()
            cache.clear()
            ChallengeEvaluationCluster.objects.filter(pk=cluster.pk).update(
                fallback_nodegroup_ready=False
            )
            alert_on_failed_spot_launches()

        with_fallback, without_fallback = (
            call.kwargs["message"]["fields"][0]["value"]
            for call in mock_slack.call_args_list
        )
        self.assertIn("moves each submission to On-Demand", with_fallback)
        self.assertNotIn("moves each submission", without_fallback)
        self.assertIn(
            "no ready On-Demand fallback nodegroup", without_fallback
        )

    def test_a_resent_alert_states_the_fallback_as_it_is_now(
        self, mock_slack, mock_failures
    ):
        # Refused while the fallback was not ready; resent once it is, after
        # its failures aged out.
        self.make_submission(Submission.SUBMITTED)
        cluster = ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge,
            name="cluster",
            nodegroup_name="nodegroup",
            fallback_nodegroup_name="nodegroup-on-demand",
            fallback_nodegroup_ready=False,
        )
        mock_failures.side_effect = [(True, QUOTA_FAILURE), (True, None)]
        mock_slack.side_effect = [None, mock.Mock(ok=True)]

        with mock.patch(
            "challenges.aws_utils."
            "_resolve_eks_node_autoscale_lambda_function_name",
            return_value="autoscale-lambda",
        ):
            alert_on_failed_spot_launches()
            ChallengeEvaluationCluster.objects.filter(pk=cluster.pk).update(
                fallback_nodegroup_ready=True
            )
            alert_on_failed_spot_launches()

        refused, resent = (
            call.kwargs["message"]["fields"][0]["value"]
            for call in mock_slack.call_args_list
        )
        self.assertIn("no ready On-Demand fallback nodegroup", refused)
        # The launch that followed cleared the refusal: the worker waits.
        self.assertIn("moves to On-Demand after", resent)
        self.assertIn("3 Spot node launch(es) failed since 15:04 UTC", resent)

    def test_an_alert_that_fails_to_be_written_is_tried_again(
        self, mock_slack, mock_failures
    ):
        # The second run no longer sees the failure: it is kept for it.
        mock_failures.side_effect = [(True, QUOTA_FAILURE), (False, None)]
        self.make_submission(Submission.SUBMITTED)

        with mock.patch(
            "jobs.tasks._has_on_demand_fallback",
            side_effect=[DatabaseError("connection lost"), False],
        ), mock.patch("jobs.tasks.logger") as mock_logger:
            alert_on_failed_spot_launches()
            alert_on_failed_spot_launches()

        mock_logger.exception.assert_called_once()
        mock_slack.assert_called_once()
        value = mock_slack.call_args.kwargs["message"]["fields"][0]["value"]
        self.assertIn("3 Spot node launch(es) failed since 15:04 UTC", value)

    def test_capacity_failures_are_alerted_without_the_quota_advice(
        self, mock_slack, mock_failures
    ):
        self.with_ready_fallback()
        mock_failures.return_value = (
            True,
            dict(
                QUOTA_FAILURE,
                error_codes=["InsufficientInstanceCapacity"],
                quota_refused=False,
            ),
        )
        self.make_submission(Submission.QUEUED)

        alert_on_failed_spot_launches()

        value = mock_slack.call_args.kwargs["message"]["fields"][0]["value"]
        self.assertNotIn("Spot vCPU quota", value)
        self.assertIn("SPOT_CAPACITY_WAIT_SECONDS", value)

    def test_a_quota_refusal_is_kept_for_the_worker(
        self, mock_slack, mock_failures
    ):
        self.with_ready_fallback()
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()

        self.assertEqual(
            get_spot_quota_exceeded(self.challenge.pk),
            QUOTA_FAILURE["reason"],
        )
        value = mock_slack.call_args.kwargs["message"]["fields"][0]["value"]
        self.assertIn("moves each submission to On-Demand as soon as", value)

        # Recorded on every run, not only when the alert is sent.
        mock_failures.return_value = (True, None)
        alert_on_failed_spot_launches()

        self.assertIsNone(get_spot_quota_exceeded(self.challenge.pk))

    def test_launches_that_cannot_be_read_keep_the_recorded_refusal(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)
        alert_on_failed_spot_launches()

        # AWS could not be read this time: nothing says the quota was raised.
        mock_failures.return_value = (False, None)
        alert_on_failed_spot_launches()

        self.assertEqual(
            get_spot_quota_exceeded(self.challenge.pk),
            QUOTA_FAILURE["reason"],
        )

    def test_ambiguous_failures_keep_the_move_the_worker_makes(
        self, mock_slack, mock_failures
    ):
        # A refusal recorded earlier stands, so the worker still moves at
        # once, and the alert must say so.
        self.with_ready_fallback()
        record_spot_launch_failures(
            self.challenge.pk,
            QUOTA_FAILURE,
            timezone.now() - timedelta(minutes=1),
        )
        mock_failures.return_value = (
            True,
            dict(
                QUOTA_FAILURE,
                error_codes=["UnfulfillableCapacity"],
                quota_refused=None,
                quota_reason="",
            ),
        )
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()

        self.assertEqual(
            get_spot_quota_exceeded(self.challenge.pk),
            QUOTA_FAILURE["reason"],
        )
        value = mock_slack.call_args.kwargs["message"]["fields"][0]["value"]
        self.assertIn("moves each submission to On-Demand as soon as", value)

    def test_quota_advice_without_a_move_when_capacity_failed_last(
        self, mock_slack, mock_failures
    ):
        self.with_ready_fallback()
        # A quota refusal earlier, then a capacity shortage: the quota may
        # have been raised since, so submissions keep the usual wait.
        mock_failures.return_value = (
            True,
            dict(
                QUOTA_FAILURE,
                error_codes=[
                    "InsufficientInstanceCapacity",
                    "MaxSpotInstanceCountExceeded",
                ],
                quota_refused=False,
            ),
        )
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()

        self.assertIsNone(get_spot_quota_exceeded(self.challenge.pk))
        value = mock_slack.call_args.kwargs["message"]["fields"][0]["value"]
        self.assertIn("Spot vCPU quota", value)
        self.assertIn("SPOT_CAPACITY_WAIT_SECONDS", value)

    def test_the_alert_repeats_only_after_the_interval(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()
        alert_on_failed_spot_launches()

        mock_slack.assert_called_once()

    def test_the_alert_is_retried_until_slack_takes_it(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)
        mock_slack.side_effect = [None, mock.Mock(ok=True)]

        for _ in range(3):
            alert_on_failed_spot_launches()

        self.assertEqual(mock_slack.call_count, 2)

    def test_the_alert_does_not_depend_on_recording_the_quota(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        with mock.patch(
            "jobs.tasks.record_spot_launch_failures",
            side_effect=ValueError("unpickling failed"),
        ), mock.patch("jobs.tasks.logger") as mock_logger:
            self.assertEqual(alert_on_failed_spot_launches(), 1)

        mock_slack.assert_called_once()
        mock_logger.exception.assert_called_once()

    def test_the_lookback_is_counted_from_each_check(
        self, mock_slack, mock_failures
    ):
        # Not from the start of the run, which may have spent minutes on
        # other challenges first: a refusal would then count for longer.
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()

        _, since = mock_failures.call_args[0]
        recorded = cache.get(
            "spot-quota-exceeded-{}".format(self.challenge.pk)
        )
        self.assertEqual(since, recorded["observed_at"] - SPOT_LAUNCH_LOOKBACK)

    def test_a_failed_resend_does_not_extend_how_long_the_alert_is_kept(
        self, mock_slack, mock_failures
    ):
        # An alert Slack refuses for the whole interval is dropped then, not
        # sent hours late.
        self.make_submission(Submission.SUBMITTED)
        mock_failures.side_effect = [
            (True, QUOTA_FAILURE),
            (False, None),
            (False, None),
        ]
        mock_slack.return_value = None
        key = "spot-launch-failure-alert-undelivered-{}".format(
            self.challenge.pk
        )

        with mock.patch("jobs.tasks.cache", wraps=cache) as spy:
            alert_on_failed_spot_launches()
            kept = [c for c in spy.set.call_args_list if c.args[0] == key]
            # The resend fails to be written, then Slack refuses it.
            with mock.patch(
                "jobs.tasks._has_on_demand_fallback",
                side_effect=DatabaseError("connection lost"),
            ), mock.patch("jobs.tasks.logger"):
                alert_on_failed_spot_launches()
            alert_on_failed_spot_launches()

        self.assertEqual(len(kept), 1)
        self.assertEqual(
            [c for c in spy.set.call_args_list if c.args[0] == key], kept
        )
        self.assertEqual(cache.get(key), QUOTA_FAILURE)
        self.assertEqual(mock_slack.call_count, 2)

    def test_an_alert_slack_refused_is_sent_after_its_failures_age_out(
        self, mock_slack, mock_failures
    ):
        # Auto Scaling can leave more than the lookback between two failed
        # launches, so the run after a refused post may see no failure.
        self.make_submission(Submission.SUBMITTED)
        # With none in the lookback, the reader settles nothing.
        mock_failures.side_effect = [
            (True, QUOTA_FAILURE),
            (False, None),
            (False, None),
        ]
        mock_slack.side_effect = [None, mock.Mock(ok=True)]

        for _ in range(3):
            alert_on_failed_spot_launches()

        self.assertEqual(mock_slack.call_count, 2)
        first, second = (
            call.kwargs["message"] for call in mock_slack.call_args_list
        )
        self.assertEqual(first, second)
        self.assertIn(
            "MaxSpotInstanceCountExceeded", second["fields"][0]["value"]
        )

    def test_working_spot_launches_are_not_alerted(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, None)
        self.make_submission(Submission.SUBMITTED)

        self.assertEqual(alert_on_failed_spot_launches(), 0)
        mock_slack.assert_not_called()

    def test_only_spot_challenges_with_pending_submissions_are_read(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.FINISHED)

        alert_on_failed_spot_launches()

        Challenge.objects.filter(pk=self.challenge.pk).update(
            worker_capacity_type="ON_DEMAND"
        )
        self.make_submission(Submission.SUBMITTED)

        alert_on_failed_spot_launches()

        mock_failures.assert_not_called()
        mock_slack.assert_not_called()

    def test_a_challenge_another_run_is_checking_is_skipped(
        self, mock_slack, mock_failures
    ):
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)
        lock_key = "spot-launch-check-{}".format(self.challenge.pk)
        cache.add(lock_key, True, 60)

        with mock.patch("jobs.tasks.SPOT_LAUNCH_CHECK_LOCK_SECONDS", 4 * 60):
            self.assertEqual(alert_on_failed_spot_launches(), 0)
            mock_failures.assert_not_called()

            cache.delete(lock_key)
            self.assertEqual(alert_on_failed_spot_launches(), 1)

    def test_a_check_leaves_its_lock_to_expire(
        self, mock_slack, mock_failures
    ):
        # Never released, so a check cannot release a lock another run took
        # after its own expired. It lasts less than the task's interval.
        mock_failures.return_value = (True, QUOTA_FAILURE)
        self.make_submission(Submission.SUBMITTED)

        with mock.patch("jobs.tasks.SPOT_LAUNCH_CHECK_LOCK_SECONDS", 4 * 60):
            alert_on_failed_spot_launches()
            alert_on_failed_spot_launches()

            self.assertEqual(mock_failures.call_count, 1)
            cache.delete("spot-launch-check-{}".format(self.challenge.pk))
            alert_on_failed_spot_launches()

        self.assertEqual(mock_failures.call_count, 2)

    def test_an_error_on_one_challenge_is_logged_not_raised(
        self, mock_slack, mock_failures
    ):
        mock_failures.side_effect = RuntimeError("AWS is down")
        self.make_submission(Submission.SUBMITTED)

        with mock.patch("jobs.tasks.logger") as mock_logger:
            self.assertEqual(alert_on_failed_spot_launches(), 0)

        mock_logger.exception.assert_called_once()


class ResolveNodegroupNameTest(CodeUploadPendingTestCase):
    """The Spot check, like a recreate, may record the main nodegroup."""

    def test_a_name_recorded_while_one_is_resolved_is_kept(self):
        # The Spot check resolves an unrecorded main nodegroup from AWS, as
        # provisioning or a recreate records a newer one.
        cluster = ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="cluster", nodegroup_name=None
        )
        client = mock.Mock()

        def list_nodegroups(clusterName):
            ChallengeEvaluationCluster.objects.filter(pk=cluster.pk).update(
                nodegroup_name="new-nodegroup"
            )
            return {"nodegroups": ["old-nodegroup"]}

        client.list_nodegroups.side_effect = list_nodegroups

        _resolve_nodegroup_name(client, self.challenge.pk, cluster)

        cluster.refresh_from_db()
        self.assertEqual(cluster.nodegroup_name, "new-nodegroup")

        # With nothing recorded meanwhile, the resolved name is recorded.
        ChallengeEvaluationCluster.objects.filter(pk=cluster.pk).update(
            nodegroup_name=None
        )
        cluster.refresh_from_db()
        client.list_nodegroups.side_effect = None
        client.list_nodegroups.return_value = {"nodegroups": ["old-nodegroup"]}

        _resolve_nodegroup_name(client, self.challenge.pk, cluster)

        cluster.refresh_from_db()
        self.assertEqual(cluster.nodegroup_name, "old-nodegroup")
