import time
from unittest import mock

from allauth.account.models import EmailAddress
from base.throttles import WorkerRateThrottle
from challenges import views as challenge_views
from django.contrib.auth.models import User
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase
from django.urls import reverse_lazy
from jobs import views as job_views
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle

# The endpoints that evaluation workers (scripts/workers) and the worker
# autoscaling Lambdas (scripts/lambda) call.
WORKER_VIEWS = [
    job_views.get_submission_message_from_queue,
    job_views.delete_submission_message_from_queue,
    job_views.update_submission,
    job_views.update_partially_evaluated_submission,
    job_views.get_bearer_token,
    job_views.update_submission_started_at,
    job_views.get_submission_by_pk,
    challenge_views.get_challenge_autoscale_meta,
    challenge_views.get_challenge_pending_submission_count,
    challenge_views.get_autoscale_eligible_challenges,
]


class TestWorkerEndpointsUseTheWorkerLimit(SimpleTestCase):
    def test_every_worker_endpoint_uses_the_worker_limit(self):
        for view in WORKER_VIEWS:
            with self.subTest(view=view.__name__):
                self.assertEqual(
                    list(view.cls.throttle_classes), [WorkerRateThrottle]
                )


class TestWorkerRateThrottle(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="worker-host",
            email="worker-host@example.com",
            password="password",
        )
        EmailAddress.objects.create(
            user=self.user,
            email=self.user.email,
            primary=True,
            verified=True,
        )
        self.client.force_authenticate(user=self.user)
        # The test settings give these throttles a cache that stores nothing,
        # so they never limit anything; give them one that works.
        self.cache = LocMemCache("worker-throttle-test", {})
        patcher = mock.patch.object(SimpleRateThrottle, "cache", self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Neither request below finds its object. The limit is checked
        # before the view runs, so 404 means "let through" and 429 means
        # "limited".
        self.general_endpoint = reverse_lazy(
            "jobs:get_remaining_submissions", kwargs={"challenge_pk": 999999}
        )
        self.worker_endpoint = reverse_lazy(
            "jobs:get_submission_by_pk", kwargs={"submission_id": 999999}
        )

    def _use_up(self, throttle_class):
        throttle = throttle_class()
        self.cache.set(
            throttle.cache_format
            % {"scope": throttle.scope, "ident": self.user.pk},
            [time.time()] * throttle.num_requests,
            throttle.duration,
        )

    def test_workers_are_not_cut_off_by_the_general_per_user_limit(self):
        self._use_up(UserRateThrottle)

        self.assertEqual(
            self.client.get(self.general_endpoint).status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
        self.assertEqual(
            self.client.get(self.worker_endpoint).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_worker_calls_do_not_use_up_the_general_per_user_limit(self):
        self._use_up(WorkerRateThrottle)

        self.assertEqual(
            self.client.get(self.worker_endpoint).status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
        self.assertNotEqual(
            self.client.get(self.general_endpoint).status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
