import json
from unittest import TestCase
from unittest.mock import Mock, patch

from challenges.worker_rollout import ManagedWorkers, RolloutError


class ManagedWorkersTest(TestCase):
    revision = "b" * 40
    digest = "sha256:" + "1" * 64

    def setUp(self):
        self.ecs = Mock()
        self.ecr = Mock()
        self.manager = ManagedWorkers(
            self.revision, ecs=self.ecs, ecr=self.ecr
        )
        self.service = {
            "status": "ACTIVE",
            "taskDefinition": "current",
            "desiredCount": 1,
            "runningCount": 1,
            "pendingCount": 0,
            "deployments": [
                {
                    "status": "PRIMARY",
                    "rolloutState": "COMPLETED",
                    "taskDefinition": "current",
                }
            ],
        }
        self.ecs.describe_services.return_value = {"services": [self.service]}
        self.ecs.get_paginator.return_value.paginate.return_value = [
            {"taskArns": ["only"]}
        ]
        self.container = {
            "name": "worker_test",
            "lastStatus": "RUNNING",
            "image": "registry.invalid/worker@" + self.digest,
            "imageDigest": self.digest,
        }
        self.task = {
            "taskArn": "only",
            "taskDefinitionArn": "current",
            "lastStatus": "RUNNING",
            "containers": [self.container],
        }
        self.ecs.describe_tasks.return_value = {"tasks": [self.task]}
        self.ecs.register_task_definition.return_value = {
            "taskDefinition": {"taskDefinitionArn": "current"}
        }
        self.ecr.batch_get_image.return_value = {
            "images": [
                {
                    "imageId": {"imageDigest": self.digest},
                    "imageManifest": "{}",
                }
            ]
        }
        self.challenge = Mock(
            pk=1,
            queue="test.fifo",
            workers=1,
            task_def_arn="prior",
            worker_image_url="",
            is_docker_based=False,
            is_static_dataset_code_upload=False,
            worker_python_version="3.9",
            uses_ec2_worker=False,
            remote_evaluation=False,
        )
        build = patch(
            "challenges.worker_rollout.build_task_definition_dict",
            side_effect=self.definition,
        )
        build.start()
        self.addCleanup(build.stop)

    def definition(self, challenge, queue, image_settings):
        return {
            "containerDefinitions": [
                {
                    "name": "worker_test",
                    "image": "registry.invalid/worker:" + self.revision,
                }
            ]
        }, None

    def test_the_full_registered_input_must_still_match(self):
        target = self.manager.deploy(self.challenge)
        self.assertTrue(self.manager.matches(self.challenge, target))
        changed, _ = self.definition(self.challenge, self.challenge.queue, {})
        changed["ephemeralStorage"] = {"sizeInGiB": 30}
        with patch(
            "challenges.worker_rollout.build_task_definition_dict",
            return_value=(changed, None),
        ):
            self.assertFalse(self.manager.matches(self.challenge, target))

    def test_refresh_requires_observed_worker_and_preserves_autoscaling(self):
        target = self.manager.deploy(self.challenge)
        self.assertTrue(self.manager.ready(target))
        self.assertEqual(
            self.ecr.batch_get_image.call_args.kwargs["imageIds"],
            [{"imageTag": self.revision}],
        )
        registered = self.ecs.register_task_definition.call_args.kwargs
        self.assertEqual(
            registered["containerDefinitions"][0]["image"],
            self.container["image"],
        )
        update = self.ecs.update_service.call_args.kwargs
        self.assertEqual(update["taskDefinition"], "current")
        self.assertEqual(update["service"], "test_service")
        self.assertNotIn("desiredCount", update)

    def test_mixed_service_and_failed_deployment_remain_closed(self):
        target = self.manager.deploy(self.challenge)
        self.service["deployments"].append({"status": "ACTIVE"})
        self.assertFalse(self.manager.ready(target))
        self.service["deployments"].pop()
        self.service["deployments"][0]["rolloutState"] = "FAILED"
        with self.assertRaises(RolloutError):
            self.manager.ready(target)

    def test_container_must_run_the_expected_image_and_digest(self):
        target = self.manager.deploy(self.challenge)
        for key, value in (
            ("imageDigest", "old"),
            ("image", "other"),
            ("lastStatus", "STOPPED"),
            ("name", "other"),
        ):
            with self.subTest(key=key), patch.dict(
                self.container, {key: value}
            ):
                self.assertFalse(self.manager.ready(target))
        self.task["taskDefinitionArn"] = "prior"
        self.assertFalse(self.manager.ready(target))

    def test_zero_desired_tasks_still_updates_service_and_waits_for_drain(
        self,
    ):
        self.service.update(desiredCount=0, runningCount=0)
        target = self.manager.deploy(self.challenge)
        self.assertFalse(self.manager.ready(target))
        self.ecs.get_paginator.return_value.paginate.return_value = [
            {"taskArns": []}
        ]
        self.assertTrue(self.manager.ready(target))
        self.assertNotIn(
            "desiredCount", self.ecs.update_service.call_args.kwargs
        )

    def test_missing_live_service_is_not_treated_as_dormant(self):
        self.ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        with self.assertRaises(RolloutError):
            self.manager.deploy(self.challenge)
        self.ecs.update_service.assert_not_called()

    def test_index_uses_the_linux_amd64_manifest_for_fargate(self):
        image = self.ecr.batch_get_image.return_value["images"][0]
        image["imageId"]["imageDigest"] = "sha256:" + "2" * 64
        image["imageManifest"] = json.dumps(
            {
                "manifests": [
                    {
                        "digest": self.digest,
                        "platform": {"os": "linux", "architecture": "amd64"},
                    },
                    {
                        "digest": "other",
                        "platform": {
                            "os": "unknown",
                            "architecture": "unknown",
                        },
                    },
                ]
            }
        )
        self.assertTrue(
            self.manager.ready(self.manager.deploy(self.challenge))
        )

    def test_dormant_service_requires_empty_family_and_pinned_definition(self):
        self.challenge.workers = None
        self.challenge.task_def_arn = ""
        self.ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        target = self.manager.deploy(self.challenge)
        self.assertFalse(self.manager.ready(target))
        pages = self.ecs.get_paginator.return_value.paginate
        pages.return_value = [{"taskArns": []}]
        self.assertTrue(self.manager.ready(target))
        self.assertEqual(pages.call_args.kwargs["family"], "test")
        self.assertEqual(target.definition, "current")
        self.ecs.update_service.assert_not_called()

    def test_dormant_registration_attempts_retention_without_blocking_start(
        self,
    ):
        self.challenge.workers = None
        self.challenge.task_def_arn = ""
        self.ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        definition, _ = self.definition(
            self.challenge, self.challenge.queue, {}
        )
        definition["containerDefinitions"][0]["logConfiguration"] = {
            "logDriver": "awslogs",
            "options": {
                "awslogs-group": "test-group",
                "awslogs-region": "test-region",
            },
        }
        with patch(
            "challenges.worker_rollout.build_task_definition_dict",
            return_value=(definition, None),
        ), patch(
            "challenges.aws_utils.set_log_group_retention",
            side_effect=RuntimeError("unavailable"),
        ) as retention:
            target = self.manager.deploy(self.challenge)
        retention.assert_called_once_with("test-group", "test-region")
        self.assertEqual(target.definition, "current")

    def test_service_disappearing_after_update_fails_closed(self):
        target = self.manager.deploy(self.challenge)
        self.ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        with self.assertRaises(RolloutError):
            self.manager.ready(target)

    def test_every_paged_task_must_be_observed(self):
        target = self.manager.deploy(self.challenge)
        self.service.update(desiredCount=2, runningCount=2)
        self.ecs.get_paginator.return_value.paginate.return_value = [
            {"taskArns": ["only"]},
            {"taskArns": ["other"]},
        ]
        self.assertFalse(self.manager.ready(target))
        self.ecs.describe_tasks.return_value["tasks"].append(
            {**self.task, "taskArn": "other"}
        )
        self.assertTrue(self.manager.ready(target))
        self.ecs.describe_tasks.return_value["failures"] = [
            {"reason": "MISSING"}
        ]
        self.assertFalse(self.manager.ready(target))

    def test_static_challenge_requires_both_worker_containers(self):
        self.challenge.is_docker_based = True
        self.challenge.is_static_dataset_code_upload = True
        with self.assertRaises(RolloutError):
            self.manager.deploy(self.challenge)
        definition, _ = self.definition(None, None, None)
        definition["containerDefinitions"].append(
            {
                "name": "code_upload_worker_test",
                "image": "registry.invalid/upload:" + self.revision,
            }
        )
        with patch(
            "challenges.worker_rollout.build_task_definition_dict",
            return_value=(definition, None),
        ):
            target = self.manager.deploy(self.challenge)
        self.assertFalse(self.manager.ready(target))
        self.task["containers"].append(
            {
                **self.container,
                "name": "code_upload_worker_test",
                "image": "registry.invalid/upload@" + self.digest,
            }
        )
        self.assertTrue(self.manager.ready(target))

    def test_invalid_manifest_or_unresolved_tag_never_changes_service(self):
        for response in (
            {"failures": [{"failureCode": "ImageNotFound"}]},
            {
                "images": [
                    {"imageId": {"imageDigest": "bad"}, "imageManifest": "{}"}
                ]
            },
            {"images": [{"imageManifest": '{"manifests": []}'}]},
        ):
            with self.subTest(response=response):
                self.ecr.batch_get_image.return_value = response
                with self.assertRaises(RolloutError):
                    self.manager.deploy(self.challenge)
        self.ecs.register_task_definition.assert_not_called()
        self.ecs.update_service.assert_not_called()
