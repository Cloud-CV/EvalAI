import json
import os
import shlex
import signal
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from unittest.mock import MagicMock, mock_open, patch

import pytest
import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException
from requests import Response
from requests.exceptions import HTTPError

from scripts.workers.code_upload_submission_worker import (
    CAPACITY_TYPE_LABEL,
    DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS,
    DEFAULT_MAX_QUEUE_WAIT_SECONDS,
    EVALAI_API_SERVER,
    JOB_BETWEEN_PODS_GRACE_SECONDS,
    LEGACY_SIDECAR_POLL_SECONDS,
    MAX_POD_DISRUPTIONS,
    MOVE_GATE,
    MOVE_REQUEST_TIMEOUT,
    NODEGROUP_LABEL,
    ON_DEMAND_JOB_TTL_SECONDS,
    POD_FAILURE_POLICY,
    QUEUE_NAME,
    SIDECAR_FILE_SETTLE_SECONDS,
    SIDECAR_POLL_SECONDS,
    SIDECAR_STARTUP_TIMEOUT_ANNOTATION,
    SIDECAR_STARTUP_TIMEOUT_SECONDS,
    SIDECAR_UPLOAD_GRACE_SECONDS,
    SIDECAR_UPLOAD_MAX_SECONDS,
    SIDECAR_UPLOAD_RETRIES,
    SIDECAR_UPLOAD_RETRY_DELAY_SECONDS,
    SIDECAR_UPLOAD_TIMEOUT_SECONDS,
    SUBMISSION_ORDER_CLIENT_SECONDS,
    SUBMISSION_ORDER_GATE,
    SUBMISSION_ORDER_REQUEST_TIMEOUT,
    SUBMISSION_RELEASED_AT_ANNOTATION,
    SUBMISSIONS_IN_ORDER,
    GracefulKiller,
    RecentNames,
    SpotCapacityWatch,
    SubmissionOrder,
    _get_bool_env,
    cleanup_submission,
    create_config_map_object,
    create_configmap,
    create_job,
    create_job_object,
    create_script_config_map,
    create_static_code_upload_submission_job_object,
    delete_job,
    delete_jobs_left_by_moves,
    get_active_deadline_buffer_seconds,
    get_active_deadline_seconds,
    get_api_client,
    get_api_object,
    get_config_map_volume_object,
    get_core_v1_api_object,
    get_empty_volume_object,
    get_init_container,
    get_job_body,
    get_job_constraints,
    get_job_deadline_seconds,
    get_job_failure_reason,
    get_job_object,
    get_job_status_update,
    get_job_time_limit,
    get_max_queue_wait_seconds,
    get_node_wait_start,
    get_on_demand_move_reason,
    get_pod_time_limit,
    get_pods_from_job,
    get_running_jobs,
    get_sidecar_poll_seconds,
    get_sidecar_startup_timeout,
    get_sidecar_upload_grace_seconds,
    get_submission_meta_update_curl,
    get_submission_pk_of_job,
    get_volume_list,
    get_volume_mount_list,
    get_volume_mount_object,
    has_ended,
    has_started_pod,
    has_used_up_disruptions,
    install_gpu_drivers,
    is_awaiting_scoring,
    is_disrupted_pod,
    is_held_until_moved,
    is_ready_for_jobs,
    is_spot_job,
    is_waiting_for_node,
    jobs_left_by_moves_deleted,
    main,
    may_patch_pods,
    may_release_moved_jobs,
    move_to_on_demand,
    process_next_message,
    process_submission_callback,
    read_job,
    refresh_challenge,
    release_held_pods,
    release_moved_job,
    sidecar_decides_outcome,
    sidecar_has_handed_off,
    submission_order,
    update_failed_jobs_and_send_logs,
)
from scripts.workers.code_upload_submission_worker import (
    find_job as find_job_unpatched,
)


class TestActiveDeadlineConfig(unittest.TestCase):
    ENV_KEY = "ACTIVE_DEADLINE_BUFFER_SECONDS"
    BUFFER_ATTR = (
        "scripts.workers.code_upload_submission_worker."
        "ACTIVE_DEADLINE_BUFFER_SECONDS"
    )

    def test_buffer_defaults_when_unset(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(self.ENV_KEY, None)
            self.assertEqual(
                get_active_deadline_buffer_seconds(),
                DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS,
            )

    def test_buffer_reads_valid_value(self):
        with patch.dict(os.environ, {self.ENV_KEY: "120"}):
            self.assertEqual(get_active_deadline_buffer_seconds(), 120)

    def test_buffer_rejects_negative_value(self):
        with patch.dict(os.environ, {self.ENV_KEY: "-500"}):
            with patch(
                "scripts.workers.code_upload_submission_worker.logger"
            ) as mock_logger:
                self.assertEqual(
                    get_active_deadline_buffer_seconds(),
                    DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS,
                )
                mock_logger.warning.assert_called_once()

    def test_buffer_rejects_malformed_value(self):
        with patch.dict(os.environ, {self.ENV_KEY: "not-an-int"}):
            with patch(
                "scripts.workers.code_upload_submission_worker.logger"
            ) as mock_logger:
                self.assertEqual(
                    get_active_deadline_buffer_seconds(),
                    DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS,
                )
                mock_logger.warning.assert_called_once()

    def test_active_deadline_uses_default_buffer(self):
        with patch(self.BUFFER_ATTR, 300):
            self.assertEqual(get_active_deadline_seconds(3600), 3900)

    def test_active_deadline_uses_custom_buffer(self):
        with patch(self.BUFFER_ATTR, 120):
            self.assertEqual(get_active_deadline_seconds(3600), 3720)

    def test_active_deadline_is_clamped_positive(self):
        # A zero submission limit with a zero buffer must not yield a
        # non-positive activeDeadlineSeconds, which Kubernetes rejects.
        with patch(self.BUFFER_ATTR, 0):
            self.assertEqual(get_active_deadline_seconds(0), 1)

    QUEUE_ENV_KEY = "MAX_QUEUE_WAIT_SECONDS"
    QUEUE_ATTR = (
        "scripts.workers.code_upload_submission_worker.MAX_QUEUE_WAIT_SECONDS"
    )

    def test_queue_wait_defaults_to_48_hours(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(self.QUEUE_ENV_KEY, None)
            self.assertEqual(get_max_queue_wait_seconds(), 48 * 60 * 60)
            self.assertEqual(DEFAULT_MAX_QUEUE_WAIT_SECONDS, 48 * 60 * 60)

    def test_queue_wait_reads_valid_value(self):
        with patch.dict(os.environ, {self.QUEUE_ENV_KEY: "3600"}):
            self.assertEqual(get_max_queue_wait_seconds(), 3600)

    def test_queue_wait_rejects_invalid_values(self):
        for raw in ("-1", "two-days"):
            with patch.dict(os.environ, {self.QUEUE_ENV_KEY: raw}):
                with patch(
                    "scripts.workers.code_upload_submission_worker.logger"
                ) as mock_logger:
                    self.assertEqual(
                        get_max_queue_wait_seconds(),
                        DEFAULT_MAX_QUEUE_WAIT_SECONDS,
                    )
                    mock_logger.warning.assert_called_once()

    def test_job_deadline_is_queue_wait_plus_pod_deadline(self):
        # The Job deadline counts from creation, so it must cover the longest
        # allowed wait plus the full Pod deadline; otherwise a Job that waited
        # would be cut short while its Pod is still within the time limit.
        with patch(self.BUFFER_ATTR, 300), patch(self.QUEUE_ATTR, 7200):
            self.assertEqual(get_active_deadline_seconds(3600), 3900)
            self.assertEqual(get_job_deadline_seconds(3600), 3900 + 7200)


class TestGracefulKiller(unittest.TestCase):
    def test_exit_gracefully(self):
        killer = GracefulKiller()
        killer.exit_gracefully(signal.SIGINT, None)
        self.assertTrue(killer.kill_now)


class TestGetVolumeMountObject(unittest.TestCase):
    def test_get_volume_mount_object(self):
        mount_path = "/mnt/data"
        name = "data-volume"
        read_only = True
        volume_mount = get_volume_mount_object(mount_path, name, read_only)
        self.assertEqual(volume_mount.mount_path, mount_path)
        self.assertEqual(volume_mount.name, name)
        self.assertEqual(volume_mount.read_only, read_only)

    def test_get_volume_mount_list(self):
        mount_path = "/mnt/data"
        read_only = True
        volume_mount_list = get_volume_mount_list(mount_path, read_only)
        self.assertEqual(len(volume_mount_list), 1)
        self.assertEqual(volume_mount_list[0].mount_path, mount_path)
        self.assertEqual(volume_mount_list[0].name, "efs-claim")
        self.assertEqual(volume_mount_list[0].read_only, read_only)

    def test_get_volume_list(self):
        volume_list = get_volume_list()
        self.assertEqual(len(volume_list), 1)
        self.assertEqual(volume_list[0].name, "efs-claim")
        self.assertEqual(
            volume_list[0].persistent_volume_claim.claim_name, "efs-claim"
        )

    def test_get_empty_volume_object(self):
        volume_name = "empty-volume"
        volume = get_empty_volume_object(volume_name)
        self.assertEqual(volume.name, volume_name)
        self.assertIsInstance(volume.empty_dir, client.V1EmptyDirVolumeSource)

    def test_get_config_map_volume_object(self):
        config_map_name = "config-map"
        volume_name = "config-map-volume"
        volume = get_config_map_volume_object(config_map_name, volume_name)
        self.assertEqual(volume.name, volume_name)
        self.assertIsInstance(
            volume.config_map, client.V1ConfigMapVolumeSource
        )
        self.assertEqual(volume.config_map.name, config_map_name)


class TestCreateConfigMapObject(unittest.TestCase):
    @patch(
        "kubernetes.client.V1ObjectMeta"
    )  # Mock the kubernetes client V1ObjectMeta
    @patch(
        "kubernetes.client.V1ConfigMap"
    )  # Mock the kubernetes client V1ConfigMap
    @patch(
        "builtins.open", new_callable=mock_open, read_data="file content"
    )  # Mock open function
    def test_create_config_map_object_success(
        self, mock_open, MockV1ConfigMap, MockV1ObjectMeta
    ):
        # Define mock file paths
        mock_file_paths = ["/path/to/file1.txt", "/path/to/file2.txt"]

        # Call the function
        config_map = create_config_map_object(
            "test-config-map", mock_file_paths
        )

        # Check if V1ObjectMeta was called with the right parameters
        MockV1ObjectMeta.assert_called_once_with(name="test-config-map")

        # Check if V1ConfigMap was called with the right parameters
        MockV1ConfigMap.assert_called_once_with(
            api_version="v1",
            kind="ConfigMap",
            data={"file1.txt": "file content", "file2.txt": "file content"},
            metadata=MockV1ObjectMeta.return_value,
        )

        # Check if the correct ConfigMap object is returned
        self.assertEqual(config_map, MockV1ConfigMap.return_value)

    @patch("kubernetes.client.V1ObjectMeta")
    @patch("kubernetes.client.V1ConfigMap")
    def test_create_config_map_object_empty_file_paths(
        self, MockV1ConfigMap, MockV1ObjectMeta
    ):
        config_map = create_config_map_object("test-config-map", [])

        MockV1ObjectMeta.assert_called_once_with(name="test-config-map")

        MockV1ConfigMap.assert_called_once_with(
            api_version="v1",
            kind="ConfigMap",
            data={},
            metadata=MockV1ObjectMeta.return_value,
        )

        self.assertEqual(config_map, MockV1ConfigMap.return_value)

    @patch("kubernetes.client.V1ObjectMeta")
    @patch("kubernetes.client.V1ConfigMap")
    @patch("builtins.open", side_effect=FileNotFoundError)
    def test_create_config_map_object_file_not_found(
        self, mock_open, MockV1ConfigMap, MockV1ObjectMeta
    ):
        with self.assertRaises(FileNotFoundError):
            create_config_map_object(
                "test-config-map", ["/path/to/nonexistent_file.txt"]
            )

    @patch("kubernetes.client.V1ObjectMeta")
    @patch("kubernetes.client.V1ConfigMap")
    @patch("builtins.open", new_callable=mock_open)
    def test_create_config_map_object_file_read_error(
        self, mock_open, MockV1ConfigMap, MockV1ObjectMeta
    ):
        mock_open.side_effect = IOError("Unable to read file")
        with self.assertRaises(IOError):
            create_config_map_object("test-config-map", ["/path/to/file.txt"])


class TestCreateConfigMap(unittest.TestCase):
    SCRIPTS = {"make_submission.sh": "new", "monitor_submission.sh": "new"}

    def _config_map(self, data):
        return client.V1ConfigMap(
            api_version="v1",
            kind="ConfigMap",
            metadata=client.V1ObjectMeta(name="evalai-scripts-cm"),
            data=data,
        )

    def test_creates_the_configmap_when_it_is_missing(self):
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_config_map.side_effect = (
            ApiException(status=404)
        )
        config_map = self._config_map(self.SCRIPTS)

        create_configmap(core_v1_api_instance, config_map)

        core_v1_api_instance.create_namespaced_config_map.assert_called_once_with(
            namespace="default", body=config_map
        )
        core_v1_api_instance.patch_namespaced_config_map.assert_not_called()

    def test_updates_scripts_that_changed(self):
        """A cluster created before a script change gets the new scripts."""
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_config_map.return_value = (
            self._config_map(
                {"make_submission.sh": "old", "monitor_submission.sh": "old"}
            )
        )

        create_configmap(core_v1_api_instance, self._config_map(self.SCRIPTS))

        core_v1_api_instance.patch_namespaced_config_map.assert_called_once_with(
            name="evalai-scripts-cm",
            namespace="default",
            body={"data": self.SCRIPTS},
        )
        core_v1_api_instance.create_namespaced_config_map.assert_not_called()

    def test_leaves_up_to_date_scripts_alone(self):
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_config_map.return_value = (
            self._config_map(dict(self.SCRIPTS))
        )

        create_configmap(core_v1_api_instance, self._config_map(self.SCRIPTS))

        core_v1_api_instance.patch_namespaced_config_map.assert_not_called()
        core_v1_api_instance.create_namespaced_config_map.assert_not_called()

    def test_logs_an_error_reading_the_configmap(self):
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_config_map.side_effect = (
            ApiException(status=500)
        )

        with patch(
            "scripts.workers.code_upload_submission_worker.logger"
        ) as mock_logger:
            create_configmap(
                core_v1_api_instance, self._config_map(self.SCRIPTS)
            )

        mock_logger.exception.assert_called_once()
        core_v1_api_instance.create_namespaced_config_map.assert_not_called()
        core_v1_api_instance.patch_namespaced_config_map.assert_not_called()


class TestConfigFunctions(unittest.TestCase):
    @patch(
        "scripts.workers.code_upload_submission_worker.create_config_map_object"
    )  # Mock the create_config_map_object function
    def test_create_script_config_map(self, MockCreateConfigMapObject):
        # Mock the return value of create_config_map_object
        mock_config_map = MagicMock()
        MockCreateConfigMapObject.return_value = mock_config_map

        config_map_name = "test-config-map"
        expected_file_paths = [
            "/code/scripts/workers/code_upload_worker_utils/make_submission.sh",
            "/code/scripts/workers/code_upload_worker_utils/monitor_submission.sh",
        ]

        # Call the function
        result = create_script_config_map(config_map_name)

        # Assert create_config_map_object was called with the correct
        # parameters
        MockCreateConfigMapObject.assert_called_once_with(
            config_map_name, expected_file_paths
        )

        # Assert the return value is as expected
        self.assertEqual(result, mock_config_map)

    @patch(
        "scripts.workers.code_upload_submission_worker.EVALAI_API_SERVER",
        "http://example.com",
    )  # Mock the EVALAI_API_SERVER
    @patch(
        "scripts.workers.code_upload_submission_worker.AUTH_TOKEN",
        "test-auth-token",
    )  # Mock the AUTH_TOKEN
    def test_get_submission_meta_update_curl(self):
        """The start report is retried, and an HTTP error that outlasts the
        retries does not fail the Pod (no --fail)."""
        args = shlex.split(get_submission_meta_update_curl(123))

        self.assertEqual(args[0], "curl")
        self.assertEqual(args[args.index("--request") + 1], "PATCH")
        self.assertIn(
            "$EVALAI_API_SERVER/api/jobs/submission/123/update_started_at/",
            args,
        )
        self.assertEqual(
            args[args.index("--header") + 1],
            "Authorization: Bearer $AUTH_TOKEN",
        )
        self.assertNotIn("test-auth-token", " ".join(args))
        self.assertIn("--silent", args)
        self.assertEqual(args[args.index("--output") + 1], "/dev/null")
        self.assertEqual(args[args.index("--retry") + 1], "5")
        self.assertEqual(args[args.index("--retry-delay") + 1], "10")
        self.assertEqual(args[args.index("--max-time") + 1], "30")
        self.assertIn("--retry-connrefused", args)
        self.assertFalse([a for a in args if a.startswith("--fail")])

    # Replace 'scripts.workers.code_upload_submission_worker' with the actual
    # module name
    @patch("scripts.workers.code_upload_submission_worker.client.V1Job")
    # Replace 'scripts.workers.code_upload_submission_worker' with the actual
    # module name
    @patch("scripts.workers.code_upload_submission_worker.client.V1ObjectMeta")
    def test_get_job_object(self, MockV1ObjectMeta, MockV1Job):
        # Arrange
        submission_pk = 123
        spec = (
            MagicMock()
        )  # Create a mock for V1JobSpec or provide a mock spec if you have one
        expected_name = "submission-123"

        # Configure the mocks
        MockV1ObjectMeta.return_value = MagicMock()
        MockV1Job.return_value = MagicMock()

        # Act
        result = get_job_object(submission_pk, spec)

        # Assert
        MockV1ObjectMeta.assert_called_once_with(name=expected_name)
        MockV1Job.assert_called_once_with(
            api_version="batch/v1",
            kind="Job",
            metadata=MockV1ObjectMeta.return_value,
            spec=spec,
        )
        self.assertEqual(result, MockV1Job.return_value)

    # Replace 'scripts.workers.code_upload_submission_worker' with the actual
    # module name
    @patch("scripts.workers.code_upload_submission_worker.client.V1Container")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_submission_meta_update_curl"
    )
    def test_get_init_container(
        self, MockGetSubmissionMetaUpdateCurl, MockV1Container
    ):
        # Arrange
        submission_pk = 123
        curl_request = "curl_command"  # Example curl command
        MockGetSubmissionMetaUpdateCurl.return_value = curl_request

        expected_command = [
            "/bin/bash",
            "-c",
            "apt update && apt install -y curl && curl_command",
        ]

        MockV1Container.return_value = MagicMock()

        # Act
        result = get_init_container(submission_pk)

        # Assert
        MockGetSubmissionMetaUpdateCurl.assert_called_once_with(submission_pk)
        MockV1Container.assert_called_once_with(
            name="init-container",
            image="ubuntu",
            command=expected_command,
            env=mock.ANY,
        )
        self.assertEqual(
            [item.name for item in MockV1Container.call_args[1]["env"]],
            ["AUTH_TOKEN", "EVALAI_API_SERVER"],
        )
        self.assertEqual(result, MockV1Container.return_value)

    @patch(
        "scripts.workers.code_upload_submission_worker.read_job"
    )  # Adjust the path if necessary
    def test_get_pods_from_job(self, MockReadJob):
        # Arrange
        api_instance = MagicMock()
        core_v1_api_instance = MagicMock()
        job_name = "job-123"
        job_def = MagicMock()
        job_def.metadata.labels = {"controller-uid": "uid-123"}

        # Mock methods
        MockReadJob.return_value = job_def
        core_v1_api_instance.list_namespaced_pod.return_value = "pod_list"

        expected_label_selector = "controller-uid=uid-123"

        # Act
        result = get_pods_from_job(
            api_instance, core_v1_api_instance, job_name
        )

        # Assert
        MockReadJob.assert_called_once_with(api_instance, job_name)
        core_v1_api_instance.list_namespaced_pod.assert_called_once_with(
            namespace="default",
            label_selector=expected_label_selector,
            timeout_seconds=10,
        )
        self.assertEqual(result, "pod_list")

    def test_get_job_constraints(self):
        # Arrange
        challenge_gpu = {"cpu_only_jobs": False}
        challenge_cpu = {
            "cpu_only_jobs": True,
            "job_cpu_cores": "4",
            "job_memory": "16Gi",
        }

        # Act
        result_gpu = get_job_constraints(challenge_gpu)
        result_cpu = get_job_constraints(challenge_cpu)

        # Assert
        self.assertEqual(result_gpu, {"nvidia.com/gpu": "1"})
        self.assertEqual(result_cpu, {"cpu": "4", "memory": "16Gi"})

    def test_gpu_job_gets_the_challenge_memory_limit(self):
        # Without a memory limit a GPU submission can exhaust the node's
        # memory and leave the node NotReady; job_memory caps it.
        challenge = {
            "cpu_only_jobs": False,
            "job_cpu_cores": "2000m",
            "job_memory": "8Gi",
        }

        self.assertEqual(
            get_job_constraints(challenge),
            {"nvidia.com/gpu": "1", "memory": "8Gi"},
        )

    def test_gpu_job_without_job_memory_keeps_only_the_gpu_limit(self):
        for job_memory in (None, ""):
            with self.subTest(job_memory=job_memory):
                challenge = {"cpu_only_jobs": False, "job_memory": job_memory}
                self.assertEqual(
                    get_job_constraints(challenge), {"nvidia.com/gpu": "1"}
                )

    @patch("scripts.workers.code_upload_submission_worker.get_job_object")
    @patch("scripts.workers.code_upload_submission_worker.get_volume_list")
    @patch("scripts.workers.code_upload_submission_worker.get_init_container")
    @patch("scripts.workers.code_upload_submission_worker.get_job_constraints")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_volume_mount_list"
    )
    @patch("scripts.workers.code_upload_submission_worker.client.V1JobSpec")
    @patch(
        "scripts.workers.code_upload_submission_worker.client.V1PodTemplateSpec"
    )
    @patch("scripts.workers.code_upload_submission_worker.client.V1PodSpec")
    @patch("scripts.workers.code_upload_submission_worker.client.V1Container")
    @patch("scripts.workers.code_upload_submission_worker.client.V1EnvVar")
    def test_create_job_object(
        self,
        MockV1EnvVar,
        MockV1Container,
        MockV1PodSpec,
        MockV1PodTemplateSpec,
        MockV1JobSpec,
        MockGetVolumeMountList,
        MockGetJobConstraints,
        MockGetInitContainer,
        MockGetVolumeList,
        MockGetJobObject,
    ):
        # Arrange
        message = {
            "submission_pk": 123,
            "submitted_image_uri": "test-image-uri",
            "submission_meta": {"submission_time_limit": 3600},
        }
        environment_image = "env-image"
        challenge = {"cpu_only_jobs": False}

        # Mock objects returned by the functions
        MockV1EnvVar.side_effect = lambda name, value: f"mock-envvar-{name}"
        MockV1Container.side_effect = lambda *args, **kwargs: "mock-container"
        MockV1PodSpec.return_value = "mock-podspec"
        MockV1PodTemplateSpec.return_value = "mock-podtemplatespec"
        MockV1JobSpec.return_value = "mock-jobspec"
        MockGetVolumeMountList.return_value = "mock-volume-mount-list"
        MockGetJobConstraints.return_value = {"nvidia.com/gpu": "1"}
        MockGetInitContainer.return_value = "mock-init-container"
        MockGetVolumeList.return_value = "mock-volume-list"
        MockGetJobObject.return_value = "mock-job-object"

        # Act
        # Pin the buffer to the default so the active_deadline_seconds
        # assertion below is independent of any ACTIVE_DEADLINE_BUFFER_SECONDS
        # set in the host/CI environment at module import.
        with patch(
            "scripts.workers.code_upload_submission_worker."
            "ACTIVE_DEADLINE_BUFFER_SECONDS",
            300,
        ), patch(
            "scripts.workers.code_upload_submission_worker."
            "MAX_QUEUE_WAIT_SECONDS",
            172800,
        ):
            result = create_job_object(message, environment_image, challenge)

        # Assert
        self.assertEqual(result, "mock-job-object")

        # Verify the mocked functions were called with the expected arguments
        MockGetVolumeMountList.assert_called_once_with("/dataset")
        MockGetJobConstraints.assert_called_once_with(challenge)
        MockGetInitContainer.assert_called_once_with(message["submission_pk"])
        MockGetVolumeList.assert_called_once()
        MockGetJobObject.assert_called_once_with(123, "mock-jobspec", None)
        MockV1EnvVar.assert_any_call(name="PYTHONUNBUFFERED", value="1")
        MockV1EnvVar.assert_any_call(name="AUTH_TOKEN", value="auth_token")
        MockV1EnvVar.assert_any_call(
            name="BODY",
            value=(
                '{"submission_pk": 123, "submitted_image_uri": "test-image-uri", '
                '"submission_meta": {"submission_time_limit": 3600}}'
            ),
        )
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_TIME_LIMIT", value="3600"
        )

        MockV1Container.assert_any_call(
            name="agent",
            image=message["submitted_image_uri"],
            env=["mock-envvar-PYTHONUNBUFFERED"],
        )

        MockV1Container.assert_any_call(
            name="environment",
            image=environment_image,
            env=[
                "mock-envvar-PYTHONUNBUFFERED",
                "mock-envvar-AUTH_TOKEN",
                "mock-envvar-EVALAI_API_SERVER",
                "mock-envvar-BODY",
                "mock-envvar-SUBMISSION_TIME_LIMIT",
            ],
            resources=client.V1ResourceRequirements(
                limits={"nvidia.com/gpu": "1"}
            ),
            volume_mounts="mock-volume-mount-list",
        )

        # The time limit is enforced on the Pod, counted from when it is
        # placed on a node, so waiting for a GPU does not use it up.
        MockV1PodSpec.assert_called_once_with(
            init_containers=["mock-init-container"],
            containers=["mock-container", "mock-container"],
            restart_policy="Never",
            volumes="mock-volume-list",
            active_deadline_seconds=3900,
            node_selector=None,
            affinity=None,
        )

        MockV1PodTemplateSpec.assert_called_once_with(
            metadata=client.V1ObjectMeta(labels={"app": "evaluation"}),
            spec="mock-podspec",
        )

        MockV1JobSpec.assert_called_once_with(
            backoff_limit=MAX_POD_DISRUPTIONS,
            template="mock-podtemplatespec",
            active_deadline_seconds=3900 + 172800,
        )

    @patch("scripts.workers.code_upload_submission_worker.get_job_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_empty_volume_object"
    )
    @patch(
        "scripts.workers.code_upload_submission_worker.get_volume_mount_object"
    )
    @patch(
        "scripts.workers.code_upload_submission_worker.get_config_map_volume_object"
    )
    @patch("scripts.workers.code_upload_submission_worker.get_volume_list")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_volume_mount_list"
    )
    @patch("scripts.workers.code_upload_submission_worker.get_init_container")
    @patch("scripts.workers.code_upload_submission_worker.get_job_constraints")
    @patch("scripts.workers.code_upload_submission_worker.client.V1EnvVar")
    @patch("scripts.workers.code_upload_submission_worker.client.V1Container")
    @patch("scripts.workers.code_upload_submission_worker.client.V1PodSpec")
    @patch(
        "scripts.workers.code_upload_submission_worker.client.V1PodTemplateSpec"
    )
    @patch("scripts.workers.code_upload_submission_worker.client.V1JobSpec")
    def test_create_static_code_upload_submission_job_object(
        self,
        MockV1JobSpec,
        MockV1PodTemplateSpec,
        MockV1PodSpec,
        MockV1Container,
        MockV1EnvVar,
        MockGetJobConstraints,
        MockGetInitContainer,
        MockGetVolumeMountList,
        MockGetVolumeList,
        MockGetConfigMapVolumeObject,
        MockGetVolumeMountObject,
        MockGetEmptyVolumeObject,
        MockGetJobObject,
    ):
        # Arrange
        message = {
            "submission_pk": 123,
            "submitted_image_uri": "test-image-uri",
            "challenge_pk": 1,
            "phase_pk": 2,
            "submission_meta": {"submission_time_limit": 3600},
        }
        challenge = {"cpu_only_jobs": False}

        # Mock return values
        MockV1EnvVar.side_effect = lambda name, value: f"mock-envvar-{name}"
        MockV1Container.side_effect = lambda *args, **kwargs: "mock-container"
        MockV1PodSpec.return_value = "mock-podspec"
        MockV1PodTemplateSpec.return_value = "mock-podtemplatespec"
        MockV1JobSpec.return_value = "mock-jobspec"
        MockGetJobConstraints.return_value = {"nvidia.com/gpu": "1"}
        MockGetInitContainer.return_value = "mock-init-container"
        MockGetVolumeMountList.return_value = []
        MockGetVolumeList.return_value = []
        MockGetConfigMapVolumeObject.return_value = "mock-config-map-volume"
        MockGetVolumeMountObject.side_effect = (
            lambda mount_path, name, sub_path=None: f"mock-volume-mount-{name}"
        )
        MockGetEmptyVolumeObject.return_value = "mock-empty-volume"
        MockGetJobObject.return_value = "mock-job-object"

        # Act
        # Pin the buffer to the default so the active_deadline_seconds
        # assertion below is independent of any ACTIVE_DEADLINE_BUFFER_SECONDS
        # set in the host/CI environment at module import.
        with patch(
            "scripts.workers.code_upload_submission_worker."
            "ACTIVE_DEADLINE_BUFFER_SECONDS",
            300,
        ), patch(
            "scripts.workers.code_upload_submission_worker."
            "MAX_QUEUE_WAIT_SECONDS",
            172800,
        ):
            result = create_static_code_upload_submission_job_object(
                message, challenge
            )

        # Assert
        self.assertEqual(result, "mock-job-object")

        # Verify calls
        MockV1EnvVar.assert_any_call(name="PYTHONUNBUFFERED", value="1")
        MockV1EnvVar.assert_any_call(name="SUBMISSION_PK", value="123")
        MockV1EnvVar.assert_any_call(name="CHALLENGE_PK", value="1")
        MockV1EnvVar.assert_any_call(name="PHASE_PK", value="2")
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_TIME_LIMIT", value="3600"
        )
        MockV1EnvVar.assert_any_call(name="SUBMISSION_TIME_DELTA", value="30")
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_FILE_SETTLE_SECONDS",
            value=str(SIDECAR_FILE_SETTLE_SECONDS),
        )
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_UPLOAD_TIMEOUT",
            value=str(SIDECAR_UPLOAD_TIMEOUT_SECONDS),
        )
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_UPLOAD_RETRIES", value=str(SIDECAR_UPLOAD_RETRIES)
        )
        MockV1EnvVar.assert_any_call(
            name="SUBMISSION_UPLOAD_RETRY_DELAY",
            value=str(SIDECAR_UPLOAD_RETRY_DELAY_SECONDS),
        )
        MockV1EnvVar.assert_any_call(name="AUTH_TOKEN", value="auth_token")
        MockV1EnvVar.assert_any_call(
            name="EVALAI_API_SERVER", value=EVALAI_API_SERVER
        )

        MockGetVolumeMountList.assert_called_once_with("/dataset", True)
        MockGetVolumeList.assert_called_once()
        MockGetConfigMapVolumeObject.assert_called_once_with(
            "evalai-scripts-cm", "evalai-scripts"
        )
        MockGetVolumeMountObject.assert_any_call(
            "/evalai_scripts", "evalai-scripts", True
        )
        MockGetVolumeMountObject.assert_any_call(
            "/submission", "submissions-dir"
        )
        MockGetEmptyVolumeObject.assert_called_once_with("submissions-dir")
        MockGetJobObject.assert_called_once_with(123, "mock-jobspec", None)

        # Verify calls for volumes and mounts
        MockGetVolumeList.assert_called_once()
        MockGetEmptyVolumeObject.assert_called_once_with("submissions-dir")
        MockGetVolumeMountObject.assert_any_call(
            "/submission", "submissions-dir"
        )
        self.assertIn("mock-config-map-volume", MockGetVolumeList.return_value)
        self.assertIn(
            "mock-volume-mount-submissions-dir",
            MockGetVolumeMountList.return_value,
        )

        # Verify container configurations
        MockV1Container.assert_any_call(
            name="submission",
            image="test-image-uri",
            env=[
                "mock-envvar-PYTHONUNBUFFERED",
                "mock-envvar-SUBMISSION_PATH",
                "mock-envvar-CHALLENGE_PK",
                "mock-envvar-PHASE_PK",
            ],
            resources=client.V1ResourceRequirements(
                limits={"nvidia.com/gpu": "1"}
            ),
            volume_mounts=MockGetVolumeMountList.return_value,
        )

        MockV1Container.assert_any_call(
            name="sidecar-container",
            image="ubuntu:latest",
            command=[
                "/bin/sh",
                "-c",
                "timeout -k 10 600 sh -c 'apt update && apt install -y curl' && "
                "sh /evalai_scripts/monitor_submission.sh",
            ],
            env=[
                "mock-envvar-SUBMISSION_PATH",
                "mock-envvar-CHALLENGE_PK",
                "mock-envvar-PHASE_PK",
                "mock-envvar-SUBMISSION_PK",
                "mock-envvar-AUTH_TOKEN",
                "mock-envvar-EVALAI_API_SERVER",
                "mock-envvar-SUBMISSION_TIME_LIMIT",
                "mock-envvar-SUBMISSION_TIME_DELTA",
                "mock-envvar-SUBMISSION_FILE_SETTLE_SECONDS",
                "mock-envvar-SUBMISSION_UPLOAD_TIMEOUT",
                "mock-envvar-SUBMISSION_UPLOAD_RETRIES",
                "mock-envvar-SUBMISSION_UPLOAD_RETRY_DELAY",
            ],
            volume_mounts=MockGetVolumeMountList.return_value,
        )

        # The Pods carry the sidecar's startup timeout, which tells the
        # worker that the sidecar's install is bounded.
        self.assertEqual(
            MockV1PodTemplateSpec.call_args.kwargs["metadata"].annotations,
            {SIDECAR_STARTUP_TIMEOUT_ANNOTATION: "600"},
        )

        # The time limit is enforced on the Pod, counted from when it is
        # placed on a node, so waiting for a GPU does not use it up.
        self.assertEqual(
            MockV1PodSpec.call_args.kwargs["active_deadline_seconds"], 3900
        )
        self.assertEqual(
            MockV1PodSpec.call_args.kwargs["termination_grace_period_seconds"],
            600,
        )

        # Verify job creation
        MockV1JobSpec.assert_called_once_with(
            backoff_limit=MAX_POD_DISRUPTIONS,
            template="mock-podtemplatespec",
            active_deadline_seconds=3900 + 172800,
        )
        MockGetJobObject.assert_called_once_with(123, "mock-jobspec", None)

    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_create_job(self, MockLogger):
        # Arrange
        mock_api_instance = MagicMock()
        mock_api_instance.api_client = client.ApiClient()
        job = client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(name="submission-1"),
            spec=client.V1JobSpec(
                backoff_limit=MAX_POD_DISRUPTIONS,
                template=client.V1PodTemplateSpec(
                    spec=client.V1PodSpec(
                        containers=[], restart_policy="Never"
                    )
                ),
            ),
        )
        mock_api_response = MagicMock()
        mock_api_instance.create_namespaced_job.return_value = (
            mock_api_response
        )

        # Act
        response = create_job(mock_api_instance, job)

        # Assert
        mock_api_instance.create_namespaced_job.assert_called_once_with(
            body={
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "submission-1"},
                "spec": {
                    "backoffLimit": MAX_POD_DISRUPTIONS,
                    "template": {
                        "spec": {"containers": [], "restartPolicy": "Never"}
                    },
                    "podFailurePolicy": POD_FAILURE_POLICY,
                },
            },
            namespace="default",
            pretty=True,
        )
        MockLogger.info.assert_called_once_with(
            "Job created with status='%s'" % str(mock_api_response.status)
        )
        self.assertEqual(response, mock_api_response)

    @patch(
        "scripts.workers.code_upload_submission_worker.client.V1DeleteOptions"
    )
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_delete_job(self, MockLogger, MockV1DeleteOptions):
        # Arrange
        mock_api_instance = MagicMock()
        mock_job_name = "test-job"
        mock_api_response = MagicMock()
        mock_api_instance.delete_namespaced_job.return_value = (
            mock_api_response
        )
        mock_delete_options = MagicMock()
        MockV1DeleteOptions.return_value = mock_delete_options

        # Act
        delete_job(mock_api_instance, mock_job_name)

        # Assert
        mock_api_instance.delete_namespaced_job.assert_called_once_with(
            name=mock_job_name,
            namespace="default",
            body=mock_delete_options,
        )
        MockLogger.info.assert_called_once_with(
            "Job deleted with status='%s'" % str(mock_api_response.status)
        )
        MockV1DeleteOptions.assert_called_once_with(
            propagation_policy="Foreground",
            grace_period_seconds=5,
            preconditions=None,
        )

    @patch("scripts.workers.code_upload_submission_worker.create_job")
    @patch(
        "scripts.workers.code_upload_submission_worker.create_static_code_upload_submission_job_object"
    )
    @patch("scripts.workers.code_upload_submission_worker.create_job_object")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_process_submission_callback(
        self,
        MockLogger,
        MockCreateJobObject,
        MockCreateStaticJobObject,
        MockCreateJob,
    ):
        # Arrange
        mock_api_instance = MagicMock()
        mock_body = {
            "submission_pk": 123,
            "is_static_dataset_code_upload_submission": False,
            "challenge_pk": 1,
        }
        mock_challenge_phase = {"environment_image": "test-image"}
        # No on_demand_fallback: the Job is not pinned to a capacity type.
        mock_challenge = {}
        mock_evalai = MagicMock()

        mock_job_object = MagicMock()
        MockCreateJobObject.return_value = mock_job_object
        mock_response = MagicMock()
        mock_response.metadata.name = "test-job-name"
        MockCreateJob.return_value = mock_response

        # Act
        process_submission_callback(
            mock_api_instance,
            mock_body,
            mock_challenge_phase,
            mock_challenge,
            mock_evalai,
        )

        # Assert
        MockLogger.info.assert_called_with("Received submission message")
        MockCreateJobObject.assert_called_once_with(
            mock_body,
            mock_challenge_phase["environment_image"],
            mock_challenge,
            None,
        )
        # Not held: this worker has not yet confirmed it can release it.
        MockCreateJob.assert_called_once_with(
            mock_api_instance, mock_job_object, hold=False
        )
        mock_evalai.update_submission_status.assert_called_once_with(
            {
                "submission_status": "queued",
                "submission": 123,
                "job_name": "test-job-name",
            },
            mock_body["challenge_pk"],
        )

    @patch("scripts.workers.code_upload_submission_worker.create_job")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_process_submission_callback_pins_fallback_jobs_to_spot(
        self, MockLogger, MockCreateJob
    ):
        """A challenge with an On-Demand fallback nodegroup keeps its new
        Jobs off it, ready or not."""
        mock_evalai = MagicMock()
        for body, environment_image, challenge in (
            (
                FALLBACK_MESSAGE,
                None,
                {"id": 1, "fallback_nodegroup_name": "ng-on-demand"},
            ),
            (
                dict(
                    FALLBACK_MESSAGE,
                    is_static_dataset_code_upload_submission=False,
                ),
                "environment:image",
                {
                    "id": 1,
                    "on_demand_fallback": True,
                    "fallback_nodegroup_name": "ng-on-demand",
                    "cpu_only_jobs": True,
                    "job_cpu_cores": "1",
                    "job_memory": "1Gi",
                },
            ),
        ):
            with self.subTest(
                static=body["is_static_dataset_code_upload_submission"]
            ):
                MockCreateJob.reset_mock()
                process_submission_callback(
                    MagicMock(),
                    dict(body),
                    {"environment_image": environment_image},
                    challenge,
                    mock_evalai,
                )
                job = MockCreateJob.call_args[0][1]
                self.assertEqual(job.metadata.name, "submission-42")
                self.assertIsNone(job.spec.template.spec.node_selector)
                self.assertEqual(
                    _avoided_nodegroups(job),
                    [(NODEGROUP_LABEL, "NotIn", ["ng-on-demand"])],
                )

    @patch("scripts.workers.code_upload_submission_worker.create_job")
    @patch(
        "scripts.workers.code_upload_submission_worker.create_static_code_upload_submission_job_object"
    )
    @patch("scripts.workers.code_upload_submission_worker.create_job_object")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_process_submission_callback_static_job(
        self,
        MockLogger,
        MockCreateJobObject,
        MockCreateStaticJobObject,
        MockCreateJob,
    ):
        # Arrange
        mock_api_instance = MagicMock()
        mock_body = {
            "submission_pk": 123,
            "is_static_dataset_code_upload_submission": True,
            "challenge_pk": 1,
        }
        mock_challenge_phase = MagicMock()
        # No on_demand_fallback: the Job is not pinned to a capacity type.
        mock_challenge = {}
        mock_evalai = MagicMock()

        mock_static_job_object = MagicMock()
        MockCreateStaticJobObject.return_value = mock_static_job_object
        mock_response = MagicMock()
        mock_response.metadata.name = "test-job-name"
        MockCreateJob.return_value = mock_response

        # Act
        process_submission_callback(
            mock_api_instance,
            mock_body,
            mock_challenge_phase,
            mock_challenge,
            mock_evalai,
        )

        # Assert
        MockLogger.info.assert_called_with("Received submission message")
        MockCreateStaticJobObject.assert_called_once_with(
            mock_body, mock_challenge, None
        )
        # Not held: this worker has not yet confirmed it can release it.
        MockCreateJob.assert_called_once_with(
            mock_api_instance, mock_static_job_object, hold=False
        )
        mock_evalai.update_submission_status.assert_called_once_with(
            {
                "submission_status": "queued",
                "submission": 123,
                "job_name": "test-job-name",
            },
            mock_body["challenge_pk"],
        )

    @patch("scripts.workers.code_upload_submission_worker.client.BatchV1Api")
    @patch("scripts.workers.code_upload_submission_worker.client.ApiClient")
    @patch(
        "scripts.workers.code_upload_submission_worker.client.Configuration"
    )
    def test_get_api_object(
        self, MockConfiguration, MockApiClient, MockBatchV1Api
    ):
        # Arrange
        mock_challenge = {"id": 1}
        mock_evalai = MagicMock()
        mock_evalai.get_aws_eks_bearer_token.return_value = {
            "aws_eks_bearer_token": "fake-token"
        }

        # Act
        api_instance = get_api_object(
            "fake-cluster", "fake-endpoint", mock_challenge, mock_evalai
        )

        # Assert
        MockConfiguration.assert_called_once()
        MockConfiguration().host = "fake-endpoint"
        MockConfiguration().verify_ssl = True
        MockConfiguration().ssl_ca_cert = (
            "/code/scripts/workers/certificate.crt"
        )
        MockConfiguration().api_key["authorization"] = "fake-token"
        MockConfiguration().api_key_prefix["authorization"] = "Bearer"
        MockApiClient.assert_called_once_with(MockConfiguration())
        MockBatchV1Api.assert_called_once_with(MockApiClient())
        self.assertEqual(api_instance, MockBatchV1Api())

    @patch("scripts.workers.code_upload_submission_worker.client.ApiClient")
    @patch(
        "scripts.workers.code_upload_submission_worker.client.Configuration"
    )
    def test_get_api_client(self, MockConfiguration, MockApiClient):
        # Arrange
        mock_challenge = {"id": 1}
        mock_evalai = MagicMock()
        mock_evalai.get_aws_eks_bearer_token.return_value = {
            "aws_eks_bearer_token": "fake-token"
        }

        # Act
        api_instance = get_api_client(
            "fake-cluster", "fake-endpoint", mock_challenge, mock_evalai
        )

        # Assert
        MockConfiguration.assert_called_once()
        MockConfiguration().host = "fake-endpoint"
        MockConfiguration().verify_ssl = True
        MockConfiguration().ssl_ca_cert = (
            "/code/scripts/workers/certificate.crt"
        )
        MockConfiguration().api_key["authorization"] = "fake-token"
        MockConfiguration().api_key_prefix["authorization"] = "Bearer"
        MockApiClient.assert_called_once_with(MockConfiguration())
        self.assertEqual(api_instance, MockApiClient())

    @patch("scripts.workers.code_upload_submission_worker.client.CoreV1Api")
    @patch("scripts.workers.code_upload_submission_worker.client.ApiClient")
    @patch(
        "scripts.workers.code_upload_submission_worker.client.Configuration"
    )
    def test_get_core_v1_api_object(
        self, MockConfiguration, MockApiClient, MockCoreV1Api
    ):
        # Arrange
        mock_challenge = {"id": 1}
        mock_evalai = MagicMock()
        mock_evalai.get_aws_eks_bearer_token.return_value = {
            "aws_eks_bearer_token": "fake-token"
        }

        # Act
        api_instance = get_core_v1_api_object(
            "fake-cluster", "fake-endpoint", mock_challenge, mock_evalai
        )

        # Assert
        MockConfiguration.assert_called_once()
        MockConfiguration().host = "fake-endpoint"
        MockConfiguration().verify_ssl = True
        MockConfiguration().ssl_ca_cert = (
            "/code/scripts/workers/certificate.crt"
        )
        MockConfiguration().api_key["authorization"] = "fake-token"
        MockConfiguration().api_key_prefix["authorization"] = "Bearer"
        MockApiClient.assert_called_once_with(MockConfiguration())
        MockCoreV1Api.assert_called_once_with(MockApiClient())
        self.assertEqual(api_instance, MockCoreV1Api())

    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_read_job(self, MockLogger):
        # Arrange
        mock_api_instance = MagicMock()
        mock_job_name = "test-job"
        mock_namespace = "default"
        mock_api_response = MagicMock()
        mock_api_instance.read_namespaced_job.return_value = mock_api_response

        # Act
        api_response = read_job(mock_api_instance, mock_job_name)

        # Assert
        mock_api_instance.read_namespaced_job.assert_called_once_with(
            mock_job_name, mock_namespace
        )
        self.assertEqual(api_response, mock_api_response)
        MockLogger.exception.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_no_pods_returned(
        self, MockLogger, mock_get_pods_from_job, mock_cleanup_submission
    ):
        # Arrange
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        mock_get_pods_from_job.return_value = None

        # Act
        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            "test-job",
            1,
            1,
            1,
            "Test message",
            "test-queue",
            False,
            False,
        )

        # Assert
        MockLogger.exception.assert_called_once_with(
            "Exception while reading Job test-job, does not exist."
        )
        mock_cleanup_submission.assert_called_once()

    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_pods_in_pending_state(
        self, MockLogger, mock_get_pods_from_job, mock_cleanup_submission
    ):
        # Arrange
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        mock_pods_list = MagicMock()
        mock_pods_list.items[0].status.container_statuses = None
        mock_get_pods_from_job.return_value = mock_pods_list

        # Act
        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            "test-job",
            1,
            1,
            1,
            "Test message",
            "test-queue",
            False,
            False,
        )

        # Assert
        MockLogger.info.assert_called_once_with(
            "Job pods in pending state, waiting for node assignment for submission 1"
        )
        mock_cleanup_submission.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_general_exception_handling(
        self, MockLogger, mock_get_pods_from_job, mock_cleanup_submission
    ):
        # Arrange
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        mock_get_pods_from_job.side_effect = Exception("General Exception")

        # Act
        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            "test-job",
            1,
            1,
            1,
            "Test message",
            "test-queue",
            False,
            False,
        )

        # Assert
        MockLogger.exception.assert_called_once_with(
            "Exception while reading Job General Exception"
        )
        mock_cleanup_submission.assert_called_once()

    @patch(
        "scripts.workers.code_upload_submission_worker.open",
        new_callable=mock_open,
        read_data="mock manifest content",
    )
    @patch("scripts.workers.code_upload_submission_worker.yaml.load")
    @patch("scripts.workers.code_upload_submission_worker.client.AppsV1Api")
    def test_install_gpu_drivers_success(
        self, mock_apps_api, mock_yaml_load, mock_open_file
    ):
        # Setup
        mock_api_instance = MagicMock()
        mock_apps_api_instance = mock_apps_api.return_value
        mock_yaml_load.return_value = {"metadata": {"namespace": "default"}}

        # Run
        install_gpu_drivers(mock_api_instance)

        # Assertions
        mock_open_file.assert_called_once_with(
            "/code/scripts/workers/code_upload_worker_utils/nvidia-device-plugin.yml"
        )
        mock_yaml_load.assert_called_once_with(
            "mock manifest content", yaml.FullLoader
        )  # Updated this line
        mock_apps_api_instance.create_namespaced_daemon_set.assert_called_once_with(
            "default", mock_yaml_load.return_value
        )

    @patch(
        "scripts.workers.code_upload_submission_worker.open",
        new_callable=mock_open,
        read_data="mock manifest content",
    )
    @patch("scripts.workers.code_upload_submission_worker.yaml.load")
    @patch("scripts.workers.code_upload_submission_worker.client.AppsV1Api")
    def test_install_gpu_drivers_already_installed(
        self, mock_apps_api, mock_yaml_load, mock_open_file
    ):
        # Setup
        mock_api_instance = MagicMock()
        mock_apps_api_instance = mock_apps_api.return_value
        mock_yaml_load.return_value = {"metadata": {"namespace": "default"}}
        mock_apps_api_instance.create_namespaced_daemon_set.side_effect = (
            ApiException(status=409)
        )

        # Run
        install_gpu_drivers(mock_api_instance)

        # Assertions
        mock_open_file.assert_called_once()
        mock_yaml_load.assert_called_once()
        mock_apps_api_instance.create_namespaced_daemon_set.assert_called_once()

    @patch(
        "scripts.workers.code_upload_submission_worker.open",
        new_callable=mock_open,
        read_data="mock manifest content",
    )
    @patch("scripts.workers.code_upload_submission_worker.yaml.load")
    @patch("scripts.workers.code_upload_submission_worker.client.AppsV1Api")
    def test_install_gpu_drivers_raises_exception(
        self, mock_apps_api, mock_yaml_load, mock_open_file
    ):
        # Setup
        mock_api_instance = MagicMock()
        mock_apps_api_instance = mock_apps_api.return_value
        mock_yaml_load.return_value = {"metadata": {"namespace": "default"}}
        mock_apps_api_instance.create_namespaced_daemon_set.side_effect = (
            ApiException(status=500)
        )

        # Run and Assert
        with self.assertRaises(ApiException):
            install_gpu_drivers(mock_api_instance)

        mock_open_file.assert_called_once()
        mock_yaml_load.assert_called_once()
        mock_apps_api_instance.create_namespaced_daemon_set.assert_called_once()

    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    @patch("scripts.workers.code_upload_submission_worker.install_gpu_drivers")
    @patch(
        "scripts.workers.code_upload_submission_worker.create_script_config_map"
    )
    @patch("scripts.workers.code_upload_submission_worker.create_configmap")
    def test_main_successful_execution(
        self,
        mock_create_configmap,
        mock_create_script_config_map,
        mock_install_gpu_drivers,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
    ):
        # Setup
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": False,
            "is_static_dataset_code_upload": True,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_evalai_instance.get_aws_eks_cluster_details.return_value = {
            "name": "test-cluster",
            "cluster_endpoint": "https://cluster-endpoint",
        }
        mock_killer_instance = mock_killer.return_value
        mock_killer_instance.kill_now = True

        # Run
        main()

        # Assertions
        # Updated to allow multiple calls
        mock_evalai_instance.get_challenge_by_queue_name.assert_called()
        assert (
            mock_evalai_instance.get_challenge_by_queue_name.call_count == 2
        )  # Verifies the number of calls

    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_main_without_gpu_installation(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
    ):
        # Setup
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": True,
            "is_static_dataset_code_upload": False,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_killer_instance = mock_killer.return_value
        mock_killer_instance.kill_now = True

        # Run
        main()

        # Assertions
        mock_evalai_instance.get_challenge_by_queue_name.assert_called()
        assert mock_evalai_instance.get_challenge_by_queue_name.call_count == 2


class TestProcessSubmissionCallbackException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_process_submission_callback_logs_exception(self, MockLogger):
        with patch(
            "scripts.workers.code_upload_submission_worker.create_job_object",
            side_effect=Exception("AUTH_TOKEN=fake-job-value"),
        ):
            mock_api_instance = MagicMock()
            mock_body = {
                "submission_pk": 123,
                "is_static_dataset_code_upload_submission": False,
                "challenge_pk": 1,
            }
            mock_challenge_phase = {"environment_image": "test-image"}
            mock_challenge = MagicMock()
            mock_evalai = MagicMock()

            process_submission_callback(
                mock_api_instance,
                mock_body,
                mock_challenge_phase,
                mock_challenge,
                mock_evalai,
            )

            # Assert
            MockLogger.error.assert_called_once_with(
                "Failed to process submission message (%s)", "Exception"
            )
            MockLogger.exception.assert_not_called()


class TestGetRunningJobsException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_get_running_jobs_handles_apiexception(self, MockLogger):
        mock_api_instance = MagicMock()
        mock_api_instance.list_namespaced_job.side_effect = ApiException(
            "API error"
        )

        with self.assertRaises(UnboundLocalError):
            get_running_jobs(mock_api_instance)
        MockLogger.exception.assert_called_once()


class TestReadJobException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_read_job_handles_apiexception(self, MockLogger):
        mock_api_instance = MagicMock()
        mock_api_instance.read_namespaced_job.side_effect = ApiException(
            "API error"
        )

        result = read_job(mock_api_instance, "test-job")
        MockLogger.exception.assert_called_once()
        logged_message = MockLogger.exception.call_args[0][0]
        assert "Exception while reading Job with error" in logged_message
        assert "API error" in logged_message
        self.assertIsNone(result)


class TestCleanupSubmissionException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_cleanup_submission_outer_exception(self, MockLogger):
        mock_api_instance = MagicMock()
        mock_evalai = MagicMock()

        mock_evalai.update_submission_data.side_effect = Exception(
            "Test outer exception"
        )
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        stderr = "stderr"
        environment_log = "env_log"
        message = {"receipt_handle": "abc"}
        queue_name = "queue"
        is_remote = False

        cleanup_submission(
            mock_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            stderr,
            environment_log,
            message,
            queue_name,
            is_remote,
        )

        MockLogger.exception.assert_called()
        logged_message = MockLogger.exception.call_args[0][0]
        assert (
            "Exception while cleanup Submission 1:  Test outer exception"
            in logged_message
        )


class TestCleanupSubmissionDeleteJobException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.delete_job")
    def test_cleanup_submission_delete_job_exception(
        self, MockDeleteJob, MockLogger
    ):
        mock_api_instance = MagicMock()
        mock_evalai = MagicMock()

        # The On-Demand Job a move may have left is gone; deleting the
        # submission's own Job then fails.
        MockDeleteJob.side_effect = [None, Exception("Delete job failed")]
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        stderr = "stderr"
        environment_log = "env_log"
        message = {"receipt_handle": "abc"}
        queue_name = "queue"
        is_remote = False

        cleanup_submission(
            mock_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            stderr,
            environment_log,
            message,
            queue_name,
            is_remote,
        )

        MockLogger.exception.assert_any_call(
            "Failed to delete submission job: Delete job failed"
        )
        mock_evalai.delete_message_from_sqs_queue.assert_called_once_with(
            "abc"
        )

    def test_the_failure_is_reported_as_the_jobs(self):
        """EvalAI then ignores it if the submission has moved on."""
        mock_evalai = MagicMock()

        with patch("scripts.workers.code_upload_submission_worker.delete_job"):
            cleanup_submission(
                MagicMock(),
                mock_evalai,
                "job-1",
                1,
                2,
                3,
                "stderr",
                "env_log",
                {},
                "queue",
                False,
            )

        ((data, challenge_pk, _), _) = (
            mock_evalai.update_submission_data.call_args
        )
        self.assertEqual(challenge_pk, 2)
        self.assertEqual(data["submission_status"], "FAILED")
        self.assertEqual(data["job_failure"], "true")


class TestUpdateFailedJobsAndSendLogsDisableLogs(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    def test_disable_logs_sets_errors_to_none(self, mock_get_pods_from_job):
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        message = {}
        queue_name = "queue"
        is_remote = False
        disable_logs = True

        mock_pods_list = MagicMock()
        mock_pods_list.items = [MagicMock()]
        mock_pods_list.items[0].status.container_statuses = [MagicMock()]
        mock_get_pods_from_job.return_value = mock_pods_list

        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            message,
            queue_name,
            is_remote,
            disable_logs,
        )


class TestUpdateFailedJobsAndSendLogsPodLog(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    def test_pod_log_handling(
        self, mock_get_pods_from_job, MockLogger, mock_cleanup_submission
    ):
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        message = {}
        queue_name = "queue"
        is_remote = False
        disable_logs = False

        mock_container_state = MagicMock()
        mock_container_state.terminated = MagicMock()
        mock_container = MagicMock()
        mock_container.name = "environment"
        mock_container.state = mock_container_state

        mock_pod_status = MagicMock()
        mock_pod_status.container_statuses = [mock_container]
        mock_pod_metadata = MagicMock()
        mock_pod_metadata.name = "pod-1"
        mock_pod_item = MagicMock()
        mock_pod_item.status = mock_pod_status
        mock_pod_item.metadata = mock_pod_metadata

        mock_pods_list = MagicMock()
        mock_pods_list.items = [mock_pod_item]
        mock_get_pods_from_job.return_value = mock_pods_list

        mock_pod_log_response = MagicMock()
        mock_pod_log_response.data = (
            b"AUTH_TOKEN="
            + b"x" * 10000
            + b"\nlog-data\nRDS_PASSWORD=old-value"
        )
        mock_core_v1_api_instance.read_namespaced_pod_log.return_value = (
            mock_pod_log_response
        )

        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            message,
            queue_name,
            is_remote,
            disable_logs,
        )

        mock_core_v1_api_instance.read_namespaced_pod_log.assert_called_once_with(
            name="pod-1",
            namespace="default",
            _return_http_data_only=True,
            _preload_content=False,
            container="environment",
        )
        self.assertEqual(
            mock_cleanup_submission.call_args[0][7],
            "[REDACTED]\nlog-data\n[REDACTED]",
        )


class TestUpdateFailedJobsAndSendLogsPodLogException(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    def test_pod_log_apiexception(
        self, mock_get_pods_from_job, MockLogger, mock_cleanup_submission
    ):
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        message = {}
        queue_name = "queue"
        is_remote = False
        disable_logs = False

        mock_container_state = MagicMock()
        mock_container_state.terminated = MagicMock()
        mock_container = MagicMock()
        mock_container.name = "environment"
        mock_container.state = mock_container_state

        mock_pod_status = MagicMock()
        mock_pod_status.container_statuses = [mock_container]
        mock_pod_metadata = MagicMock()
        mock_pod_metadata.name = "pod-1"
        mock_pod_item = MagicMock()
        mock_pod_item.status = mock_pod_status
        mock_pod_item.metadata = mock_pod_metadata

        mock_pods_list = MagicMock()
        mock_pods_list.items = [mock_pod_item]
        mock_get_pods_from_job.return_value = mock_pods_list

        mock_core_v1_api_instance.read_namespaced_pod_log.side_effect = (
            ApiException("Pod log error")
        )

        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            message,
            queue_name,
            is_remote,
            disable_logs,
        )

        logged_message = MockLogger.exception.call_args[0][0]
        assert "Exception while reading Job logs" in logged_message
        assert "Pod log error" in logged_message


class TestUpdateFailedJobsAndSendLogsSubmissionError(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    def test_submission_error_assignment(
        self, mock_get_pods_from_job, mock_cleanup_submission
    ):
        mock_api_instance = MagicMock()
        mock_core_v1_api_instance = MagicMock()
        mock_evalai = MagicMock()
        job_name = "job-1"
        submission_pk = 1
        challenge_pk = 2
        phase_pk = 3
        message = {}
        queue_name = "queue"
        is_remote = False
        disable_logs = False

        mock_container_state = MagicMock()
        mock_container_state.terminated = MagicMock()
        mock_container = MagicMock()
        mock_container.name = "submission"
        mock_container.state = mock_container_state

        mock_pod_status = MagicMock()
        mock_pod_status.container_statuses = [mock_container]
        mock_pod_metadata = MagicMock()
        mock_pod_metadata.name = "pod-1"
        mock_pod_item = MagicMock()
        mock_pod_item.status = mock_pod_status
        mock_pod_item.metadata = mock_pod_metadata

        mock_pods_list = MagicMock()
        mock_pods_list.items = [mock_pod_item]
        mock_get_pods_from_job.return_value = mock_pods_list

        mock_pod_log_response = MagicMock()
        mock_pod_log_response.data.decode.return_value = "submission-log-data"
        mock_core_v1_api_instance.read_namespaced_pod_log.return_value = (
            mock_pod_log_response
        )

        update_failed_jobs_and_send_logs(
            mock_api_instance,
            mock_core_v1_api_instance,
            mock_evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            message,
            queue_name,
            is_remote,
            disable_logs,
        )


class TestUpdateFailedJobsInspectsEveryPod(unittest.TestCase):
    """The running path looks at every Pod when logs are enabled."""

    @staticmethod
    def _pod(
        name,
        *container_states,
        startup_timeout=SIDECAR_STARTUP_TIMEOUT_SECONDS,
        poll_seconds=SIDECAR_POLL_SECONDS,
    ):
        """A Pod whose containers have the given (name, state) pairs.

        With no containers, the Pod is still pending a node. It carries the
        sidecar startup timeout annotation the worker sets, unless
        startup_timeout is None, as on a Job created before the timeout, and
        a sidecar polling every poll_seconds, unless that is None: the Pod
        then has no spec to read it from.
        """
        statuses = [
            client.V1ContainerStatus(
                name=container_name,
                image="image",
                image_id="image-id",
                ready=False,
                restart_count=0,
                state=state,
            )
            for container_name, state in container_states
        ]
        annotations = None
        if startup_timeout is not None:
            annotations = {
                SIDECAR_STARTUP_TIMEOUT_ANNOTATION: str(startup_timeout)
            }
        spec = None
        if poll_seconds is not None:
            spec = client.V1PodSpec(
                containers=[
                    client.V1Container(
                        name="sidecar-container",
                        env=[
                            client.V1EnvVar(
                                name="SUBMISSION_TIME_DELTA",
                                value=str(poll_seconds),
                            )
                        ],
                    )
                ]
            )
        return client.V1Pod(
            metadata=client.V1ObjectMeta(name=name, annotations=annotations),
            spec=spec,
            status=client.V1PodStatus(container_statuses=statuses or None),
        )

    @staticmethod
    def _terminated(minutes_ago=None, exit_code=1):
        finished_at = None
        if minutes_ago is not None:
            finished_at = datetime.now(timezone.utc) - timedelta(
                minutes=minutes_ago
            )
        return client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(
                exit_code=exit_code, finished_at=finished_at
            )
        )

    @staticmethod
    def _running(minutes_ago=60):
        """A running container that started minutes_ago, by default long
        enough ago that a sidecar's startup has ended."""
        return client.V1ContainerState(
            running=client.V1ContainerStateRunning(
                started_at=datetime.now(timezone.utc)
                - timedelta(minutes=minutes_ago)
            )
        )

    def _inspect(self, pods, disable_logs):
        """Run update_failed_jobs_and_send_logs on the given Pods.

        Returns the CoreV1 API mock and the cleanup_submission mock.
        """
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_pod_log.return_value.data = (
            b"Traceback: out of memory"
        )
        module = "scripts.workers.code_upload_submission_worker"
        with patch(
            module + ".get_pods_from_job",
            return_value=client.V1PodList(items=pods),
        ), patch(
            module + ".cleanup_submission"
        ) as mock_cleanup_submission, patch(module + ".logger") as mock_logger:
            update_failed_jobs_and_send_logs(
                MagicMock(),
                core_v1_api_instance,
                MagicMock(),
                "job-1",
                1,
                2,
                3,
                {},
                "queue",
                False,
                disable_logs,
            )
        mock_logger.exception.assert_not_called()
        return core_v1_api_instance, mock_cleanup_submission

    def test_terminated_container_on_a_later_pod_is_found(self):
        """The first listed Pod has not started; the second one has failed."""
        pods = [
            self._pod("pod-pending"),
            self._pod(
                "pod-failed",
                ("agent", self._terminated(2)),
                ("environment", self._running()),
            ),
        ]

        core_v1_api_instance, mock_cleanup_submission = self._inspect(
            pods, disable_logs=False
        )

        core_v1_api_instance.read_namespaced_pod_log.assert_called_once_with(
            name="pod-failed",
            namespace="default",
            _return_http_data_only=True,
            _preload_content=False,
            container="agent",
        )
        mock_cleanup_submission.assert_called_once()
        args = mock_cleanup_submission.call_args[0]
        self.assertEqual(args[6], "Traceback: out of memory")

    def test_terminated_container_does_not_end_it_with_logs_disabled(self):
        """With logs disabled a terminated container is left alone, as before.

        A static code-upload submission container can exit before its sidecar
        uploads the result; failing the submission then would mark a
        successful submission FAILED and delete the Job under the sidecar.
        """
        pods = [
            self._pod(
                "pod-done",
                ("sidecar-container", self._running()),
                ("submission", self._terminated()),
            )
        ]

        core_v1_api_instance, mock_cleanup_submission = self._inspect(
            pods, disable_logs=True
        )

        core_v1_api_instance.read_namespaced_pod_log.assert_not_called()
        mock_cleanup_submission.assert_not_called()

    def test_running_or_pending_pods_are_left_alone(self):
        for disable_logs in (False, True):
            with self.subTest(disable_logs=disable_logs):
                pods = [
                    self._pod("pod-pending"),
                    self._pod("pod-running", ("submission", self._running())),
                ]

                core_v1_api_instance, mock_cleanup_submission = self._inspect(
                    pods, disable_logs
                )

                core_v1_api_instance.read_namespaced_pod_log.assert_not_called()
                mock_cleanup_submission.assert_not_called()

    def test_waits_while_the_sidecar_may_still_upload(self):
        """A finished submission container next to a running sidecar.

        The sidecar uploads the result on its next poll. Failing the
        submission now would delete the Job under it and drop a successful
        result, so the worker waits. That includes a slow upload: one that
        started a full poll after the container exited and is still within
        its retries and timeouts.
        """
        slow_upload_minutes = (
            SIDECAR_POLL_SECONDS + SIDECAR_UPLOAD_MAX_SECONDS
        ) / 60
        cases = [
            (minutes_ago, exit_code)
            for minutes_ago in (1, slow_upload_minutes)
            for exit_code in (0, 1)
        ]
        for minutes_ago, exit_code in cases:
            with self.subTest(minutes_ago=minutes_ago, exit_code=exit_code):
                pods = [
                    self._pod(
                        "pod-done",
                        ("sidecar-container", self._running()),
                        (
                            "submission",
                            self._terminated(minutes_ago, exit_code),
                        ),
                    )
                ]

                core_v1_api_instance, mock_cleanup_submission = self._inspect(
                    pods, disable_logs=False
                )

                core_v1_api_instance.read_namespaced_pod_log.assert_not_called()
                mock_cleanup_submission.assert_not_called()

    def test_waits_while_the_sidecar_may_still_be_starting(self):
        """The grace period counts from when the sidecar polls at the latest.

        A sidecar still installing curl has not polled yet, so a submission
        container that finished more than the grace period ago is not proof
        that nothing will be uploaded. Nor is one next to a sidecar that has
        not started running.
        """
        past_grace_minutes = SIDECAR_UPLOAD_GRACE_SECONDS / 60 + 1
        slow_startup = self._running(
            minutes_ago=past_grace_minutes + 1,
        )
        cases = {
            "startup still within its time limit": (
                slow_startup,
                self._terminated(past_grace_minutes),
            ),
            "sidecar not started yet": (
                client.V1ContainerState(
                    waiting=client.V1ContainerStateWaiting(
                        reason="ContainerCreating"
                    )
                ),
                self._terminated(past_grace_minutes),
            ),
        }
        for name, (sidecar_state, submission_state) in cases.items():
            with self.subTest(name):
                pods = [
                    self._pod(
                        "pod-done",
                        ("sidecar-container", sidecar_state),
                        ("submission", submission_state),
                    )
                ]

                core_v1_api_instance, mock_cleanup_submission = self._inspect(
                    pods, disable_logs=False
                )

                core_v1_api_instance.read_namespaced_pod_log.assert_not_called()
                mock_cleanup_submission.assert_not_called()

    def test_waits_for_an_older_jobs_sidecar_for_as_long_as_it_runs(self):
        """A Job created before the startup timeout runs a sidecar whose
        install has no bound, so elapsed time proves nothing: the worker
        waits until the sidecar exits. A sidecar that exits with an error
        still fails the submission.
        """
        past_grace_minutes = SIDECAR_UPLOAD_GRACE_SECONDS / 60 + 1
        cases = {
            "sidecar running": (self._running(), False),
            "sidecar failed": (self._terminated(0, exit_code=1), True),
        }
        for name, (sidecar_state, fails) in cases.items():
            with self.subTest(name):
                pods = [
                    self._pod(
                        "pod-done",
                        ("sidecar-container", sidecar_state),
                        ("submission", self._terminated(past_grace_minutes)),
                        startup_timeout=None,
                    )
                ]

                _, mock_cleanup_submission = self._inspect(
                    pods, disable_logs=False
                )

                self.assertEqual(mock_cleanup_submission.called, fails)

    def test_leaves_the_outcome_to_evalai_once_the_sidecar_has_reported(self):
        """The sidecar exited 0: EvalAI accepted the result, or the failure.

        An upload leaves the submission running until the evaluation worker
        scores it, which can take longer than the grace period. Failing it
        here would write FAILED over a successful result.
        """
        for minutes_ago in (1, SIDECAR_UPLOAD_GRACE_SECONDS / 60 + 1):
            with self.subTest(minutes_ago=minutes_ago):
                pods = [
                    self._pod(
                        "pod-done",
                        (
                            "sidecar-container",
                            self._terminated(0, exit_code=0),
                        ),
                        ("submission", self._terminated(minutes_ago)),
                    )
                ]

                core_v1_api_instance, mock_cleanup_submission = self._inspect(
                    pods, disable_logs=False
                )

                core_v1_api_instance.read_namespaced_pod_log.assert_not_called()
                mock_cleanup_submission.assert_not_called()

    def test_fails_once_the_sidecar_can_no_longer_upload(self):
        """The sidecar ran past the grace period without uploading, or failed.

        The sidecar exits 1 when EvalAI did not accept the upload (or the
        failure it reports at the time limit), and when it crashes. In every
        case no successful result will be published, so the submission is
        failed with the container's log as before.
        """
        cases = {
            "sidecar still running past the grace period": (
                self._running(),
                self._terminated(SIDECAR_UPLOAD_GRACE_SECONDS / 60 + 1),
            ),
            "upload failed": (
                self._terminated(0, exit_code=1),
                self._terminated(1),
            ),
        }
        for name, (sidecar_state, submission_state) in cases.items():
            with self.subTest(name):
                pods = [
                    self._pod(
                        "pod-done",
                        ("sidecar-container", sidecar_state),
                        ("submission", submission_state),
                    )
                ]

                core_v1_api_instance, mock_cleanup_submission = self._inspect(
                    pods, disable_logs=False
                )

                core_v1_api_instance.read_namespaced_pod_log.assert_called_once()
                mock_cleanup_submission.assert_called_once()
                self.assertEqual(
                    mock_cleanup_submission.call_args[0][6],
                    "Traceback: out of memory",
                )

    def test_a_pod_from_before_the_shorter_poll_keeps_its_longer_grace(self):
        """Its sidecar still polls every 300 seconds after the deploy.

        A Pod's environment is fixed when its Job is created, so a Pod
        created by the previous worker can upload up to 300 seconds after
        its container finished, and a Pod whose interval cannot be read is
        treated the same way.
        """
        legacy_grace = get_sidecar_upload_grace_seconds(
            LEGACY_SIDECAR_POLL_SECONDS
        )
        for poll_seconds in (LEGACY_SIDECAR_POLL_SECONDS, None):
            with self.subTest(poll_seconds=poll_seconds):
                within = [
                    self._pod(
                        "pod-old",
                        ("sidecar-container", self._running()),
                        (
                            "submission",
                            self._terminated(
                                SIDECAR_UPLOAD_GRACE_SECONDS / 60 + 1
                            ),
                        ),
                        poll_seconds=poll_seconds,
                    )
                ]
                _, mock_cleanup_submission = self._inspect(
                    within, disable_logs=False
                )
                mock_cleanup_submission.assert_not_called()

                past = [
                    self._pod(
                        "pod-old",
                        ("sidecar-container", self._running()),
                        (
                            "submission",
                            self._terminated(legacy_grace / 60 + 1),
                        ),
                        poll_seconds=poll_seconds,
                    )
                ]
                _, mock_cleanup_submission = self._inspect(
                    past, disable_logs=False
                )
                mock_cleanup_submission.assert_called_once()


class TestSidecarPollSeconds(unittest.TestCase):
    @staticmethod
    def _pod(*containers):
        return client.V1Pod(spec=client.V1PodSpec(containers=list(containers)))

    @staticmethod
    def _container(name, **env):
        return client.V1Container(
            name=name,
            env=[client.V1EnvVar(name=k, value=v) for k, v in env.items()],
        )

    def test_reads_the_sidecars_interval(self):
        pod = self._pod(
            self._container("submission", SUBMISSION_TIME_DELTA="999"),
            self._container("sidecar-container", SUBMISSION_TIME_DELTA="30"),
        )

        self.assertEqual(get_sidecar_poll_seconds(pod), 30)

    def test_an_unknown_interval_is_the_legacy_one(self):
        for pod in (
            client.V1Pod(),
            self._pod(self._container("sidecar-container")),
            self._pod(
                self._container("sidecar-container", SUBMISSION_TIME_DELTA="x")
            ),
        ):
            with self.subTest(pod=pod):
                self.assertEqual(
                    get_sidecar_poll_seconds(pod), LEGACY_SIDECAR_POLL_SECONDS
                )

    def test_the_grace_grows_with_the_interval(self):
        self.assertEqual(
            get_sidecar_upload_grace_seconds(SIDECAR_POLL_SECONDS),
            SIDECAR_UPLOAD_GRACE_SECONDS,
        )
        self.assertEqual(
            get_sidecar_upload_grace_seconds(LEGACY_SIDECAR_POLL_SECONDS)
            - SIDECAR_UPLOAD_GRACE_SECONDS,
            2 * (LEGACY_SIDECAR_POLL_SECONDS - SIDECAR_POLL_SECONDS),
        )


class TestSidecarDecidesOutcome(unittest.TestCase):
    NOW = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)

    LONG_STARTED = NOW - timedelta(hours=1)

    @staticmethod
    def _status(name, terminated, exit_code=0, started_at=LONG_STARTED):
        state = client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(exit_code=exit_code)
            if terminated
            else None,
            running=None
            if terminated
            else client.V1ContainerStateRunning(started_at=started_at),
        )
        return client.V1ContainerStatus(
            name=name,
            image="image",
            image_id="image-id",
            ready=not terminated,
            restart_count=0,
            state=state,
        )

    def test_the_grace_period_covers_a_poll_and_a_full_upload(self):
        """A container can exit just after a poll, and the upload that the
        next poll starts runs to its last retry's timeout.
        """
        self.assertEqual(
            SIDECAR_UPLOAD_MAX_SECONDS,
            SIDECAR_FILE_SETTLE_SECONDS
            + (SIDECAR_UPLOAD_RETRIES + 1) * SIDECAR_UPLOAD_TIMEOUT_SECONDS
            + SIDECAR_UPLOAD_RETRIES * SIDECAR_UPLOAD_RETRY_DELAY_SECONDS,
        )
        self.assertGreater(
            SIDECAR_UPLOAD_GRACE_SECONDS,
            SIDECAR_POLL_SECONDS + SIDECAR_UPLOAD_MAX_SECONDS,
        )

    def test_only_while_the_sidecar_can_upload_or_has_reported(self):
        just_now = self.NOW - timedelta(seconds=30)
        slow_upload = self.NOW - timedelta(
            seconds=SIDECAR_POLL_SECONDS + SIDECAR_UPLOAD_MAX_SECONDS
        )
        long_ago = self.NOW - timedelta(
            seconds=SIDECAR_UPLOAD_GRACE_SECONDS + 1
        )
        running_sidecar = [
            self._status("sidecar-container", terminated=False),
            self._status("submission", terminated=True),
        ]
        cases = {
            "running sidecar, just finished": (
                running_sidecar,
                just_now,
                True,
            ),
            "running sidecar, upload still within its retries": (
                running_sidecar,
                slow_upload,
                True,
            ),
            "running sidecar, grace expired": (
                running_sidecar,
                long_ago,
                False,
            ),
            "running sidecar, no finish time": (running_sidecar, None, False),
            "sidecar startup still within its time limit": (
                [
                    self._status(
                        "sidecar-container",
                        terminated=False,
                        started_at=long_ago - timedelta(minutes=1),
                    ),
                    self._status("submission", terminated=True),
                ],
                long_ago,
                True,
            ),
            "sidecar startup ended long ago": (
                [
                    self._status(
                        "sidecar-container",
                        terminated=False,
                        started_at=long_ago
                        - timedelta(seconds=SIDECAR_STARTUP_TIMEOUT_SECONDS),
                    ),
                    self._status("submission", terminated=True),
                ],
                long_ago,
                False,
            ),
            "sidecar running, start time unknown": (
                [
                    self._status(
                        "sidecar-container", terminated=False, started_at=None
                    ),
                    self._status("submission", terminated=True),
                ],
                long_ago,
                True,
            ),
            "sidecar exited cleanly long ago": (
                [
                    self._status("sidecar-container", terminated=True),
                    self._status("submission", terminated=True),
                ],
                long_ago,
                True,
            ),
            "sidecar's upload failed": (
                [
                    self._status(
                        "sidecar-container", terminated=True, exit_code=1
                    ),
                    self._status("submission", terminated=True),
                ],
                just_now,
                False,
            ),
            "no sidecar": (
                [
                    self._status("agent", terminated=True),
                    self._status("environment", terminated=False),
                ],
                just_now,
                False,
            ),
        }
        for name, (statuses, finished_at, expected) in cases.items():
            with self.subTest(name):
                self.assertIs(
                    sidecar_decides_outcome(
                        statuses,
                        finished_at,
                        SIDECAR_STARTUP_TIMEOUT_SECONDS,
                        now=self.NOW,
                    ),
                    expected,
                )

    def test_an_older_jobs_running_sidecar_decides_the_outcome(self):
        """Without a startup timeout the sidecar may still be installing."""
        long_ago = self.NOW - timedelta(days=1)
        statuses = [
            self._status(
                "sidecar-container", terminated=False, started_at=long_ago
            ),
            self._status("submission", terminated=True),
        ]

        self.assertIs(
            sidecar_decides_outcome(statuses, long_ago, None, now=self.NOW),
            True,
        )


class TestGetSidecarStartupTimeout(unittest.TestCase):
    @staticmethod
    def _pod(annotations):
        return client.V1Pod(
            metadata=client.V1ObjectMeta(name="pod", annotations=annotations)
        )

    def test_reads_the_timeout_the_pod_was_created_with(self):
        pod = self._pod({SIDECAR_STARTUP_TIMEOUT_ANNOTATION: "600"})

        self.assertEqual(get_sidecar_startup_timeout(pod), 600)

    def test_none_for_a_pod_without_a_readable_timeout(self):
        for annotations in (
            None,
            {},
            {"other": "1"},
            {SIDECAR_STARTUP_TIMEOUT_ANNOTATION: "soon"},
        ):
            with self.subTest(annotations=annotations):
                self.assertIsNone(
                    get_sidecar_startup_timeout(self._pod(annotations))
                )
        self.assertIsNone(get_sidecar_startup_timeout(client.V1Pod()))


class TestMainQueuedSubmission(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_main_queued_submission_updates_status(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
        mock_get_pods_from_job,
    ):
        # Setup
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": False,
            "is_static_dataset_code_upload": False,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_evalai_instance.get_aws_eks_cluster_details.return_value = {
            "name": "test-cluster",
            "cluster_endpoint": "https://cluster-endpoint",
        }
        mock_evalai_instance.get_challenge_phase_by_pk.return_value = {
            "disable_logs": False
        }
        mock_evalai_instance.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 1,
                "challenge_pk": 1,
                "phase_pk": 1,
            },
            "receipt_handle": "abc",
        }
        mock_evalai_instance.get_submission_by_pk.return_value = {
            "status": "queued",
            "job_name": ["job-123"],
        }
        mock_killer_instance = mock_killer.return_value
        mock_killer_instance.kill_now = True

        mock_container_status = MagicMock()
        mock_pod_status = MagicMock()
        mock_pod_status.container_statuses = [mock_container_status]
        mock_pod_item = MagicMock()
        mock_pod_item.status = mock_pod_status
        # A worker that ran before a restart made this Job with a 7200
        # second limit. This worker read 100 from the challenge at startup.
        mock_pod_item.spec = client.V1PodSpec(
            containers=[
                client.V1Container(
                    name="environment",
                    env=[
                        client.V1EnvVar(
                            name="SUBMISSION_TIME_LIMIT", value="7200"
                        )
                    ],
                )
            ]
        )
        mock_pods_list = MagicMock()
        mock_pods_list.items = [mock_pod_item]
        mock_get_pods_from_job.return_value = mock_pods_list

        main()

        # The running report carries the limit the Job was made with.
        mock_evalai_instance.update_submission_status.assert_called_once_with(
            {
                "submission_status": "running",
                "submission": 1,
                "job_name": "job-123",
                "submission_time_limit": 7200,
            },
            1,
        )


class TestJobStatusUpdate(unittest.TestCase):
    @staticmethod
    def pod(*containers, init_containers=None):
        return client.V1Pod(
            spec=client.V1PodSpec(
                containers=list(containers), init_containers=init_containers
            )
        )

    @staticmethod
    def container(name, **env):
        return client.V1Container(
            name=name,
            env=[client.V1EnvVar(name=k, value=v) for k, v in env.items()],
        )

    def test_reports_the_jobs_time_limit(self):
        self.assertEqual(
            get_job_status_update(7, "queued", "job-7", 3600),
            {
                "submission_status": "queued",
                "submission": 7,
                "job_name": "job-7",
                "submission_time_limit": 3600,
            },
        )

    def test_leaves_out_an_unknown_time_limit(self):
        self.assertEqual(
            get_job_status_update(7, "running", "job-7", None),
            {
                "submission_status": "running",
                "submission": 7,
                "job_name": "job-7",
            },
        )

    def test_reads_the_time_limit_the_pod_was_created_with(self):
        pod = self.pod(
            self.container("agent", PYTHONUNBUFFERED="1"),
            self.container(
                "environment", SUBMISSION_TIME_LIMIT="7200", BODY="{}"
            ),
        )

        self.assertEqual(get_pod_time_limit(pod), 7200)

    def test_reads_it_from_a_sidecar_or_init_container_too(self):
        pod = self.pod(
            self.container("submission"),
            init_containers=[
                self.container("init", SUBMISSION_TIME_LIMIT="60")
            ],
        )

        self.assertEqual(get_pod_time_limit(pod), 60)

    def test_an_unreadable_pod_has_no_time_limit(self):
        for pod in (
            self.pod(self.container("environment")),
            self.pod(self.container("environment", SUBMISSION_TIME_LIMIT="x")),
            client.V1Pod(spec=None),
            None,
        ):
            with self.subTest(pod=pod):
                self.assertIsNone(get_pod_time_limit(pod))

    @patch("scripts.workers.code_upload_submission_worker.create_job")
    @patch("scripts.workers.code_upload_submission_worker.create_job_object")
    def test_the_queued_report_carries_the_messages_time_limit(
        self, mock_create_job_object, mock_create_job
    ):
        mock_create_job.return_value.metadata.name = "job-7"
        evalai = MagicMock()
        body = {
            "submission_pk": 7,
            "challenge_pk": 1,
            "is_static_dataset_code_upload_submission": False,
            "submission_meta": {"submission_time_limit": 3600},
        }

        process_submission_callback(
            MagicMock(), body, {"environment_image": "image"}, {}, evalai
        )

        evalai.update_submission_status.assert_called_once_with(
            {
                "submission_status": "queued",
                "submission": 7,
                "job_name": "job-7",
                "submission_time_limit": 3600,
            },
            1,
        )


class TestMainQueuedSubmissionWithoutPods(unittest.TestCase):
    """A Job can exist while its PodList is empty.

    This happens when the Job controller has not created the Pod yet, when
    activeDeadlineSeconds expired and Kubernetes deleted the active Pods, or
    when the node was removed and its Pods were garbage collected. A
    ``V1PodList`` defines neither ``__bool__`` nor ``__len__``, so it is truthy
    even with no items and an ``items[0]`` lookup raises IndexError.

    These tests build real ``V1PodList`` objects on purpose: a ``MagicMock``
    stand-in supports ``items[0]`` and would hide the failure entirely.
    """

    def _evalai_instance(self, mock_evalai):
        """Configure the mocked EvalAI interface for a queued submission.

        cpu_only_jobs is True so main() skips the GPU driver install, which
        reads a path that only exists inside the container.
        """
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": True,
            "is_static_dataset_code_upload": False,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_evalai_instance.get_aws_eks_cluster_details.return_value = {
            "name": "test-cluster",
            "cluster_endpoint": "https://cluster-endpoint",
        }
        mock_evalai_instance.get_challenge_phase_by_pk.return_value = {
            "disable_logs": False
        }
        mock_evalai_instance.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 1,
                "challenge_pk": 1,
                "phase_pk": 1,
            },
            "receipt_handle": "abc",
        }
        mock_evalai_instance.get_submission_by_pk.return_value = {
            "status": "queued",
            "job_name": ["job-123"],
        }
        return mock_evalai_instance

    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.install_gpu_drivers")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_main_queued_submission_with_empty_pod_list_does_not_crash(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
        mock_get_pods_from_job,
        mock_install_gpu_drivers,
        MockLogger,
    ):
        """A queued submission whose Job owns no Pod is left queued.

        This is the reported production crash: main() raised IndexError here
        and the worker process exited.
        """
        mock_evalai_instance = self._evalai_instance(mock_evalai)
        mock_killer.return_value.kill_now = True

        # A real V1PodList with no items: truthy, but items[0] raises.
        mock_get_pods_from_job.return_value = client.V1PodList(items=[])

        main()

        # The Pod does not exist yet, so the submission stays queued.
        mock_evalai_instance.update_submission_status.assert_not_called()
        # Asserting no exception was logged is what pins the items guard in
        # place. Without it the IndexError is merely caught by the enclosing
        # handler, which leaves update_submission_status uncalled too -- so
        # that assertion alone cannot tell a handled state from a crash.
        MockLogger.exception.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_queued_submission_error_is_handled_in_its_branch(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_evalai,
        mock_get_pods_from_job,
        MockLogger,
    ):
        """An error on a queued submission is handled where it happens.

        main() also catches anything process_next_message raises, so calling
        main() here would pass even without the queued branch's own handler.
        Calling process_next_message directly pins that handler in place: the
        error must be logged with the submission it belongs to and must not
        propagate.
        """
        evalai = self._evalai_instance(mock_evalai)
        mock_get_pods_from_job.side_effect = Exception("Kubernetes API down")

        process_next_message(
            evalai,
            evalai.get_challenge_by_queue_name.return_value,
            "test-cluster",
            "https://cluster-endpoint",
            {"submission_time_limit": 100},
            0,
        )

        MockLogger.exception.assert_called_once()
        self.assertIn(
            "Failed to update queued submission 1",
            MockLogger.exception.call_args[0][0],
        )

    def _process_queued(
        self,
        mock_evalai,
        job,
        pods_list,
        disable_logs=False,
        pods_list_on_second_read=None,
    ):
        """Run process_next_message on the queued submission.

        get_pods_from_job returns pods_list, and on a second read
        pods_list_on_second_read if given. Returns the EvalAI mock and the
        cleanup_submission mock; the patched logger is left on self.logger.
        """
        evalai = self._evalai_instance(mock_evalai)
        evalai.get_challenge_phase_by_pk.return_value = {
            "disable_logs": disable_logs
        }
        if pods_list_on_second_read is None:
            pods_list_on_second_read = pods_list
        module = "scripts.workers.code_upload_submission_worker"
        with patch(module + ".get_api_object") as mock_get_api_object, patch(
            module + ".get_core_v1_api_object"
        ), patch(
            module + ".get_pods_from_job",
            side_effect=[pods_list, pods_list_on_second_read],
        ), patch(module + ".read_job", return_value=job), patch(
            module + ".cleanup_submission"
        ) as mock_cleanup_submission, patch(module + ".logger") as mock_logger:
            process_next_message(
                evalai,
                evalai.get_challenge_by_queue_name.return_value,
                "test-cluster",
                "https://cluster-endpoint",
                {"submission_time_limit": 100},
                0,
            )
        self.api_instance = mock_get_api_object.return_value
        self.logger = mock_logger
        return evalai, mock_cleanup_submission

    @staticmethod
    def _job(*conditions, active=None):
        return client.V1Job(
            status=client.V1JobStatus(
                active=active, conditions=list(conditions) or None
            )
        )

    @staticmethod
    def _condition(condition_type, reason=None, message=None):
        return client.V1JobCondition(
            type=condition_type, status="True", reason=reason, message=message
        )

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_queued_submission_whose_job_failed_is_marked_failed(
        self, mock_evalai
    ):
        """A Job that failed before its Pod started will never run.

        Before, the queued branch only looked for a started Pod, so a Job that
        waited past its activeDeadlineSeconds (its Pod deleted, the Job marked
        Failed) left the submission queued and its message in the queue for
        good.
        """
        job = self._job(
            self._condition(
                "FailureTarget",
                "DeadlineExceeded",
                "Job was active longer than specified deadline",
            ),
            self._condition(
                "Failed",
                "DeadlineExceeded",
                "Job was active longer than specified deadline",
            ),
        )

        evalai, mock_cleanup_submission = self._process_queued(
            mock_evalai, job, client.V1PodList(items=[])
        )

        error = (
            "Submission Job failed before it started. DeadlineExceeded: "
            "Job was active longer than specified deadline"
        )
        mock_cleanup_submission.assert_called_once_with(
            self.api_instance,
            evalai,
            "job-123",
            1,
            1,
            1,
            error,
            error,
            evalai.get_message_from_sqs_queue.return_value,
            QUEUE_NAME,
            0,
        )
        evalai.update_submission_status.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_failed_queued_job_hides_the_reason_when_logs_are_disabled(
        self, mock_evalai
    ):
        job = self._job(self._condition("Failed", "DeadlineExceeded", "late"))

        _, mock_cleanup_submission = self._process_queued(
            mock_evalai, job, client.V1PodList(items=[]), disable_logs=True
        )

        mock_cleanup_submission.assert_called_once()
        args = mock_cleanup_submission.call_args[0]
        self.assertIsNone(args[6])
        self.assertIsNone(args[7])

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_failed_job_is_not_cleaned_up_when_the_pod_reread_fails(
        self, mock_evalai
    ):
        """An unreadable confirmation read must not fail the submission.

        get_pods_from_job returns [] when it cannot read the Job. A Pod may
        have run in the meantime, so cleaning up would delete the Job before
        its logs are collected. The submission stays queued for the next poll.
        """
        job = self._job(self._condition("Failed", "BackoffLimitExceeded"))

        evalai, mock_cleanup_submission = self._process_queued(
            mock_evalai,
            job,
            client.V1PodList(items=[]),
            pods_list_on_second_read=[],
        )

        mock_cleanup_submission.assert_not_called()
        evalai.update_submission_status.assert_not_called()
        self.logger.exception.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_job_read_failing_inside_the_pod_reread_keeps_it_queued(
        self, mock_evalai
    ):
        """The real get_pods_from_job and read_job, with the third read failing.

        The branch reads the Job three times: inside the first Pod read, to
        check for failure, and inside the second Pod read. When the last one
        raises, read_job returns None and get_pods_from_job returns [].
        """
        evalai = self._evalai_instance(mock_evalai)
        failed_job = self._job(
            self._condition("Failed", "BackoffLimitExceeded")
        )
        failed_job.metadata = client.V1ObjectMeta(
            labels={"controller-uid": "uid-1"}
        )
        module = "scripts.workers.code_upload_submission_worker"
        with patch(module + ".get_api_object") as mock_get_api_object, patch(
            module + ".get_core_v1_api_object"
        ) as mock_get_core_v1_api_object, patch(
            module + ".cleanup_submission"
        ) as mock_cleanup_submission, patch(
            module + ".logger"
        ) as mock_logger, patch(
            # No On-Demand Job of a refused move stands beside job-123.
            module + ".find_job",
            return_value=None,
        ):
            read_namespaced_job = (
                mock_get_api_object.return_value.read_namespaced_job
            )
            read_namespaced_job.side_effect = [
                failed_job,
                failed_job,
                ApiException(status=500, reason="Internal Server Error"),
            ]
            list_namespaced_pod = (
                mock_get_core_v1_api_object.return_value.list_namespaced_pod
            )
            list_namespaced_pod.return_value = client.V1PodList(items=[])

            process_next_message(
                evalai,
                evalai.get_challenge_by_queue_name.return_value,
                "test-cluster",
                "https://cluster-endpoint",
                {"submission_time_limit": 100},
                0,
            )

        self.assertEqual(read_namespaced_job.call_count, 3)
        list_namespaced_pod.assert_called_once()
        mock_cleanup_submission.assert_not_called()
        evalai.update_submission_status.assert_not_called()
        mock_logger.info.assert_any_call(
            "Could not re-read the Pods of failed Job job-123 for queued "
            "submission 1. Retrying on the next poll."
        )
        # The only exception logged is read_job's own report of the failure,
        # not the queued branch's handler.
        mock_logger.exception.assert_called_once()
        self.assertIn(
            "Exception while reading Job",
            mock_logger.exception.call_args[0][0],
        )

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_pod_that_failed_between_the_reads_goes_to_the_running_path(
        self, mock_evalai
    ):
        """A Pod can start and fail between the Pod read and the Job read.

        The Job is then Failed, but the Pod ran and its logs can still be read.
        The Pods are read again, and the submission is promoted to running so
        the running path collects the logs, instead of being failed as a Job
        that never started.
        """
        pending_pod = client.V1Pod(status=client.V1PodStatus(phase="Pending"))
        failed_pod = client.V1Pod(
            status=client.V1PodStatus(
                phase="Failed",
                container_statuses=[
                    client.V1ContainerStatus(
                        name="submission",
                        image="image",
                        image_id="image-id",
                        ready=False,
                        restart_count=0,
                    )
                ],
            )
        )
        job = self._job(self._condition("Failed", "BackoffLimitExceeded"))

        evalai, mock_cleanup_submission = self._process_queued(
            mock_evalai,
            job,
            client.V1PodList(items=[pending_pod]),
            pods_list_on_second_read=client.V1PodList(items=[failed_pod]),
        )

        mock_cleanup_submission.assert_not_called()
        evalai.update_submission_status.assert_called_once_with(
            {
                "submission_status": "running",
                "submission": 1,
                "job_name": "job-123",
            },
            1,
        )

    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    def test_queued_submission_keeps_waiting_while_its_job_has_not_failed(
        self, mock_evalai
    ):
        """A Job still waiting for a node, or still stopping, is left alone.

        FailureTarget means the Job controller has decided to fail the Job but
        its Pods are not gone yet; only Failed is final. A Job that cannot be
        read is not failed either: the next poll reads it again.

        No exception may be logged: the branch's handler would otherwise
        swallow an error here and leave both methods uncalled, which looks
        the same as waiting.
        """
        pending_pod = client.V1PodList(
            items=[client.V1Pod(status=client.V1PodStatus(phase="Pending"))]
        )
        cases = {
            "pending pod, active job": (self._job(active=1), pending_pod),
            "no pod yet, active job": (
                self._job(active=1),
                client.V1PodList(items=[]),
            ),
            "job still stopping": (
                self._job(self._condition("FailureTarget")),
                client.V1PodList(items=[]),
            ),
            "job could not be read": (None, []),
        }
        for name, (job, pods_list) in cases.items():
            with self.subTest(name):
                evalai, mock_cleanup_submission = self._process_queued(
                    mock_evalai, job, pods_list
                )

                mock_cleanup_submission.assert_not_called()
                evalai.update_submission_status.assert_not_called()
                self.logger.exception.assert_not_called()

    @patch("scripts.workers.code_upload_submission_worker.cleanup_submission")
    @patch("scripts.workers.code_upload_submission_worker.get_pods_from_job")
    @patch("scripts.workers.code_upload_submission_worker.logger")
    def test_update_failed_jobs_reports_empty_pod_list_clearly(
        self, MockLogger, mock_get_pods_from_job, mock_cleanup_submission
    ):
        """A running Job whose Pods are gone is dead and must be cleaned up.

        Before the fix this path raised IndexError, which the outer handler
        caught and logged as "Exception while reading Job list index out of
        range" -- the right outcome reached by accident, with a diagnostic that
        pointed at nothing.
        """
        mock_get_pods_from_job.return_value = client.V1PodList(items=[])
        api_instance = MagicMock()
        api_instance.read_namespaced_job.return_value = client.V1Job(
            status=client.V1JobStatus(
                conditions=[
                    client.V1JobCondition(
                        type="Failed",
                        status="True",
                        reason="DeadlineExceeded",
                    )
                ]
            )
        )

        update_failed_jobs_and_send_logs(
            api_instance,
            MagicMock(),
            MagicMock(),
            "test-job",
            1,
            1,
            1,
            "Test message",
            "test-queue",
            False,
            False,
        )

        MockLogger.info.assert_any_call(
            "No pods found for job test-job, submission 1. The job exists but "
            "its pods were deleted or never created. Marking submission failed."
        )
        mock_cleanup_submission.assert_called_once()


class TestHasStartedPod(unittest.TestCase):
    def test_true_only_when_a_pod_reports_container_statuses(self):
        started = client.V1Pod(
            status=client.V1PodStatus(container_statuses=[MagicMock()])
        )
        pending = client.V1Pod(status=client.V1PodStatus(phase="Pending"))
        cases = {
            "job could not be read": ([], False),
            "no pods": (client.V1PodList(items=[]), False),
            "pod without status": (
                client.V1PodList(items=[client.V1Pod(status=None)]),
                False,
            ),
            "pending pod": (client.V1PodList(items=[pending]), False),
            "started pod": (client.V1PodList(items=[started]), True),
            "started pod after a pending one": (
                client.V1PodList(items=[pending, started]),
                True,
            ),
        }
        for name, (pods_list, expected) in cases.items():
            with self.subTest(name):
                self.assertIs(has_started_pod(pods_list), expected)


class TestGetJobFailureReason(unittest.TestCase):
    def test_returns_the_reason_only_for_a_failed_job(self):
        def job(*conditions):
            return client.V1Job(
                status=client.V1JobStatus(conditions=list(conditions) or None)
            )

        def condition(condition_type, status="True"):
            return client.V1JobCondition(
                type=condition_type,
                status=status,
                reason="DeadlineExceeded",
                message="Job was active longer than specified deadline",
            )

        not_failed = {
            "no job": None,
            "no status": client.V1Job(status=None),
            "no conditions": job(),
            "complete": job(condition("Complete")),
            "still stopping": job(condition("FailureTarget")),
            "failed is false": job(condition("Failed", status="False")),
        }
        for name, value in not_failed.items():
            with self.subTest(name):
                self.assertIsNone(get_job_failure_reason(value))

        self.assertEqual(
            get_job_failure_reason(
                job(condition("FailureTarget"), condition("Failed"))
            ),
            "DeadlineExceeded: Job was active longer than specified deadline",
        )

        def failed(reason, message):
            return job(
                client.V1JobCondition(
                    type="Failed",
                    status="True",
                    reason=reason,
                    message=message,
                )
            )

        partial = {
            "reason only": (
                failed("BackoffLimitExceeded", None),
                "BackoffLimitExceeded",
            ),
            "message only": (failed(None, "Pod failed"), "Pod failed"),
            "neither": (failed(None, None), "Job failed"),
        }
        for name, (value, expected) in partial.items():
            with self.subTest(name):
                self.assertEqual(get_job_failure_reason(value), expected)


class TestMainJobDeleteBlock(unittest.TestCase):
    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.delete_job")
    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_main_job_delete_block(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
        mock_delete_job,
        MockLogger,
    ):
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": False,
            "is_static_dataset_code_upload": False,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_evalai_instance.get_aws_eks_cluster_details.return_value = {
            "name": "test-cluster",
            "cluster_endpoint": "https://cluster-endpoint",
        }

        mock_evalai_instance.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 1,
                "challenge_pk": 1,
                "phase_pk": 1,
            },
            "receipt_handle": "abc",
        }
        mock_evalai_instance.get_challenge_phase_by_pk.return_value = {
            "disable_logs": False
        }
        mock_evalai_instance.get_submission_by_pk.return_value = {
            "status": "finished",
            "job_name": ["job-123"],
        }
        mock_killer_instance = mock_killer.return_value
        mock_killer_instance.kill_now = True

        main()

        # Assert delete_job and message deletion were called. The first
        # delete looks for an On-Demand Job left by a refused move.
        self.assertEqual(
            [call.args for call in mock_delete_job.call_args_list],
            [
                (mock_get_api_object.return_value, "job-123-on-demand"),
                (mock_get_api_object.return_value, "job-123"),
            ],
        )
        mock_evalai_instance.delete_message_from_sqs_queue.assert_called_once_with(
            "abc"
        )

    @patch("scripts.workers.code_upload_submission_worker.logger")
    @patch("scripts.workers.code_upload_submission_worker.delete_job")
    @patch("scripts.workers.code_upload_submission_worker.GracefulKiller")
    @patch("scripts.workers.code_upload_submission_worker.EvalAI_Interface")
    @patch("scripts.workers.code_upload_submission_worker.get_api_client")
    @patch("scripts.workers.code_upload_submission_worker.get_api_object")
    @patch(
        "scripts.workers.code_upload_submission_worker.get_core_v1_api_object"
    )
    def test_main_job_delete_block_exception(
        self,
        mock_get_core_v1_api_object,
        mock_get_api_object,
        mock_get_api_client,
        mock_evalai,
        mock_killer,
        mock_delete_job,
        MockLogger,
    ):
        mock_evalai_instance = mock_evalai.return_value
        mock_evalai_instance.get_challenge_by_queue_name.return_value = {
            "title": "Test Challenge",
            "remote_evaluation": 0,
            "cpu_only_jobs": False,
            "is_static_dataset_code_upload": False,
            "id": 1,
            "submission_time_limit": 100,
        }
        mock_evalai_instance.get_aws_eks_cluster_details.return_value = {
            "name": "test-cluster",
            "cluster_endpoint": "https://cluster-endpoint",
        }

        mock_evalai_instance.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 1,
                "challenge_pk": 1,
                "phase_pk": 1,
            },
            "receipt_handle": "abc",
        }
        mock_evalai_instance.get_challenge_phase_by_pk.return_value = {
            "disable_logs": False
        }
        mock_evalai_instance.get_submission_by_pk.return_value = {
            "status": "finished",
            "job_name": ["job-123"],
        }
        mock_killer_instance = mock_killer.return_value
        mock_killer_instance.kill_now = True

        # The first delete, of an On-Demand Job a refused move may have
        # left, finds none; deleting the submission's own Job fails.
        mock_delete_job.side_effect = [None, Exception("Delete job failed")]

        main()

        MockLogger.exception.assert_any_call(
            "Failed to delete submission job: Delete job failed"
        )

        mock_evalai_instance.delete_message_from_sqs_queue.assert_called_with(
            "abc"
        )


class TestMainSurvivesMessageErrors(unittest.TestCase):
    """One failing message must not stop the worker."""

    MODULE = "scripts.workers.code_upload_submission_worker"

    def test_main_keeps_running_when_processing_a_message_fails(self):
        with patch(f"{self.MODULE}.EvalAI_Interface") as evalai_cls, patch(
            f"{self.MODULE}.GracefulKiller"
        ) as killer, patch(f"{self.MODULE}.get_api_client"), patch(
            f"{self.MODULE}.get_api_object"
        ), patch(f"{self.MODULE}.get_core_v1_api_object"), patch(
            f"{self.MODULE}.time.sleep"
        ):
            evalai = evalai_cls.return_value
            evalai.get_challenge_by_queue_name.return_value = {
                "title": "Test",
                "remote_evaluation": 0,
                "cpu_only_jobs": True,
                "is_static_dataset_code_upload": False,
                "id": 1,
                "submission_time_limit": 100,
            }
            evalai.get_aws_eks_cluster_details.return_value = {
                "name": "c",
                "cluster_endpoint": "https://e",
            }
            killer.return_value.kill_now = False
            calls = {"count": 0}

            def receive():
                calls["count"] += 1
                if calls["count"] == 1:
                    # For example the EvalAI API being unavailable.
                    raise Exception("EvalAI API unavailable")
                # Second poll succeeds; ask the loop to stop afterwards.
                killer.return_value.kill_now = True
                return {"body": None, "receipt_handle": None}

            evalai.get_message_from_sqs_queue.side_effect = receive
            main()
        self.assertEqual(calls["count"], 2)


class TestPodDisruptions(unittest.TestCase):
    """A Pod that Kubernetes ended is replaced, not counted as a failure.

    Spot capacity makes this routine: AWS reclaims the node, the Pod is
    evicted with a DisruptionTarget condition, and the Job runs the
    submission again on another node.
    """

    MODULE = "scripts.workers.code_upload_submission_worker"

    @staticmethod
    def _pod(name, *container_states, disrupted=False):
        statuses = [
            client.V1ContainerStatus(
                name=container_name,
                image="image",
                image_id="image-id",
                ready=False,
                restart_count=0,
                state=state,
            )
            for container_name, state in container_states
        ]
        conditions = None
        if disrupted:
            conditions = [
                client.V1PodCondition(
                    type="DisruptionTarget",
                    status="True",
                    reason="EvictionByEvictionAPI",
                )
            ]
        return client.V1Pod(
            metadata=client.V1ObjectMeta(name=name),
            status=client.V1PodStatus(
                container_statuses=statuses or None, conditions=conditions
            ),
        )

    @staticmethod
    def _terminated(exit_code=143):
        return client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(
                exit_code=exit_code,
                finished_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
        )

    @staticmethod
    def _running():
        return client.V1ContainerState(
            running=client.V1ContainerStateRunning(
                started_at=datetime.now(timezone.utc) - timedelta(minutes=5)
            )
        )

    @staticmethod
    def _job(failed_reason=None):
        conditions = None
        if failed_reason:
            conditions = [
                client.V1JobCondition(
                    type="Failed", status="True", reason=failed_reason
                )
            ]
        return client.V1Job(status=client.V1JobStatus(conditions=conditions))

    def _inspect(self, pods, job, disable_logs=False):
        api_instance = MagicMock()
        api_instance.read_namespaced_job.return_value = job
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.read_namespaced_pod_log.return_value.data = (
            b"Traceback"
        )
        with patch(
            self.MODULE + ".get_pods_from_job",
            return_value=client.V1PodList(items=pods),
        ), patch(self.MODULE + ".cleanup_submission") as mock_cleanup, patch(
            self.MODULE + ".logger"
        ) as mock_logger:
            update_failed_jobs_and_send_logs(
                api_instance,
                core_v1_api_instance,
                MagicMock(),
                "job-1",
                1,
                2,
                3,
                {},
                "queue",
                False,
                disable_logs,
            )
        mock_logger.exception.assert_not_called()
        return core_v1_api_instance, mock_cleanup

    @staticmethod
    def _sidecar_exited(exit_code=0):
        return client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(exit_code=exit_code)
        )

    def test_a_handoff_is_kept_when_the_job_fails_after_it(self):
        """The sidecar handed the predictions over, then the Pod was evicted
        and its replacement failed too."""
        pods = [
            self._pod(
                "pod-evicted",
                ("sidecar-container", self._sidecar_exited()),
                ("submission", self._terminated()),
                disrupted=True,
            )
        ]

        _, mock_cleanup = self._inspect(
            pods, self._job(failed_reason="BackoffLimitExceeded")
        )

        mock_cleanup.assert_not_called()

    def test_a_pod_disrupted_before_its_containers_started_is_counted(self):
        """A Pod that lost its node before reporting any container status
        still lets a failed Job end the submission."""
        pods = [self._pod("pod-evicted", disrupted=True)]

        _, mock_cleanup = self._inspect(
            pods, self._job(failed_reason="BackoffLimitExceeded")
        )
        mock_cleanup.assert_called_once()

        core_v1_api_instance, mock_cleanup = self._inspect(pods, self._job())
        mock_cleanup.assert_not_called()
        core_v1_api_instance.read_namespaced_pod_log.assert_not_called()

    def test_a_pod_still_waiting_for_a_node_does_not_read_the_job(self):
        pods = [self._pod("pod-pending")]
        api_instance = MagicMock()

        with patch(
            self.MODULE + ".get_pods_from_job",
            return_value=client.V1PodList(items=pods),
        ), patch(self.MODULE + ".cleanup_submission") as mock_cleanup, patch(
            self.MODULE + ".read_job"
        ) as mock_read_job:
            update_failed_jobs_and_send_logs(
                api_instance,
                MagicMock(),
                MagicMock(),
                "job-1",
                1,
                2,
                3,
                {},
                "queue",
                False,
                False,
            )

        mock_read_job.assert_not_called()
        mock_cleanup.assert_not_called()

    def test_with_logs_disabled_a_failed_job_fails_the_submission(self):
        pods = [
            self._pod(
                "pod-evicted",
                ("submission", self._terminated()),
                disrupted=True,
            )
        ]

        core_v1_api_instance, mock_cleanup = self._inspect(
            pods,
            self._job(failed_reason="BackoffLimitExceeded"),
            disable_logs=True,
        )

        mock_cleanup.assert_called_once()
        # Logs stay suppressed.
        self.assertIsNone(mock_cleanup.call_args[0][6])
        self.assertIsNone(mock_cleanup.call_args[0][7])
        core_v1_api_instance.read_namespaced_pod_log.assert_not_called()

    def test_with_logs_disabled_a_live_job_or_a_handoff_is_left_alone(self):
        cases = {
            "job still running": (
                [self._pod("pod", ("submission", self._terminated()))],
                self._job(),
            ),
            "sidecar handed off": (
                [
                    self._pod(
                        "pod",
                        ("sidecar-container", self._sidecar_exited()),
                        ("submission", self._terminated(exit_code=1)),
                    )
                ],
                self._job(failed_reason="PodFailurePolicy"),
            ),
        }
        for name, (pods, job) in cases.items():
            with self.subTest(name):
                _, mock_cleanup = self._inspect(pods, job, disable_logs=True)

                mock_cleanup.assert_not_called()

    def test_sidecar_has_handed_off(self):
        def pods(*states):
            return client.V1PodList(
                items=[self._pod("pod", *states), client.V1Pod()]
            )

        self.assertTrue(
            sidecar_has_handed_off(
                pods(("sidecar-container", self._sidecar_exited(0)))
            )
        )
        self.assertFalse(
            sidecar_has_handed_off(
                pods(("sidecar-container", self._sidecar_exited(1)))
            )
        )
        self.assertFalse(
            sidecar_has_handed_off(
                pods(("submission", self._sidecar_exited(0)))
            )
        )
        self.assertFalse(sidecar_has_handed_off(pods()))
        self.assertFalse(sidecar_has_handed_off([]))

    def test_is_disrupted_pod(self):
        self.assertTrue(is_disrupted_pod(self._pod("pod", disrupted=True)))
        self.assertFalse(is_disrupted_pod(self._pod("pod")))
        self.assertFalse(is_disrupted_pod(client.V1Pod()))
        not_true = self._pod("pod", disrupted=True)
        not_true.status.conditions[0].status = "False"
        self.assertFalse(is_disrupted_pod(not_true))

    def test_policy_counts_disruptions_before_failing_on_exit_codes(self):
        """Rules match in order, and a disrupted Pod's containers also exit
        with an error, so the disruption rule must come first."""
        first, second = POD_FAILURE_POLICY["rules"]
        self.assertEqual(first["action"], "Count")
        self.assertEqual(
            first["onPodConditions"],
            [{"type": "DisruptionTarget", "status": "True"}],
        )
        self.assertEqual(second["action"], "FailJob")
        self.assertEqual(
            second["onExitCodes"], {"operator": "NotIn", "values": [0]}
        )

    def test_job_body_carries_the_policy(self):
        api_instance = MagicMock()
        api_instance.api_client = client.ApiClient()
        job = client.V1Job(
            spec=client.V1JobSpec(
                backoff_limit=MAX_POD_DISRUPTIONS,
                template=client.V1PodTemplateSpec(),
            )
        )

        body = get_job_body(api_instance, job)

        self.assertEqual(body["spec"]["podFailurePolicy"], POD_FAILURE_POLICY)
        self.assertEqual(body["spec"]["backoffLimit"], MAX_POD_DISRUPTIONS)

    def test_a_disrupted_pod_does_not_fail_the_submission(self):
        pods = [
            self._pod(
                "pod-evicted",
                ("submission", self._terminated()),
                ("sidecar-container", self._terminated()),
                disrupted=True,
            )
        ]

        core_v1, mock_cleanup = self._inspect(pods, self._job())

        mock_cleanup.assert_not_called()
        core_v1.read_namespaced_pod_log.assert_not_called()

    def test_the_replacement_pod_is_watched_as_usual(self):
        evicted = self._pod(
            "pod-evicted", ("submission", self._terminated()), disrupted=True
        )

        with self.subTest("still running"):
            _, mock_cleanup = self._inspect(
                [evicted, self._pod("pod-2", ("submission", self._running()))],
                self._job(),
            )
            mock_cleanup.assert_not_called()

        with self.subTest("failed"):
            core_v1, mock_cleanup = self._inspect(
                [
                    evicted,
                    self._pod(
                        "pod-2", ("submission", self._terminated(exit_code=1))
                    ),
                ],
                self._job(),
            )
            mock_cleanup.assert_called_once()
            core_v1.read_namespaced_pod_log.assert_called_once()
            self.assertEqual(
                core_v1.read_namespaced_pod_log.call_args.kwargs["name"],
                "pod-2",
            )

    def test_fails_once_the_job_runs_out_of_disruptions(self):
        """A Pod the kubelet evicted stays listed after the Job fails."""
        pods = [
            self._pod(
                "pod-evicted",
                ("submission", self._terminated()),
                disrupted=True,
            )
        ]

        _, mock_cleanup = self._inspect(
            pods, self._job(failed_reason="BackoffLimitExceeded")
        )

        mock_cleanup.assert_called_once()

    def test_waits_for_the_replacement_when_the_job_has_no_pod(self):
        _, mock_cleanup = self._inspect([], self._job())

        mock_cleanup.assert_not_called()

    def test_a_job_with_no_pod_that_failed_fails_the_submission(self):
        _, mock_cleanup = self._inspect(
            [], self._job(failed_reason="DeadlineExceeded")
        )

        mock_cleanup.assert_called_once()


class TestAwaitingScoring(unittest.TestCase):
    """Once its predictions are accepted, a static submission is scoring's."""

    MODULE = "scripts.workers.code_upload_submission_worker"

    def test_is_awaiting_scoring(self):
        self.assertTrue(
            is_awaiting_scoring(
                {"is_static_dataset_code_upload": True},
                {"awaiting_scoring": True, "submission_input_file": None},
            )
        )
        self.assertFalse(
            is_awaiting_scoring(
                {"is_static_dataset_code_upload": True},
                {"awaiting_scoring": False, "submission_input_file": "old"},
            )
        )
        static = {"is_static_dataset_code_upload": True}
        handed_off = {
            "submission_input_file": "https://bucket/predictions.json"
        }

        self.assertTrue(is_awaiting_scoring(static, handed_off))
        self.assertFalse(
            is_awaiting_scoring(static, {"submission_input_file": None})
        )
        self.assertFalse(is_awaiting_scoring(static, {}))
        self.assertFalse(
            is_awaiting_scoring(
                {"is_static_dataset_code_upload": False}, handed_off
            )
        )

    def _process_running(self, challenge, submission_input_file):
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 1,
                "challenge_pk": 2,
                "phase_pk": 3,
                "is_static_dataset_code_upload_submission": True,
            },
            "receipt_handle": "abc",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        evalai.get_submission_by_pk.return_value = {
            "status": "running",
            "job_name": ["submission-1"],
            "submission_input_file": submission_input_file,
        }
        with patch(self.MODULE + ".get_api_object"), patch(
            self.MODULE + ".get_core_v1_api_object"
        ), patch(
            self.MODULE + ".update_failed_jobs_and_send_logs"
        ) as mock_update, patch(self.MODULE + ".logger"):
            process_next_message(
                evalai,
                challenge,
                "test-cluster",
                "https://cluster-endpoint",
                {"submission_time_limit": 100},
                0,
            )
        return mock_update

    def test_a_handed_off_submission_is_left_to_scoring(self):
        """Its Job may fail, or be gone, without failing the submission."""
        mock_update = self._process_running(
            {"is_static_dataset_code_upload": True},
            "https://bucket/predictions.json",
        )

        mock_update.assert_not_called()

    def test_other_running_submissions_are_still_watched(self):
        cases = {
            "static, nothing uploaded yet": (
                {"is_static_dataset_code_upload": True},
                None,
            ),
            "not static": ({"is_static_dataset_code_upload": False}, "file"),
        }
        for name, (challenge, submission_input_file) in cases.items():
            with self.subTest(name):
                mock_update = self._process_running(
                    challenge, submission_input_file
                )

                mock_update.assert_called_once()


WORKER_MODULE = "scripts.workers.code_upload_submission_worker"


@pytest.fixture(autouse=True)
def forget_jobs_left_by_moves():
    """The worker remembers, for its whole run, which Jobs left by moves it
    saw deleted. Each test starts as a new run."""
    jobs_left_by_moves_deleted.clear()
    yield
    jobs_left_by_moves_deleted.clear()


@pytest.fixture(autouse=True)
def no_on_demand_job_beside_by_default():
    """Tests that a Spot poll finds an On-Demand Job beside its Job patch
    find_job themselves; the rest pass mocked API clients that cannot be
    read as JSON."""
    with patch(WORKER_MODULE + ".find_job", return_value=None):
        yield


FALLBACK_NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
FALLBACK_CHALLENGE = {"id": 1, "on_demand_fallback": True}
# An On-Demand Job as find_job returns it: its Pods held until the move.
HELD_ON_DEMAND_JOB = {
    "metadata": {"name": "submission-42-on-demand"},
    "spec": {"template": {"spec": {"schedulingGates": [{"name": MOVE_GATE}]}}},
}
FALLBACK_MESSAGE = {
    "submission_pk": 42,
    "challenge_pk": 1,
    "phase_pk": 2,
    "submitted_image_uri": "image:tag",
    "is_static_dataset_code_upload_submission": True,
    "submission_meta": {"submission_time_limit": 3600},
}


def _fallback_job(created=None, failed_reason=None, active=None):
    conditions = None
    if failed_reason:
        conditions = [
            client.V1JobCondition(
                type="Failed", status="True", reason=failed_reason
            )
        ]
    return client.V1Job(
        metadata=client.V1ObjectMeta(
            name="submission-42",
            creation_timestamp=created or FALLBACK_NOW - timedelta(hours=2),
        ),
        status=client.V1JobStatus(conditions=conditions, active=active),
    )


def _fallback_pod(node_name=None, phase="Pending", created=None):
    return client.V1Pod(
        metadata=client.V1ObjectMeta(creation_timestamp=created),
        spec=client.V1PodSpec(containers=[], node_name=node_name),
        status=client.V1PodStatus(phase=phase),
    )


def _spot_node(ready=True, unschedulable=None):
    return client.V1Node(
        spec=client.V1NodeSpec(unschedulable=unschedulable),
        status=client.V1NodeStatus(
            conditions=[
                client.V1NodeCondition(
                    type="Ready", status="True" if ready else "False"
                )
            ]
        ),
    )


def _avoided_nodegroups(job):
    """Return a Job's required node affinity as (key, operator, values)."""
    affinity = job.spec.template.spec.affinity
    if affinity is None:
        return []
    terms = affinity.node_affinity.required_during_scheduling_ignored_during_execution.node_selector_terms
    return [
        (requirement.key, requirement.operator, requirement.values)
        for term in terms
        for requirement in term.match_expressions
    ]


class TestOnDemandFallbackJobs(unittest.TestCase):
    """Every Job keeps off a challenge's On-Demand fallback nodegroup, but a
    moved submission's Job, which is pinned to On-Demand under its own
    name."""

    def test_job_keeps_off_the_fallback_while_it_exists(self):
        """Ready or not: it is scaled only for moved submissions."""
        for challenge in (
            {
                "cpu_only_jobs": False,
                "fallback_nodegroup_name": "ng-on-demand",
            },
            {
                "cpu_only_jobs": False,
                "fallback_nodegroup_name": "ng-on-demand",
                "on_demand_fallback": True,
            },
        ):
            with self.subTest(challenge=challenge):
                job = create_static_code_upload_submission_job_object(
                    FALLBACK_MESSAGE, challenge
                )
                self.assertEqual(job.metadata.name, "submission-42")
                self.assertIsNone(job.spec.template.spec.node_selector)
                self.assertEqual(
                    _avoided_nodegroups(job),
                    [(NODEGROUP_LABEL, "NotIn", ["ng-on-demand"])],
                )

    def test_on_demand_job_may_run_on_the_fallback(self):
        job = create_static_code_upload_submission_job_object(
            FALLBACK_MESSAGE,
            {
                "cpu_only_jobs": False,
                "fallback_nodegroup_name": "ng-on-demand",
            },
            "ON_DEMAND",
        )
        self.assertEqual(_avoided_nodegroups(job), [])

    def test_on_demand_job_has_its_own_name_and_nodes(self):
        job = create_static_code_upload_submission_job_object(
            FALLBACK_MESSAGE, {"cpu_only_jobs": False}, "ON_DEMAND"
        )
        self.assertEqual(job.metadata.name, "submission-42-on-demand")
        self.assertEqual(
            job.spec.template.spec.node_selector,
            {CAPACITY_TYPE_LABEL: "ON_DEMAND"},
        )

    def test_job_without_a_fallback_runs_anywhere(self):
        job = create_static_code_upload_submission_job_object(
            FALLBACK_MESSAGE, {"cpu_only_jobs": False}
        )
        self.assertEqual(job.metadata.name, "submission-42")
        self.assertIsNone(job.spec.template.spec.node_selector)
        self.assertIsNone(job.spec.template.spec.affinity)

    def test_environment_job_is_pinned_too(self):
        job = create_job_object(
            FALLBACK_MESSAGE,
            "environment:image",
            {"cpu_only_jobs": True, "job_cpu_cores": "1", "job_memory": "1Gi"},
            "ON_DEMAND",
        )
        self.assertEqual(job.metadata.name, "submission-42-on-demand")
        self.assertEqual(
            job.spec.template.spec.node_selector,
            {CAPACITY_TYPE_LABEL: "ON_DEMAND"},
        )

    def test_only_spot_jobs_of_a_fallback_challenge_can_move(self):
        self.assertTrue(is_spot_job(FALLBACK_CHALLENGE, "submission-42"))
        self.assertFalse(
            is_spot_job(FALLBACK_CHALLENGE, "submission-42-on-demand")
        )
        self.assertFalse(is_spot_job({"id": 1}, "submission-42"))
        self.assertFalse(is_spot_job(FALLBACK_CHALLENGE, None))


class TestOnDemandMoveReason(unittest.TestCase):
    """When a Spot Job moves to On-Demand, and when it waits its turn."""

    def _reason(
        self,
        job,
        pods=(),
        nodes=(),
        watch=None,
        challenge=FALLBACK_CHALLENGE,
        job_name="submission-42",
        list_error=None,
        wait_seconds=30 * 60,
    ):
        core_v1_api_instance = MagicMock()
        if list_error is not None:
            core_v1_api_instance.list_node.side_effect = list_error
        else:
            core_v1_api_instance.list_node.return_value = client.V1NodeList(
                items=list(nodes)
            )
        self.watch = watch or SpotCapacityWatch()
        with patch(
            WORKER_MODULE + ".read_job", return_value=job
        ) as self.read_job, patch(
            WORKER_MODULE + ".get_pods_from_job",
            return_value=client.V1PodList(items=list(pods)),
        ), patch(WORKER_MODULE + ".spot_capacity_watch", self.watch), patch(
            WORKER_MODULE + ".SPOT_CAPACITY_WAIT_SECONDS", wait_seconds
        ):
            return get_on_demand_move_reason(
                MagicMock(),
                core_v1_api_instance,
                challenge,
                job_name,
                now=FALLBACK_NOW,
            )

    @staticmethod
    def _watch(unavailable_for):
        watch = SpotCapacityWatch()
        watch.unavailable_since = FALLBACK_NOW - unavailable_for
        return watch

    def test_challenge_without_fallback_never_moves(self):
        reason = self._reason(
            _fallback_job(failed_reason="BackoffLimitExceeded"),
            challenge={"id": 1},
        )
        self.assertIsNone(reason)
        self.read_job.assert_not_called()

    def test_on_demand_job_never_moves_again(self):
        reason = self._reason(
            _fallback_job(failed_reason="BackoffLimitExceeded"),
            job_name="submission-42-on-demand",
        )
        self.assertIsNone(reason)

    def test_job_that_used_up_its_disruptions_moves(self):
        reason = self._reason(
            _fallback_job(failed_reason="BackoffLimitExceeded")
        )
        self.assertIn("3 times", reason)

    def test_job_that_failed_for_another_reason_stays(self):
        for failed_reason in ("PodFailurePolicy", "DeadlineExceeded"):
            with self.subTest(failed_reason=failed_reason):
                self.assertIsNone(
                    self._reason(
                        _fallback_job(failed_reason=failed_reason),
                        pods=[_fallback_pod()],
                        watch=self._watch(timedelta(hours=3)),
                    )
                )

    def test_job_waiting_while_a_spot_node_is_up_waits_its_turn(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            nodes=[_spot_node()],
            watch=self._watch(timedelta(hours=3)),
        )
        self.assertIsNone(reason)
        self.assertIsNone(self.watch.unavailable_since)

    def test_job_moves_after_waiting_with_no_spot_node(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(minutes=31)),
        )
        self.assertIn("31 minutes", reason)

    def test_job_moves_at_once_when_the_spot_quota_refuses_nodes(self):
        reason = self._reason(
            _fallback_job(created=FALLBACK_NOW - timedelta(minutes=1)),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(minutes=1)),
            challenge=dict(
                FALLBACK_CHALLENGE,
                spot_quota_exceeded="MaxSpotInstanceCountExceeded - Max spot "
                "instance count exceeded.",
            ),
        )
        self.assertEqual(
            reason,
            "no Spot node can start: the AWS account's Spot vCPU quota is "
            "too small",
        )

    def test_a_quota_refusal_does_not_move_a_job_while_a_spot_node_is_up(
        self,
    ):
        # The quota was raised since EvalAI last looked: the node is up.
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            nodes=[_spot_node()],
            challenge=dict(FALLBACK_CHALLENGE, spot_quota_exceeded="refused"),
        )
        self.assertIsNone(reason)

    def test_job_does_not_move_before_the_wait_is_over(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(minutes=29)),
        )
        self.assertIsNone(reason)

    def test_wait_counts_from_the_jobs_creation(self):
        """No Spot node for hours says nothing about a Job made just now."""
        reason = self._reason(
            _fallback_job(created=FALLBACK_NOW - timedelta(minutes=10)),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(hours=3)),
        )
        self.assertIsNone(reason)

    def test_wait_counts_from_the_replacement_pods_creation(self):
        """A Job that ran on Spot and lost its node starts a new wait: the
        time it ran, when no Job waited to check for Spot nodes, does not
        count."""
        reason = self._reason(
            _fallback_job(),
            pods=[
                _fallback_pod(
                    node_name="gone",
                    phase="Failed",
                    created=FALLBACK_NOW - timedelta(hours=2),
                ),
                _fallback_pod(created=FALLBACK_NOW - timedelta(minutes=5)),
            ],
            watch=self._watch(timedelta(hours=2)),
        )
        self.assertIsNone(reason)

    def test_replacement_pod_moves_once_it_has_waited(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod(created=FALLBACK_NOW - timedelta(minutes=40))],
            watch=self._watch(timedelta(hours=2)),
        )
        self.assertIn("40 minutes", reason)

    def test_wait_follows_the_configured_threshold(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(minutes=31)),
            wait_seconds=60 * 60,
        )
        self.assertIsNone(reason)

    def test_first_check_without_a_spot_node_starts_the_wait(self):
        reason = self._reason(_fallback_job(), pods=[_fallback_pod()])
        self.assertIsNone(reason)
        self.assertEqual(self.watch.unavailable_since, FALLBACK_NOW)

    def test_unready_or_cordoned_spot_nodes_do_not_count(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            nodes=[_spot_node(ready=False), _spot_node(unschedulable=True)],
            watch=self._watch(timedelta(minutes=31)),
        )
        self.assertIsNotNone(reason)

    def test_job_on_a_node_stays(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod(node_name="node-1", phase="Running")],
            watch=self._watch(timedelta(hours=3)),
        )
        self.assertIsNone(reason)

    def test_job_stays_when_nodes_cannot_be_listed(self):
        reason = self._reason(
            _fallback_job(),
            pods=[_fallback_pod()],
            watch=self._watch(timedelta(hours=3)),
            list_error=ApiException(status=403),
        )
        self.assertIsNone(reason)


class TestOnDemandFallbackHelpers(unittest.TestCase):
    def test_used_up_disruptions_needs_backoff_limit_exceeded(self):
        self.assertTrue(
            has_used_up_disruptions(
                _fallback_job(failed_reason="BackoffLimitExceeded")
            )
        )
        self.assertFalse(
            has_used_up_disruptions(
                _fallback_job(failed_reason="PodFailurePolicy")
            )
        )
        self.assertFalse(has_used_up_disruptions(_fallback_job()))
        self.assertFalse(has_used_up_disruptions(None))

    def test_waiting_for_node(self):
        def pods(*items):
            return client.V1PodList(items=list(items))

        self.assertFalse(is_waiting_for_node(pods()))
        self.assertFalse(is_waiting_for_node([]))
        self.assertTrue(is_waiting_for_node(pods(_fallback_pod())))
        # A Pod that Kubernetes ended, beside its unplaced replacement.
        self.assertTrue(
            is_waiting_for_node(
                pods(
                    _fallback_pod(node_name="gone", phase="Failed"),
                    _fallback_pod(),
                )
            )
        )
        self.assertFalse(
            is_waiting_for_node(
                pods(_fallback_pod(node_name="gone", phase="Failed"))
            )
        )
        self.assertFalse(
            is_waiting_for_node(
                pods(_fallback_pod(), _fallback_pod(node_name="node-1"))
            )
        )

    def test_node_wait_start_is_the_newest_live_pods_creation(self):
        earlier = FALLBACK_NOW - timedelta(hours=1)
        later = FALLBACK_NOW - timedelta(minutes=5)
        self.assertEqual(
            get_node_wait_start(
                client.V1PodList(
                    items=[
                        _fallback_pod(
                            node_name="gone", phase="Failed", created=later
                        ),
                        _fallback_pod(created=earlier),
                    ]
                )
            ),
            earlier,
        )
        self.assertIsNone(get_node_wait_start(client.V1PodList(items=[])))
        self.assertIsNone(get_node_wait_start([]))
        self.assertIsNone(
            get_node_wait_start(client.V1PodList(items=[_fallback_pod()]))
        )

    def test_ready_for_jobs(self):
        self.assertTrue(is_ready_for_jobs(_spot_node()))
        self.assertFalse(is_ready_for_jobs(_spot_node(ready=False)))
        self.assertFalse(is_ready_for_jobs(_spot_node(unschedulable=True)))

    def test_watch_lists_only_spot_nodes(self):
        core_v1_api_instance = MagicMock()
        core_v1_api_instance.list_node.return_value = client.V1NodeList(
            items=[]
        )
        SpotCapacityWatch().get_unavailable_since(
            core_v1_api_instance, FALLBACK_NOW
        )
        self.assertEqual(
            core_v1_api_instance.list_node.call_args.kwargs["label_selector"],
            "{}=SPOT".format(CAPACITY_TYPE_LABEL),
        )


class TestMoveToOnDemand(unittest.TestCase):
    """The On-Demand Job is made and reported before the Spot Job goes, so
    a failed step leaves the submission where it was."""

    def _move(
        self,
        create_error=None,
        existing_job=None,
        report_error=None,
        delete_error=None,
        deleted=None,
        core_v1_api_instance=None,
    ):
        api_instance = MagicMock()
        evalai = MagicMock()
        if report_error is not None:
            evalai.update_submission_status.side_effect = report_error
        steps = MagicMock()
        with patch(
            WORKER_MODULE + ".create_job", side_effect=create_error
        ) as mock_create_job, patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_error
        ) as mock_delete_job, patch(
            WORKER_MODULE + ".find_job", return_value=existing_job
        ), patch(WORKER_MODULE + ".release_moved_job") as self.release, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted",
            set() if deleted is None else deleted,
        ) as self.deleted:
            steps.attach_mock(mock_create_job, "create_job")
            steps.attach_mock(mock_delete_job, "delete_job")
            steps.attach_mock(evalai.update_submission_status, "report")
            steps.attach_mock(self.release, "release")
            self.api_instance = api_instance
            self.steps = steps
            self.evalai = evalai
            self.create_job = mock_create_job
            self.delete_job = mock_delete_job
            return move_to_on_demand(
                api_instance,
                evalai,
                FALLBACK_CHALLENGE,
                {"environment_image": None},
                dict(FALLBACK_MESSAGE),
                "submission-42",
                "a reason",
                core_v1_api_instance,
            )

    def test_creates_reports_then_deletes_the_spot_job(self):
        self.assertTrue(self._move())

        names = [step[0] for step in self.steps.mock_calls]
        self.assertEqual(names, ["create_job", "report", "delete_job"])
        job = self.steps.create_job.call_args[0][1]
        self.assertEqual(job.metadata.name, "submission-42-on-demand")
        self.assertEqual(
            job.spec.template.spec.node_selector,
            {CAPACITY_TYPE_LABEL: "ON_DEMAND"},
        )
        self.evalai.update_submission_status.assert_called_once_with(
            {
                "submission_status": "queued",
                "submission": 42,
                "job_name": "submission-42-on-demand",
                "submission_time_limit": 3600,
            },
            1,
        )
        self.delete_job.assert_called_once_with(
            self.api_instance, "submission-42"
        )

    def test_a_move_is_logged_as_a_warning(self):
        with patch(WORKER_MODULE + ".logger") as mock_logger:
            self.assertTrue(self._move())

        warnings = [
            call.args[0] for call in mock_logger.warning.call_args_list
        ]
        self.assertIn(
            "Moved submission 42 from Spot Job submission-42 to On-Demand "
            "Job submission-42-on-demand: a reason.",
            warnings,
        )

    def test_reuses_an_on_demand_job_left_by_an_earlier_attempt(self):
        moved = self._move(
            create_error=ApiException(status=409),
            existing_job=dict(HELD_ON_DEMAND_JOB, status={"active": 1}),
        )
        self.assertTrue(moved)
        self.evalai.update_submission_status.assert_called_once()
        # Its own limit cannot be read: this worker's is reported.
        report = self.evalai.update_submission_status.call_args.args[0]
        self.assertEqual(report["submission_time_limit"], 3600)
        self.delete_job.assert_called_once_with(
            self.api_instance, "submission-42"
        )

    def test_a_reused_job_reports_the_limit_it_was_made_with(self):
        """An earlier attempt, by a worker started with another limit, made
        it: EvalAI records the deadline from the Job's own limit."""
        job = {
            "metadata": HELD_ON_DEMAND_JOB["metadata"],
            "spec": {
                "template": {
                    "spec": {
                        "schedulingGates": [{"name": MOVE_GATE}],
                        "containers": [
                            {
                                "name": "submission",
                                "env": [
                                    {
                                        "name": "SUBMISSION_TIME_LIMIT",
                                        "value": "7200",
                                    }
                                ],
                            }
                        ],
                    }
                }
            },
            "status": {"active": 1},
        }
        self.assertTrue(
            self._move(create_error=ApiException(status=409), existing_job=job)
        )
        report = self.evalai.update_submission_status.call_args.args[0]
        self.assertEqual(report["submission_time_limit"], 7200)

    def test_deletes_a_finished_on_demand_job_in_the_way(self):
        for status in (
            {
                "conditions": [
                    {
                        "type": "Failed",
                        "status": "True",
                        "reason": "DeadlineExceeded",
                    }
                ]
            },
            {"succeeded": 1},
        ):
            with self.subTest(status=status):
                moved = self._move(
                    create_error=ApiException(status=409),
                    existing_job=dict(HELD_ON_DEMAND_JOB, status=status),
                )
                self.assertFalse(moved)
                self.evalai.update_submission_status.assert_not_called()
                self.delete_job.assert_called_once_with(
                    self.api_instance, "submission-42-on-demand"
                )

    def test_never_records_a_move_to_an_unheld_job(self):
        """A worker from before the hold made it, and a Spot poll that read
        the submission on Spot deletes such a Job, which would leave a move
        recorded to it with no Job. So the move deletes it, records
        nothing, and the next poll makes a held one."""
        moved = self._move(
            create_error=ApiException(status=409),
            existing_job={
                "metadata": {"name": "submission-42-on-demand"},
                "spec": {"template": {"spec": {"containers": []}}},
                "status": {"active": 1},
            },
        )
        self.assertFalse(moved)
        self.evalai.update_submission_status.assert_not_called()
        self.release.assert_not_called()
        self.delete_job.assert_called_once_with(
            self.api_instance, "submission-42-on-demand"
        )

    def test_a_job_gone_since_the_conflict_raises(self):
        """The next poll moves the submission again."""
        with self.assertRaises(ApiException):
            self._move(create_error=ApiException(status=409))
        self.evalai.update_submission_status.assert_not_called()

    def test_create_error_leaves_the_spot_job(self):
        with self.assertRaises(ApiException):
            self._move(create_error=ApiException(status=500))
        self.evalai.update_submission_status.assert_not_called()
        self.delete_job.assert_not_called()

    def test_spot_job_that_cannot_be_deleted_is_logged(self):
        """The move is already recorded, so it must not look like it failed,
        and the next poll deletes the Spot Job again."""
        with patch(WORKER_MODULE + ".logger") as mock_logger:
            self.assertTrue(self._move(delete_error=ApiException(status=500)))
        errors = [call.args[0] for call in mock_logger.error.call_args_list]
        self.assertIn("could not be deleted and may still run", errors[0])
        self.assertIn("Trying to delete it again", errors[1])
        self.assertEqual(self.deleted, set())

    def test_deleted_spot_job_is_not_deleted_again(self):
        self.assertTrue(self._move())
        self.assertEqual(self.deleted, {"submission-42-on-demand"})

    def test_report_error_leaves_the_spot_job(self):
        with self.assertRaises(RuntimeError):
            self._move(report_error=RuntimeError("EvalAI down"))
        self.delete_job.assert_not_called()

    @staticmethod
    def _http_error(status_code):
        response = Response()
        response.status_code = status_code
        return HTTPError(response=response)

    def test_a_refused_move_leaves_its_job_held(self):
        """The submission moved on, as when a host reran it, or another
        worker has just moved it to this very Job. Held, the Job cannot run
        unless that move is recorded, and goes once the submission ends."""
        self.assertFalse(self._move(report_error=self._http_error(409)))
        self.delete_job.assert_not_called()
        self.assertEqual(self.deleted, set())

    def test_the_on_demand_job_is_created_held(self):
        self._move()
        ((_, job), kwargs) = self.create_job.call_args
        self.assertEqual(job.metadata.name, "submission-42-on-demand")
        self.assertEqual(kwargs["gates"], [MOVE_GATE])

    def test_a_recorded_move_releases_its_job_then_deletes_the_spot_job(self):
        self.assertTrue(self._move(core_v1_api_instance="core"))
        self.assertEqual(
            [name for name, _, _ in self.steps.mock_calls],
            ["create_job", "report", "release", "delete_job"],
        )
        self.release.assert_called_once_with("core", "submission-42-on-demand")

    def test_a_refused_move_releases_nothing(self):
        self._move(
            report_error=self._http_error(409), core_v1_api_instance="core"
        )
        self.release.assert_not_called()

    def test_other_report_errors_are_retried(self):
        with self.assertRaises(HTTPError):
            self._move(report_error=self._http_error(500))
        self.delete_job.assert_not_called()


class TestProcessNextMessageMovesToOnDemand(unittest.TestCase):
    def _process(self, status, reason=None, move_error=None, may_move=True):
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": {"submission_pk": 42, "challenge_pk": 1, "phase_pk": 2},
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        evalai.get_submission_by_pk.return_value = {
            "status": status,
            "job_name": ["submission-42"],
        }
        with patch(WORKER_MODULE + ".get_api_object"), patch(
            WORKER_MODULE + ".get_core_v1_api_object"
        ), patch(
            WORKER_MODULE + ".get_on_demand_move_reason", return_value=reason
        ), patch(
            WORKER_MODULE + ".may_release_moved_jobs", return_value=may_move
        ) as self.may_move, patch(
            WORKER_MODULE + ".move_to_on_demand", side_effect=move_error
        ) as self.move, patch(
            WORKER_MODULE + ".update_failed_jobs_and_send_logs"
        ) as self.inspect, patch(
            WORKER_MODULE + ".get_pods_from_job"
        ) as self.get_pods, patch(WORKER_MODULE + ".logger") as self.logger:
            process_next_message(
                evalai,
                FALLBACK_CHALLENGE,
                "cluster",
                "https://endpoint",
                {"submission_time_limit": 3600},
                0,
            )
        return evalai

    def test_running_submission_moves_instead_of_failing(self):
        self._process("running", reason="Kubernetes ended its Pod 3 times")
        self.move.assert_called_once()
        self.inspect.assert_not_called()

    def test_running_submission_is_inspected_when_it_need_not_move(self):
        self._process("running")
        self.move.assert_not_called()
        self.inspect.assert_called_once()

    def test_failed_move_does_not_fail_the_submission(self):
        self._process(
            "running", reason="a reason", move_error=RuntimeError("boom")
        )
        self.inspect.assert_not_called()
        self.assertIn(
            "Failed to move submission 42 to On-Demand",
            self.logger.exception.call_args[0][0],
        )

    def test_queued_submission_moves_before_anything_else(self):
        evalai = self._process("queued", reason="a reason")
        self.move.assert_called_once()
        self.get_pods.assert_not_called()
        evalai.update_submission_status.assert_not_called()

    def test_no_move_without_leave_to_release_the_on_demand_job(self):
        """Its On-Demand Job would stay held and never run: the Spot Job is
        handled as on a challenge without the fallback."""
        for status, handled in (
            ("running", lambda: self.inspect),
            ("queued", lambda: self.get_pods),
        ):
            with self.subTest(status=status):
                self._process(status, reason="a reason", may_move=False)
                self.move.assert_not_called()
                handled().assert_called()
                self.assertIn(
                    "Not moving submission 42 to On-Demand, though a reason",
                    self.logger.error.call_args[0][0],
                )

    def test_leave_is_asked_only_for_a_move(self):
        self._process("running")
        self.may_move.assert_not_called()


class TestMayReleaseMovedJobs(unittest.TestCase):
    def test_asks_with_the_clusters_client(self):
        core = MagicMock()
        for allowed in (True, False):
            with self.subTest(allowed=allowed), patch(
                WORKER_MODULE + ".may_patch_pods", return_value=allowed
            ) as may_patch:
                self.assertIs(may_release_moved_jobs(core), allowed)
                may_patch.assert_called_once_with(core.api_client)

    def test_an_error_is_a_no(self):
        with patch(
            WORKER_MODULE + ".may_patch_pods",
            side_effect=ApiException(status=403),
        ), patch(WORKER_MODULE + ".logger") as logger:
            self.assertFalse(may_release_moved_jobs(MagicMock()))
        logger.error.assert_called_once()


class TestSupersededSpotJob(unittest.TestCase):
    """A Job a move left beside a submission's latest Job, the Spot Job it
    moved away from or the On-Demand Job of a refused move, is deleted on
    every poll until Kubernetes takes the delete, so it cannot run the
    submission a second time."""

    def _delete(
        self,
        job_name,
        delete_error=None,
        deleted=None,
        present=True,
        evalai=None,
    ):
        self.deleted = set() if deleted is None else deleted
        with patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_error
        ) as self.delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", self.deleted
        ), patch(
            WORKER_MODULE + ".find_job",
            return_value=HELD_ON_DEMAND_JOB if present else None,
        ) as self.has_job, patch(WORKER_MODULE + ".logger"):
            return delete_jobs_left_by_moves(
                "api", job_name, evalai, 42 if evalai else None
            )

    def test_a_poll_finding_no_on_demand_job_goes_on(self):
        self.assertTrue(
            self._delete("submission-42", present=False, evalai=MagicMock())
        )
        self.has_job.assert_called_once_with("api", "submission-42-on-demand")
        self.delete_job.assert_not_called()
        self.assertEqual(self.deleted, set())

    def test_an_on_demand_job_a_move_has_since_recorded_stays(self):
        """Another worker's move committed after this poll read the
        submission: the On-Demand Job now runs it, and this poll, which
        still sees the Spot Job, ends without acting."""
        evalai = MagicMock()
        evalai.get_submission_by_pk.return_value = {
            "job_name": ["submission-42", "submission-42-on-demand"]
        }
        self.assertFalse(self._delete("submission-42", evalai=evalai))
        evalai.get_submission_by_pk.assert_called_once_with(42)
        self.delete_job.assert_not_called()
        self.assertEqual(self.deleted, set())

    def test_a_poll_leaves_an_unrecorded_on_demand_job_held(self):
        """It may be a move another worker is still recording. Held, it
        cannot run the submission a second time."""
        evalai = MagicMock()
        evalai.get_submission_by_pk.return_value = {
            "job_name": ["submission-42"]
        }
        self.assertTrue(self._delete("submission-42", evalai=evalai))
        self.delete_job.assert_not_called()

    def test_an_ended_submission_deletes_its_on_demand_job(self):
        """Its poll passes no evalai: nothing can record a move any more."""
        self.assertTrue(self._delete("submission-42"))
        self.has_job.assert_not_called()
        self.delete_job.assert_called_once_with(
            "api", "submission-42-on-demand"
        )

    def test_deletes_the_spot_job_of_an_on_demand_job(self):
        self.assertTrue(self._delete("submission-42-on-demand"))
        self.delete_job.assert_called_once_with("api", "submission-42")
        self.assertEqual(self.deleted, {"submission-42-on-demand"})

    def test_a_spot_job_already_gone_counts_as_deleted(self):
        self.assertTrue(
            self._delete(
                "submission-42-on-demand", delete_error=ApiException(404)
            )
        )
        self.assertEqual(self.deleted, {"submission-42-on-demand"})

    def test_a_failed_delete_is_tried_again(self):
        self.assertFalse(
            self._delete(
                "submission-42-on-demand", delete_error=ApiException(500)
            )
        )
        self.assertEqual(self.deleted, set())
        self.assertTrue(self._delete("submission-42-on-demand"))
        self.delete_job.assert_called_once_with("api", "submission-42")

    def test_a_deleted_spot_job_is_left_alone(self):
        self.assertTrue(
            self._delete(
                "submission-42-on-demand",
                deleted={"submission-42-on-demand"},
            )
        )
        self.delete_job.assert_not_called()

    def test_a_spot_job_is_checked_for_an_on_demand_job_on_every_poll(self):
        """Another worker's move can make one after this worker last
        looked."""
        self.assertTrue(
            self._delete("submission-42", present=False, evalai=MagicMock())
        )
        self.has_job.assert_called_once_with("api", "submission-42-on-demand")
        self.delete_job.assert_not_called()
        self.assertEqual(self.deleted, set())
        evalai = MagicMock()
        evalai.get_submission_by_pk.return_value = {
            "job_name": ["submission-42", "submission-42-on-demand"]
        }
        self.assertFalse(
            self._delete("submission-42", deleted=self.deleted, evalai=evalai)
        )
        self.has_job.assert_called_once_with("api", "submission-42-on-demand")
        self.delete_job.assert_not_called()

    def test_no_job_is_left_alone(self):
        for job_name in (None, ""):
            with self.subTest(job_name=job_name):
                self.assertTrue(self._delete(job_name))
                self.delete_job.assert_not_called()

    def _process(self, status):
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": {"submission_pk": 42, "challenge_pk": 1, "phase_pk": 2},
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        evalai.get_submission_by_pk.return_value = {
            "status": status,
            "job_name": ["submission-42", "submission-42-on-demand"],
        }
        with patch(
            WORKER_MODULE + ".get_api_object", return_value="api"
        ), patch(WORKER_MODULE + ".get_core_v1_api_object"), patch(
            WORKER_MODULE + ".delete_job",
            side_effect=[ApiException(500), None, None],
        ) as delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", set()
        ), patch(
            WORKER_MODULE + ".get_on_demand_move_reason", return_value=None
        ), patch(WORKER_MODULE + ".update_failed_jobs_and_send_logs"), patch(
            WORKER_MODULE + ".get_pods_from_job",
            return_value=client.V1PodList(items=[_fallback_pod()]),
        ), patch(
            WORKER_MODULE + ".read_job", return_value=_fallback_job(active=1)
        ), patch(WORKER_MODULE + ".logger"):
            for _ in range(3):
                process_next_message(
                    evalai,
                    FALLBACK_CHALLENGE,
                    "cluster",
                    "https://endpoint",
                    {"submission_time_limit": 3600},
                    0,
                )
        return [
            call.args[1]
            for call in delete_job.call_args_list
            if call.args[1] == "submission-42"
        ]

    def test_queued_and_running_polls_retry_until_it_is_deleted(self):
        for status in ("queued", "running"):
            with self.subTest(status=status):
                self.assertEqual(
                    self._process(status), ["submission-42", "submission-42"]
                )

    def _process_once(
        self, submission, delete_side_effect=None, challenge=None
    ):
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 42,
                "challenge_pk": 1,
                "phase_pk": 2,
                "is_static_dataset_code_upload_submission": True,
            },
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        evalai.get_submission_by_pk.return_value = submission
        challenge = challenge or dict(
            FALLBACK_CHALLENGE, is_static_dataset_code_upload=True
        )
        with patch(
            WORKER_MODULE + ".get_api_object", return_value="api"
        ), patch(WORKER_MODULE + ".get_core_v1_api_object"), patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_side_effect
        ) as self.delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", set()
        ), patch(
            WORKER_MODULE + ".update_failed_jobs_and_send_logs"
        ) as self.inspect, patch(
            WORKER_MODULE + ".get_on_demand_move_reason", return_value=None
        ), patch(
            WORKER_MODULE + ".find_job", return_value=HELD_ON_DEMAND_JOB
        ), patch(WORKER_MODULE + ".logger"):
            process_next_message(
                evalai,
                challenge,
                "cluster",
                "https://endpoint",
                {"submission_time_limit": 3600},
                0,
            )
        return evalai

    def test_a_finished_submission_deletes_it_too(self):
        evalai = self._process_once(
            {
                "status": "finished",
                "job_name": ["submission-42", "submission-42-on-demand"],
            }
        )
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42", "submission-42-on-demand"],
        )
        evalai.delete_message_from_sqs_queue.assert_called_once_with("receipt")

    def test_a_finished_submission_keeps_its_message_until_it_is_deleted(
        self,
    ):
        evalai = self._process_once(
            {
                "status": "cancelled",
                "job_name": ["submission-42", "submission-42-on-demand"],
            },
            delete_side_effect=[ApiException(500), None],
        )
        # The On-Demand Job is still deleted.
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42", "submission-42-on-demand"],
        )
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_a_finished_submission_keeps_its_message_on_any_error(self):
        evalai = self._process_once(
            {
                "status": "failed",
                "job_name": ["submission-42", "submission-42-on-demand"],
            },
            delete_side_effect=ConnectionError("connection reset"),
        )
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_a_finished_submission_deletes_a_refused_on_demand_job(self):
        """EvalAI refused to record it, and deleting it failed then."""
        evalai = self._process_once(
            {"status": "cancelled", "job_name": ["submission-42"]},
            delete_side_effect=[ApiException(500), None, None, None],
        )
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42-on-demand", "submission-42"],
        )
        evalai.delete_message_from_sqs_queue.assert_not_called()

        # Retried by name, even once the challenge no longer moves
        # submissions to On-Demand.
        evalai = self._process_once(
            {"status": "cancelled", "job_name": ["submission-42"]},
            delete_side_effect=[None, None],
            challenge={"id": 1, "is_static_dataset_code_upload": True},
        )
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42-on-demand", "submission-42"],
        )
        evalai.delete_message_from_sqs_queue.assert_called_once_with("receipt")

    def test_a_refused_move_keeps_its_message_when_kubernetes_errs(self):
        """The latest Job does not tell whether a refused move left a Job,
        so an error that leaves the delete's outcome unknown keeps the
        message."""
        evalai = self._process_once(
            {"status": "cancelled", "job_name": ["submission-42"]},
            delete_side_effect=ConnectionError("connection reset"),
        )
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_a_finished_submission_looks_for_an_on_demand_job(self):
        """Another worker's refused move may have left one."""
        evalai = self._process_once(
            {"status": "cancelled", "job_name": ["submission-42"]}
        )
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42-on-demand", "submission-42"],
        )
        evalai.delete_message_from_sqs_queue.assert_called_once_with("receipt")

    def test_a_stale_running_poll_ends_after_another_workers_move(self):
        """An earlier poll found no On-Demand Job. This poll read the
        submission on its Spot Job, and another worker then moved it and
        deleted that Job. Inspecting the missing Spot Job would fail the
        submission now running On-Demand."""
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 42,
                "challenge_pk": 1,
                "phase_pk": 2,
                "is_static_dataset_code_upload_submission": True,
            },
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        on_spot = {"status": "running", "job_name": ["submission-42"]}
        moved = {
            "status": "running",
            "job_name": ["submission-42", "submission-42-on-demand"],
        }
        # The first poll reads the submission once; the second reads it,
        # then reads it again on finding the On-Demand Job.
        evalai.get_submission_by_pk.side_effect = [on_spot, on_spot, moved]
        with patch(
            WORKER_MODULE + ".get_api_object", return_value="api"
        ), patch(WORKER_MODULE + ".get_core_v1_api_object"), patch(
            WORKER_MODULE + ".delete_job"
        ) as mock_delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", RecentNames(100)
        ), patch(
            WORKER_MODULE + ".update_failed_jobs_and_send_logs"
        ) as inspect, patch(
            WORKER_MODULE + ".get_on_demand_move_reason", return_value=None
        ), patch(
            WORKER_MODULE + ".find_job", side_effect=[None, HELD_ON_DEMAND_JOB]
        ), patch(WORKER_MODULE + ".logger"):
            for _ in range(2):
                process_next_message(
                    evalai,
                    dict(
                        FALLBACK_CHALLENGE, is_static_dataset_code_upload=True
                    ),
                    "cluster",
                    "https://endpoint",
                    {"submission_time_limit": 3600},
                    0,
                )
        # Only the first poll inspected the Spot Job.
        self.assertEqual(inspect.call_count, 1)
        mock_delete_job.assert_not_called()
        evalai.update_submission_status.assert_not_called()

    def test_a_running_submission_is_not_inspected_until_it_is_deleted(
        self,
    ):
        """Inspecting the Job could finish with the submission's message."""
        evalai = self._process_once(
            {
                "status": "running",
                "job_name": ["submission-42", "submission-42-on-demand"],
            },
            delete_side_effect=ApiException(500),
        )
        self.inspect.assert_not_called()
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_a_submission_awaiting_scoring_deletes_it_too(self):
        self._process_once(
            {
                "status": "running",
                "job_name": ["submission-42", "submission-42-on-demand"],
                "submission_input_file": "predictions.json",
            }
        )
        self.delete_job.assert_called_once_with("api", "submission-42")
        self.inspect.assert_not_called()


class TestRecentNames(unittest.TestCase):
    def test_forgets_the_oldest_names_first(self):
        names = RecentNames(2)
        for name in ("a", "b", "c"):
            names.add(name)
        self.assertNotIn("a", names)
        self.assertIn("b", names)
        self.assertIn("c", names)
        names.add("b")
        names.add("d")
        self.assertIn("b", names)
        self.assertNotIn("c", names)
        names.discard("b")
        names.discard("missing")
        self.assertEqual(len(names), 1)


class TestRefusedMoveCleanupAcrossPolls(unittest.TestCase):
    """A refused move leaves its On-Demand Job held, whatever this worker
    remembers of the Spot Job. Once the submission has ended, its poll
    deletes that Job before acknowledging the message."""

    def test_the_ended_submissions_poll_deletes_it_before_acknowledging(self):
        cache = RecentNames(100)
        cache.add("submission-42")
        api_instance = MagicMock()
        evalai = MagicMock()
        response = Response()
        response.status_code = 409
        evalai.update_submission_status.side_effect = HTTPError(
            response=response
        )
        with patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", cache
        ), patch(WORKER_MODULE + ".create_job"), patch(
            WORKER_MODULE + ".delete_job"
        ) as mock_delete_job, patch(WORKER_MODULE + ".logger"):
            self.assertFalse(
                move_to_on_demand(
                    api_instance,
                    evalai,
                    FALLBACK_CHALLENGE,
                    {"environment_image": None},
                    dict(FALLBACK_MESSAGE),
                    "submission-42",
                    "a reason",
                )
            )
        mock_delete_job.assert_not_called()

        evalai.get_message_from_sqs_queue.return_value = {
            "body": {
                "submission_pk": 42,
                "challenge_pk": 1,
                "phase_pk": 2,
                "is_static_dataset_code_upload_submission": True,
            },
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {"disable_logs": False}
        evalai.get_submission_by_pk.return_value = {
            "status": "cancelled",
            "job_name": ["submission-42"],
        }
        steps = MagicMock()
        with patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", cache
        ), patch(
            WORKER_MODULE + ".get_api_object", return_value=api_instance
        ), patch(WORKER_MODULE + ".get_core_v1_api_object"), patch(
            WORKER_MODULE + ".find_job", return_value=HELD_ON_DEMAND_JOB
        ), patch(WORKER_MODULE + ".delete_job") as mock_delete_job, patch(
            WORKER_MODULE + ".logger"
        ):
            steps.attach_mock(mock_delete_job, "delete_job")
            steps.attach_mock(evalai.delete_message_from_sqs_queue, "ack")
            process_next_message(
                evalai,
                dict(FALLBACK_CHALLENGE, is_static_dataset_code_upload=True),
                "cluster",
                "https://endpoint",
                {"submission_time_limit": 3600},
                0,
            )
        self.assertEqual(
            steps.mock_calls,
            [
                mock.call.delete_job(api_instance, "submission-42-on-demand"),
                mock.call.delete_job(api_instance, "submission-42"),
                mock.call.ack("receipt"),
            ],
        )


class TestRefreshChallenge(unittest.TestCase):
    def test_returns_the_new_read(self):
        evalai = MagicMock()
        evalai.get_challenge_by_queue_name.return_value = FALLBACK_CHALLENGE
        self.assertEqual(
            refresh_challenge(evalai, {"id": 1}), FALLBACK_CHALLENGE
        )

    def test_keeps_the_old_copy_when_the_read_fails(self):
        evalai = MagicMock()
        evalai.get_challenge_by_queue_name.side_effect = RuntimeError("down")
        old = {"id": 1}
        with patch(WORKER_MODULE + ".logger"):
            self.assertIs(refresh_challenge(evalai, old), old)

    def test_keeps_the_old_copy_for_another_challenge(self):
        evalai = MagicMock()
        evalai.get_challenge_by_queue_name.return_value = {"id": 2}
        old = {"id": 1}
        with patch(WORKER_MODULE + ".logger"):
            self.assertIs(refresh_challenge(evalai, old), old)


class TestStaleFailureReport(unittest.TestCase):
    """EvalAI refuses the failure of a Job the submission no longer runs
    as: its message and Jobs then stay for the next poll."""

    def _cleanup(self, report_error=None, delete_error=None):
        api_instance = MagicMock()
        evalai = MagicMock()
        if report_error is not None:
            evalai.update_submission_data.side_effect = report_error
        with patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_error
        ) as mock_delete_job, patch(WORKER_MODULE + ".logger"):
            cleanup_submission(
                api_instance,
                evalai,
                "submission-42",
                42,
                1,
                2,
                "stderr",
                "env",
                {"receipt_handle": "receipt"},
                "queue",
                0,
            )
        self.delete_job = mock_delete_job
        return evalai

    @staticmethod
    def _http_error(status_code):
        response = Response()
        response.status_code = status_code
        return HTTPError(response=response)

    def test_the_failure_report_names_its_job(self):
        evalai = self._cleanup()
        data = evalai.update_submission_data.call_args.args[0]
        self.assertEqual(data["job_name"], "submission-42")
        self.assertEqual(data["job_failure"], "true")
        # The On-Demand Job a refused move left goes too: no move can be
        # recorded once the failure is.
        self.assertEqual(
            [call.args[1] for call in self.delete_job.call_args_list],
            ["submission-42-on-demand", "submission-42"],
        )
        evalai.delete_message_from_sqs_queue.assert_called_once_with("receipt")

    def test_the_message_stays_until_the_left_job_is_deleted(self):
        evalai = self._cleanup(delete_error=[ApiException(status=500), None])
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_a_refused_report_keeps_the_message_and_the_job(self):
        evalai = self._cleanup(report_error=self._http_error(409))
        self.delete_job.assert_not_called()
        evalai.delete_message_from_sqs_queue.assert_not_called()

    def test_other_report_errors_keep_them_too(self):
        evalai = self._cleanup(report_error=self._http_error(500))
        self.delete_job.assert_not_called()
        evalai.delete_message_from_sqs_queue.assert_not_called()


class TestMoveRacingAPoll(unittest.TestCase):
    """Worker B creates the On-Demand Job of a move, held, and has not yet
    recorded it. Worker A polls the Spot Job, finds that Job, and reads the
    submission still on Spot: it leaves the Job. B then records the move.
    The next poll of the moved submission releases the Job; nothing is
    created again."""

    def _poll(self, submission, has_job_results):
        evalai = MagicMock()
        evalai.get_message_from_sqs_queue.return_value = {
            "body": dict(FALLBACK_MESSAGE),
            "receipt_handle": "receipt",
        }
        evalai.get_challenge_phase_by_pk.return_value = {
            "disable_logs": False,
            "environment_image": None,
        }
        evalai.get_submission_by_pk.return_value = submission
        with patch(
            WORKER_MODULE + ".get_api_object", return_value="api"
        ), patch(
            WORKER_MODULE + ".get_core_v1_api_object", return_value="core"
        ), patch(
            WORKER_MODULE + ".find_job", side_effect=has_job_results
        ), patch(WORKER_MODULE + ".delete_job") as delete_job, patch(
            WORKER_MODULE + ".create_job"
        ) as create_job, patch(
            WORKER_MODULE + ".get_on_demand_move_reason", return_value=None
        ), patch(WORKER_MODULE + ".release_moved_job") as release, patch(
            WORKER_MODULE + ".update_failed_jobs_and_send_logs"
        ) as inspect, patch(
            WORKER_MODULE + ".get_pods_from_job", return_value=[]
        ), patch(WORKER_MODULE + ".read_job", return_value=None), patch(
            WORKER_MODULE + ".logger"
        ):
            process_next_message(
                evalai,
                dict(FALLBACK_CHALLENGE, is_static_dataset_code_upload=True),
                "cluster",
                "https://endpoint",
                {"submission_time_limit": 3600},
                0,
            )
        return delete_job, create_job, release, inspect

    def test_the_moves_job_is_left_then_released(self):
        # A's poll: the submission still reads as running on Spot.
        delete_job, create_job, release, inspect = self._poll(
            {"status": "running", "job_name": ["submission-42"]},
            [HELD_ON_DEMAND_JOB],
        )
        delete_job.assert_not_called()
        release.assert_not_called()
        inspect.assert_called_once()

        # B has recorded the move: the submission is queued on its
        # On-Demand Job, which the next poll releases.
        delete_job, create_job, release, inspect = self._poll(
            {
                "status": "queued",
                "job_name": ["submission-42", "submission-42-on-demand"],
            },
            [],
        )
        release.assert_called_once_with("core", "submission-42-on-demand")
        create_job.assert_not_called()

    def test_a_running_moved_submission_releases_a_replacement_pod(self):
        """A Pod that replaces one that lost its node comes held."""
        _, create_job, release, inspect = self._poll(
            {
                "status": "running",
                "job_name": ["submission-42", "submission-42-on-demand"],
            },
            [],
        )
        release.assert_called_once_with("core", "submission-42-on-demand")
        inspect.assert_called_once()
        create_job.assert_not_called()


def _moved_pod(gates, name="submission-42-on-demand-abcde"):
    spec = {"containers": []}
    if gates is not None:
        spec["schedulingGates"] = [{"name": gate} for gate in gates]
    return {
        "metadata": {"name": name, "resourceVersion": "9"},
        "spec": spec,
    }


class TestReleaseMovedJob(unittest.TestCase):
    def _release(self, pods, patch_error=None, list_error=None):
        self.core = MagicMock()
        if list_error is not None:
            self.core.list_namespaced_pod.side_effect = list_error
        else:
            self.core.list_namespaced_pod.return_value.data = json.dumps(
                {"items": pods}
            ).encode("utf-8")
        if patch_error is not None:
            self.core.patch_namespaced_pod.side_effect = patch_error
        with patch(WORKER_MODULE + ".logger") as self.logger:
            return release_moved_job(self.core, "submission-42-on-demand")

    def test_held_pods_of_the_job_are_released(self):
        self.assertTrue(
            self._release(
                [
                    _moved_pod([MOVE_GATE]),
                    _moved_pod(None, name="submission-42-on-demand-fghij"),
                ]
            )
        )
        list_call = self.core.list_namespaced_pod.call_args
        self.assertEqual(
            list_call.kwargs["label_selector"],
            "job-name=submission-42-on-demand",
        )
        self.assertEqual(
            list_call.kwargs["_request_timeout"], MOVE_REQUEST_TIMEOUT
        )
        self.assertFalse(list_call.kwargs["_preload_content"])
        self.core.patch_namespaced_pod.assert_called_once()
        patch_call = self.core.patch_namespaced_pod.call_args
        self.assertEqual(
            patch_call.args,
            (
                "submission-42-on-demand-abcde",
                "default",
                [
                    {
                        "op": "test",
                        "path": "/metadata/resourceVersion",
                        "value": "9",
                    },
                    {"op": "remove", "path": "/spec/schedulingGates"},
                ],
            ),
        )
        self.assertEqual(
            patch_call.kwargs["_request_timeout"], MOVE_REQUEST_TIMEOUT
        )

    def test_other_gates_are_kept(self):
        self._release([_moved_pod([MOVE_GATE, "example.com/other"])])
        ops = self.core.patch_namespaced_pod.call_args.args[2]
        self.assertEqual(
            ops[1],
            {
                "op": "replace",
                "path": "/spec/schedulingGates",
                "value": [{"name": "example.com/other"}],
            },
        )

    def test_pods_held_by_other_gates_only_are_left(self):
        self.assertTrue(self._release([_moved_pod(["example.com/other"])]))
        self.core.patch_namespaced_pod.assert_not_called()

    def test_a_pod_that_changed_or_went_is_left_to_the_next_poll(self):
        for status_code in (404, 409, 422):
            with self.subTest(status=status_code):
                self.assertFalse(
                    self._release(
                        [_moved_pod([MOVE_GATE])],
                        patch_error=ApiException(status=status_code),
                    )
                )
                self.logger.error.assert_not_called()

    def test_errors_are_logged_and_left_to_the_next_poll(self):
        self.assertFalse(
            self._release(
                [_moved_pod([MOVE_GATE])],
                patch_error=ApiException(status=500),
            )
        )
        self.logger.error.assert_called_once()
        self.assertFalse(
            self._release([], list_error=ConnectionError("timed out"))
        )
        self.logger.error.assert_called_once()


class TestHeldJobBody(unittest.TestCase):
    def test_gates_hold_the_jobs_pods(self):
        api_instance = MagicMock()
        api_instance.api_client = client.ApiClient()
        job = create_job_object(
            dict(FALLBACK_MESSAGE, submission_pk=42), "env:image", {}, None
        )
        with patch(WORKER_MODULE + ".logger"):
            create_job(api_instance, job, gates=[MOVE_GATE])
            create_job(api_instance, job)
        held, unheld = [
            call.kwargs["body"]["spec"]["template"]["spec"]
            for call in api_instance.create_namespaced_job.call_args_list
        ]
        self.assertEqual(held["schedulingGates"], [{"name": MOVE_GATE}])
        self.assertNotIn("schedulingGates", unheld)

    def test_a_job_held_in_line_keeps_its_other_gates(self):
        api_instance = MagicMock()
        api_instance.api_client = client.ApiClient()
        job = create_job_object(
            dict(FALLBACK_MESSAGE, submission_pk=42), "env:image", {}, None
        )
        body = get_job_body(api_instance, job, hold=True, gates=[MOVE_GATE])
        self.assertEqual(
            body["spec"]["template"]["spec"]["schedulingGates"],
            [{"name": MOVE_GATE}, {"name": SUBMISSION_ORDER_GATE}],
        )


class TestJobsFromOlderWorkers(unittest.TestCase):
    """An On-Demand Job made before MOVE_GATE can run beside the Spot Job,
    so a Spot poll deletes it, as it did then."""

    def _poll(self, left_job):
        evalai = MagicMock()
        evalai.get_submission_by_pk.return_value = {
            "job_name": ["submission-42"]
        }
        with patch(WORKER_MODULE + ".find_job", return_value=left_job), patch(
            WORKER_MODULE + ".delete_job"
        ) as delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", set()
        ), patch(WORKER_MODULE + ".logger"):
            result = delete_jobs_left_by_moves(
                "api", "submission-42", evalai, 42
            )
        return result, delete_job

    def test_an_unheld_on_demand_job_is_deleted(self):
        result, delete_job = self._poll(
            {"spec": {"template": {"spec": {"containers": []}}}}
        )
        self.assertTrue(result)
        delete_job.assert_called_once_with("api", "submission-42-on-demand")

    def test_a_held_one_is_left(self):
        result, delete_job = self._poll(HELD_ON_DEMAND_JOB)
        self.assertTrue(result)
        delete_job.assert_not_called()


class TestFindJob(unittest.TestCase):
    def test_reads_the_job_raw(self):
        api_instance = MagicMock()
        api_instance.read_namespaced_job.return_value.data = json.dumps(
            HELD_ON_DEMAND_JOB
        ).encode("utf-8")
        self.assertEqual(
            find_job_unpatched(api_instance, "submission-42-on-demand"),
            HELD_ON_DEMAND_JOB,
        )
        api_instance.read_namespaced_job.assert_called_once_with(
            "submission-42-on-demand", "default", _preload_content=False
        )

    def test_no_such_job(self):
        api_instance = MagicMock()
        api_instance.read_namespaced_job.side_effect = ApiException(status=404)
        self.assertIsNone(find_job_unpatched(api_instance, "x"))

    def test_other_errors_raise(self):
        api_instance = MagicMock()
        api_instance.read_namespaced_job.side_effect = ApiException(status=500)
        with self.assertRaises(ApiException):
            find_job_unpatched(api_instance, "x")

    def test_held_until_moved(self):
        self.assertTrue(is_held_until_moved(HELD_ON_DEMAND_JOB))
        for job in ({}, {"spec": {"template": {"spec": {}}}}):
            with self.subTest(job=job):
                self.assertFalse(is_held_until_moved(job))


class TestGetJobTimeLimit(unittest.TestCase):
    def _job(self, containers=None, init_containers=None):
        spec = {}
        if containers is not None:
            spec["containers"] = containers
        if init_containers is not None:
            spec["initContainers"] = init_containers
        return {"spec": {"template": {"spec": spec}}}

    def test_reads_the_limit_from_the_pod_template(self):
        env = [{"name": "SUBMISSION_TIME_LIMIT", "value": "5400"}]
        for job in (
            self._job(containers=[{"name": "a"}, {"name": "b", "env": env}]),
            self._job(
                containers=[{"name": "a"}], init_containers=[{"env": env}]
            ),
        ):
            with self.subTest(job=job):
                self.assertEqual(get_job_time_limit(job), 5400)

    def test_none_when_it_cannot_be_read(self):
        for job in (
            {},
            self._job(containers=[{"name": "a", "env": [{"name": "OTHER"}]}]),
            self._job(
                containers=[
                    {"env": [{"name": "SUBMISSION_TIME_LIMIT", "value": "x"}]}
                ]
            ),
        ):
            with self.subTest(job=job):
                self.assertIsNone(get_job_time_limit(job))


class TestHasEnded(unittest.TestCase):
    def test_has_ended(self):
        self.assertTrue(has_ended({"status": {"succeeded": 1}}))
        self.assertTrue(
            has_ended(
                {"metadata": {"deletionTimestamp": "2026-12-13T09:00:00Z"}}
            )
        )
        self.assertTrue(
            has_ended(
                {
                    "status": {
                        "conditions": [
                            {"type": "FailureTarget", "status": "True"}
                        ]
                    }
                }
            )
        )
        self.assertTrue(
            has_ended(
                {
                    "status": {
                        "conditions": [{"type": "Failed", "status": "True"}]
                    }
                }
            )
        )
        for job in (
            {},
            {"status": {"active": 1}},
            {
                "status": {
                    "conditions": [{"type": "Failed", "status": "False"}]
                }
            },
        ):
            with self.subTest(job=job):
                self.assertFalse(has_ended(job))


class TestDeletesBoundToTheJobRead(unittest.TestCase):
    """A Job read and found unheld is deleted only if it is still that Job:
    another worker may have deleted it and made a held one under the same
    name, and recorded a move to it, before the delete arrives."""

    UNHELD = {
        "metadata": {"name": "submission-42-on-demand", "uid": "uid-old"},
        "spec": {"template": {"spec": {"containers": []}}},
        "status": {"active": 1},
    }

    def test_delete_job_can_be_bound_to_a_uid(self):
        api_instance = MagicMock()
        with patch(WORKER_MODULE + ".logger"):
            delete_job(api_instance, "submission-42-on-demand", uid="uid-old")
        body = api_instance.delete_namespaced_job.call_args.kwargs["body"]
        self.assertEqual(
            body.preconditions, client.V1Preconditions(uid="uid-old")
        )

    def _spot_poll(self, delete_error=None):
        evalai = MagicMock()
        evalai.get_submission_by_pk.return_value = {
            "job_name": ["submission-42"]
        }
        with patch(
            WORKER_MODULE + ".find_job", return_value=self.UNHELD
        ), patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_error
        ) as self.delete_job, patch(
            WORKER_MODULE + ".jobs_left_by_moves_deleted", set()
        ), patch(WORKER_MODULE + ".logger"):
            return delete_jobs_left_by_moves(
                "api", "submission-42", evalai, 42
            )

    def test_a_spot_poll_deletes_only_the_unheld_job_it_read(self):
        self.assertTrue(self._spot_poll())
        self.delete_job.assert_called_once_with(
            "api", "submission-42-on-demand", uid="uid-old"
        )

    def test_a_spot_poll_leaves_a_job_made_since(self):
        """Kubernetes refuses the delete: the Job by that name is a new one,
        held, and its move may have been recorded."""
        self.assertTrue(self._spot_poll(delete_error=ApiException(status=409)))

    def _move(self, delete_error=None):
        evalai = MagicMock()
        with patch(
            WORKER_MODULE + ".create_job", side_effect=ApiException(status=409)
        ), patch(WORKER_MODULE + ".find_job", return_value=self.UNHELD), patch(
            WORKER_MODULE + ".delete_job", side_effect=delete_error
        ) as self.delete_job, patch(WORKER_MODULE + ".logger"):
            moved = move_to_on_demand(
                "api",
                evalai,
                FALLBACK_CHALLENGE,
                {"environment_image": None},
                dict(FALLBACK_MESSAGE),
                "submission-42",
                "a reason",
            )
        evalai.update_submission_status.assert_not_called()
        return moved

    def test_a_move_deletes_only_the_unheld_job_it_read(self):
        self.assertFalse(self._move())
        self.delete_job.assert_called_once_with(
            "api", "submission-42-on-demand", uid="uid-old"
        )

    def test_a_move_leaves_a_job_made_since(self):
        for status_code in (404, 409):
            with self.subTest(status=status_code):
                self.assertFalse(
                    self._move(delete_error=ApiException(status=status_code))
                )

    def test_other_delete_errors_raise(self):
        with self.assertRaises(ApiException):
            self._move(delete_error=ApiException(status=500))


class TestRefusedMoveOfAnEndedSubmission(unittest.TestCase):
    """A move refused because the submission ended, its message perhaps
    already acknowledged by another worker, deletes the Job it made. A Job
    another worker's recorded move uses stays, as does one beside a
    submission still on its Spot Job."""

    def _refused_move(self, reread, created_uid="uid-new"):
        evalai = MagicMock()
        response = Response()
        response.status_code = 409
        evalai.update_submission_status.side_effect = HTTPError(
            response=response
        )
        if isinstance(reread, Exception):
            evalai.get_submission_by_pk.side_effect = reread
        else:
            evalai.get_submission_by_pk.return_value = reread
        created = MagicMock()
        created.metadata.uid = created_uid
        with patch(WORKER_MODULE + ".create_job", return_value=created), patch(
            WORKER_MODULE + ".delete_job"
        ) as self.delete_job, patch(WORKER_MODULE + ".logger"):
            moved = move_to_on_demand(
                "api",
                evalai,
                FALLBACK_CHALLENGE,
                {"environment_image": None},
                dict(FALLBACK_MESSAGE),
                "submission-42",
                "a reason",
            )
        self.assertFalse(moved)
        evalai.get_submission_by_pk.assert_called_once_with(42)

    def test_an_ended_submissions_job_is_deleted(self):
        for status in (
            "cancelled",
            "finished",
            "failed",
            "partially_evaluated",
        ):
            with self.subTest(status=status):
                self._refused_move(
                    {"status": status, "job_name": ["submission-42"]}
                )
                self.delete_job.assert_called_once_with(
                    "api", "submission-42-on-demand", uid="uid-new"
                )

    def test_a_job_another_worker_moved_the_submission_to_stays(self):
        self._refused_move(
            {
                "status": "queued",
                "job_name": ["submission-42", "submission-42-on-demand"],
            }
        )
        self.delete_job.assert_not_called()

    def test_a_job_beside_a_submission_still_on_spot_stays_held(self):
        """As when the fallback was not ready: a later move reuses it."""
        self._refused_move(
            {"status": "running", "job_name": ["submission-42"]}
        )
        self.delete_job.assert_not_called()

    def test_without_the_jobs_uid_or_a_reread_it_stays(self):
        self._refused_move(
            {"status": "cancelled", "job_name": ["submission-42"]},
            created_uid=None,
        )
        self.delete_job.assert_not_called()
        self._refused_move(ConnectionError("EvalAI down"))
        self.delete_job.assert_not_called()

    def test_a_job_made_since_under_its_name_stays(self):
        """The delete carries the UID of the Job this move made."""
        evalai = MagicMock()
        response = Response()
        response.status_code = 409
        evalai.update_submission_status.side_effect = HTTPError(
            response=response
        )
        evalai.get_submission_by_pk.return_value = {
            "status": "cancelled",
            "job_name": ["submission-42"],
        }
        created = MagicMock()
        created.metadata.uid = "uid-new"
        with patch(WORKER_MODULE + ".create_job", return_value=created), patch(
            WORKER_MODULE + ".delete_job", side_effect=ApiException(status=409)
        ) as delete_job, patch(WORKER_MODULE + ".logger"):
            self.assertFalse(
                move_to_on_demand(
                    "api",
                    evalai,
                    FALLBACK_CHALLENGE,
                    {"environment_image": None},
                    dict(FALLBACK_MESSAGE),
                    "submission-42",
                    "a reason",
                )
            )
        delete_job.assert_called_once_with(
            "api", "submission-42-on-demand", uid="uid-new"
        )


class TestOnDemandJobTtl(unittest.TestCase):
    """Kubernetes deletes an On-Demand Job no poll comes back for, as the
    held Job of a refused move whose submission's message is gone."""

    def test_an_on_demand_job_is_deleted_after_it_ends(self):
        on_demand = get_job_object(
            42,
            client.V1JobSpec(template=client.V1PodTemplateSpec()),
            "ON_DEMAND",
        )
        self.assertEqual(
            on_demand.spec.ttl_seconds_after_finished,
            ON_DEMAND_JOB_TTL_SECONDS,
        )
        # Long after any worker is done with a Job that ended.
        self.assertGreaterEqual(ON_DEMAND_JOB_TTL_SECONDS, 24 * 60 * 60)

    def test_other_jobs_are_left_to_the_worker(self):
        job = get_job_object(
            42, client.V1JobSpec(template=client.V1PodTemplateSpec())
        )
        self.assertIsNone(job.spec.ttl_seconds_after_finished)


@pytest.fixture(autouse=True)
def forget_submission_order():
    """main() connects the worker's SubmissionOrder for its whole run. Each
    test starts as a new run."""
    submission_order.__init__(SUBMISSIONS_IN_ORDER)
    yield
    submission_order.__init__(SUBMISSIONS_IN_ORDER)


ORDER_NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
ORDER_STALL_SECONDS = 2 * 60 * 60


def _order_pod(
    job_name,
    held=False,
    node_name=None,
    phase="Pending",
    deleting=False,
    released_at=None,
    annotations=None,
    created="2026-12-13T02:00:00Z",
    gates=None,
    deadline=None,
):
    """A submission Pod as the raw pod list returns it."""
    metadata = {
        "name": job_name + "-abcde",
        "resourceVersion": "7",
        "creationTimestamp": created,
        "labels": {"app": "evaluation", "job-name": job_name},
        "ownerReferences": [{"kind": "Job", "name": job_name}],
    }
    if annotations is not None:
        metadata["annotations"] = dict(annotations)
    if released_at is not None:
        metadata.setdefault("annotations", {})[
            SUBMISSION_RELEASED_AT_ANNOTATION
        ] = released_at.isoformat()
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-13T08:59:00Z"
    spec = {"containers": []}
    if gates is not None:
        spec["schedulingGates"] = gates
    elif held:
        spec["schedulingGates"] = [{"name": SUBMISSION_ORDER_GATE}]
    if node_name:
        spec["nodeName"] = node_name
    if deadline is not None:
        spec["activeDeadlineSeconds"] = deadline
    return {"metadata": metadata, "spec": spec, "status": {"phase": phase}}


def _order_job(job_name, ended=None, deleting=False):
    """A submission Job as the raw Job list returns it."""
    metadata = {"name": job_name, "labels": {"app": "evaluation"}}
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-13T08:59:00Z"
    status = {}
    if ended:
        status["conditions"] = [{"type": ended, "status": "True"}]
    return {"metadata": metadata, "status": status}


def _listing(items):
    response = MagicMock()
    response.data = json.dumps({"items": items}).encode("utf-8")
    return response


def _core_listing(pods):
    core = MagicMock()
    core.list_namespaced_pod.return_value = _listing(pods)
    return core


def _batch_listing(jobs):
    batch = MagicMock()
    batch.list_namespaced_job.return_value = _listing(jobs)
    return batch


class TestSubmissionOrderHolds(unittest.TestCase):
    """New submissions' Jobs are created held, moved ones are not."""

    def _job(self):
        return create_job_object(
            dict(FALLBACK_MESSAGE, submission_pk=42), "env:image", {}, None
        )

    def _created_body(self, **kwargs):
        api_instance = MagicMock()
        api_instance.api_client = client.ApiClient()
        with patch(WORKER_MODULE + ".logger"):
            create_job(api_instance, self._job(), **kwargs)
        return api_instance.create_namespaced_job.call_args.kwargs["body"]

    def test_a_held_job_carries_the_order_gate(self):
        body = self._created_body(hold=True)
        self.assertEqual(
            body["spec"]["template"]["spec"]["schedulingGates"],
            [{"name": SUBMISSION_ORDER_GATE}],
        )
        self.assertEqual(body["spec"]["podFailurePolicy"], POD_FAILURE_POLICY)

    def test_a_job_is_not_held_by_default(self):
        body = self._created_body()
        self.assertNotIn("schedulingGates", body["spec"]["template"]["spec"])

    def _callback(self, holds):
        api_instance = MagicMock()
        evalai = MagicMock()
        with patch(WORKER_MODULE + ".create_job") as mock_create_job, patch(
            WORKER_MODULE + ".build_job_object"
        ), patch.object(
            submission_order, "holds_new_jobs", return_value=holds
        ):
            process_submission_callback(
                api_instance,
                dict(FALLBACK_MESSAGE),
                {"environment_image": "env:image"},
                {},
                evalai,
            )
        return mock_create_job.call_args.kwargs["hold"]

    def test_a_new_submission_is_held_once_the_worker_can_release_it(self):
        self.assertTrue(self._callback(holds=True))
        self.assertFalse(self._callback(holds=False))

    def test_a_move_to_on_demand_is_not_held(self):
        """It waits for the fallback nodegroup, not in this line."""
        submission_order.allowed = True
        with patch(WORKER_MODULE + ".create_job") as mock_create_job, patch(
            WORKER_MODULE + ".delete_job"
        ), patch(WORKER_MODULE + ".logger"):
            move_to_on_demand(
                MagicMock(),
                MagicMock(),
                FALLBACK_CHALLENGE,
                {"environment_image": None},
                dict(FALLBACK_MESSAGE),
                "submission-42",
                "a reason",
            )
        self.assertFalse(mock_create_job.call_args.kwargs.get("hold", False))


class TestReleaseHeldPods(unittest.TestCase):
    """The earliest held submission is released once no released one waits
    for a node."""

    def _release(
        self,
        pods,
        in_order=True,
        patch_error=None,
        jobs=None,
        between_pods_since=None,
        now=ORDER_NOW,
    ):
        self.core = _core_listing(pods)
        if patch_error is not None:
            self.core.patch_namespaced_pod.side_effect = patch_error
        self.batch = _batch_listing(jobs or [])
        self.between_pods_since = (
            {} if between_pods_since is None else between_pods_since
        )
        with patch(WORKER_MODULE + ".logger") as self.logger:
            return release_held_pods(
                self.core,
                self.batch,
                ORDER_STALL_SECONDS,
                in_order,
                now,
                self.between_pods_since,
            )

    def _patch_ops(self, index=0):
        args = self.core.patch_namespaced_pod.call_args_list[index].args
        return args[0], args[2]

    def test_the_earliest_submission_goes_first(self):
        """By submission, not by Pod: a Pod a node lost keeps its place."""
        released = self._release(
            [
                _order_pod("submission-592061", held=True),
                _order_pod(
                    "submission-592013",
                    held=True,
                    created="2026-12-13T08:00:00Z",
                ),
                _order_pod("submission-592049", node_name="node-1"),
            ]
        )
        self.assertEqual(released, ["submission-592013-abcde"])
        name, ops = self._patch_ops()
        self.assertEqual(name, "submission-592013-abcde")
        self.assertEqual(
            ops,
            [
                {
                    "op": "test",
                    "path": "/metadata/resourceVersion",
                    "value": "7",
                },
                {"op": "remove", "path": "/spec/schedulingGates"},
                {
                    "op": "add",
                    "path": "/metadata/annotations",
                    "value": {
                        SUBMISSION_RELEASED_AT_ANNOTATION: (
                            ORDER_NOW.isoformat()
                        )
                    },
                },
            ],
        )

    def test_every_call_is_bounded(self):
        self._release([_order_pod("submission-592013", held=True)])
        for call in (
            self.core.list_namespaced_pod.call_args,
            self.batch.list_namespaced_job.call_args,
            self.core.patch_namespaced_pod.call_args,
        ):
            self.assertEqual(
                call.kwargs["_request_timeout"],
                SUBMISSION_ORDER_REQUEST_TIMEOUT,
            )
            self.assertFalse(call.kwargs["_preload_content"])
        for call in (
            self.core.list_namespaced_pod.call_args,
            self.batch.list_namespaced_job.call_args,
        ):
            self.assertEqual(call.kwargs["label_selector"], "app=evaluation")

    def test_nothing_is_released_while_a_released_pod_waits(self):
        released = self._release(
            [
                _order_pod(
                    "submission-592040",
                    released_at=ORDER_NOW - timedelta(minutes=30),
                ),
                _order_pod("submission-592013", held=True),
            ]
        )
        self.assertEqual(released, [])
        self.core.patch_namespaced_pod.assert_not_called()
        # The Jobs are listed only to release a Pod.
        self.batch.list_namespaced_job.assert_not_called()

    def test_a_pod_from_before_the_holds_waits_ahead_of_them(self):
        released = self._release(
            [
                _order_pod(
                    "submission-592001", created="2026-12-12T00:00:00Z"
                ),
                _order_pod("submission-592013", held=True),
            ]
        )
        self.assertEqual(released, [])

    def test_a_released_pod_that_may_never_fit_stops_holding_the_line(self):
        released = self._release(
            [
                _order_pod(
                    "submission-592040",
                    released_at=ORDER_NOW
                    - timedelta(seconds=ORDER_STALL_SECONDS + 1),
                ),
                _order_pod("submission-592013", held=True),
            ]
        )
        self.assertEqual(released, ["submission-592013-abcde"])
        self.assertIn("may never fit", self.logger.warning.call_args[0][0])

    def test_a_released_pod_waits_as_long_as_its_own_deadline_allows(self):
        """Its Pod deadline comes from the time limit it was created with,
        which may differ from the one this worker started with."""
        deadline = ORDER_STALL_SECONDS * 2
        waited = timedelta(seconds=ORDER_STALL_SECONDS + 1)
        pods = [
            _order_pod(
                "submission-592040",
                released_at=ORDER_NOW - waited,
                deadline=deadline,
            ),
            _order_pod("submission-592013", held=True),
        ]
        self.assertEqual(self._release(pods), [])
        at_stall = ORDER_NOW + timedelta(seconds=deadline + 20 * 60) - waited
        # Its own deadline plus the margin, not the deadline alone.
        self.assertEqual(self._release(pods, now=at_stall), [])
        self.assertEqual(
            self._release(pods, now=at_stall + timedelta(seconds=1)),
            ["submission-592013-abcde"],
        )

    def test_pods_not_waiting_in_line_are_ignored(self):
        released = self._release(
            [
                _order_pod("submission-1", phase="Succeeded"),
                _order_pod("submission-2", phase="Failed"),
                _order_pod("submission-3", deleting=True),
                _order_pod("submission-4", node_name="node-1"),
                _order_pod("submission-5-on-demand"),
                _order_pod("evaluation-helper"),
                _order_pod("submission-592013", held=True),
            ]
        )
        self.assertEqual(released, ["submission-592013-abcde"])

    def test_nothing_to_release(self):
        self.assertEqual(self._release([]), [])
        self.assertEqual(
            self._release([_order_pod("submission-4", node_name="node-1")]),
            [],
        )

    def test_out_of_order_every_held_pod_is_released(self):
        released = self._release(
            [
                _order_pod("submission-592040", released_at=ORDER_NOW),
                _order_pod("submission-592013", held=True),
                _order_pod("submission-592061", held=True),
            ],
            in_order=False,
        )
        self.assertEqual(
            sorted(released),
            ["submission-592013-abcde", "submission-592061-abcde"],
        )

    def test_existing_annotations_and_other_gates_are_kept(self):
        self._release(
            [
                _order_pod(
                    "submission-592013",
                    gates=[
                        {"name": SUBMISSION_ORDER_GATE},
                        {"name": "example.com/other"},
                    ],
                    annotations={"kept": "yes"},
                )
            ]
        )
        _, ops = self._patch_ops()
        self.assertEqual(
            ops[1],
            {
                "op": "replace",
                "path": "/spec/schedulingGates",
                "value": [{"name": "example.com/other"}],
            },
        )
        self.assertEqual(
            ops[2],
            {
                "op": "add",
                "path": "/metadata/annotations/eval.ai~1released-at",
                "value": ORDER_NOW.isoformat(),
            },
        )

    def test_a_pod_that_changed_is_left_to_the_next_check(self):
        """As when another worker released it first, or another controller
        annotated it: the next check reads it again."""
        for status in (404, 409, 422):
            with self.subTest(status=status):
                released = self._release(
                    [_order_pod("submission-592013", held=True)],
                    patch_error=ApiException(status=status),
                )
                self.assertEqual(released, [])

    def test_other_patch_errors_raise(self):
        with self.assertRaises(ApiException):
            self._release(
                [_order_pod("submission-592013", held=True)],
                patch_error=ApiException(status=500),
            )

    def test_a_release_time_without_a_zone_is_utc(self):
        pod = _order_pod("submission-592040")
        pod["metadata"]["annotations"] = {
            SUBMISSION_RELEASED_AT_ANNOTATION: (
                ORDER_NOW - timedelta(seconds=ORDER_STALL_SECONDS + 1)
            )
            .replace(tzinfo=None)
            .isoformat()
        }
        released = self._release(
            [pod, _order_pod("submission-592013", held=True)]
        )
        self.assertEqual(released, ["submission-592013-abcde"])


class TestJobsBetweenPods(unittest.TestCase):
    """An earlier submission's Job whose Pod Kubernetes is replacing keeps
    its place: its new Pod comes held, and goes next."""

    def _release(self, jobs, now=ORDER_NOW, between_pods_since=None):
        self.between_pods_since = (
            {} if between_pods_since is None else between_pods_since
        )
        pods = [
            _order_pod("submission-592042", held=True),
            _order_pod("submission-592050", node_name="node-1"),
        ]
        core = _core_listing(pods)
        with patch(WORKER_MODULE + ".logger"):
            return release_held_pods(
                core,
                _batch_listing(jobs),
                ORDER_STALL_SECONDS,
                True,
                now,
                self.between_pods_since,
            )

    def test_an_earlier_job_between_pods_goes_first(self):
        released = self._release(
            [
                _order_job("submission-592041"),
                _order_job("submission-592042"),
                _order_job("submission-592050"),
            ]
        )
        self.assertEqual(released, [])
        self.assertEqual(
            self.between_pods_since, {"submission-592041": ORDER_NOW}
        )

    def test_it_keeps_its_place_only_for_a_while(self):
        """A Job that never gets a Pod does not hold the line for good."""
        since = {"submission-592041": ORDER_NOW}
        grace = timedelta(seconds=JOB_BETWEEN_PODS_GRACE_SECONDS)
        self.assertEqual(
            self._release(
                [_order_job("submission-592041")],
                now=ORDER_NOW + grace,
                between_pods_since=since,
            ),
            [],
        )
        self.assertEqual(
            self._release(
                [_order_job("submission-592041")],
                now=ORDER_NOW + grace + timedelta(seconds=1),
                between_pods_since=since,
            ),
            ["submission-592042-abcde"],
        )

    def test_later_ended_and_deleted_jobs_do_not_count(self):
        released = self._release(
            [
                _order_job("submission-592030", ended="Complete"),
                _order_job("submission-592031", ended="Failed"),
                _order_job("submission-592032", ended="FailureTarget"),
                _order_job("submission-592033", deleting=True),
                _order_job("submission-592040-on-demand"),
                _order_job("submission-592060"),
            ]
        )
        self.assertEqual(released, ["submission-592042-abcde"])
        # Only the later Job is between Pods.
        self.assertEqual(list(self.between_pods_since), ["submission-592060"])

    def test_a_pod_gone_between_the_reads_still_keeps_its_jobs_place(self):
        """Pod 41 was on a node when the Pods were first read, and gone by
        the time the Jobs were: the Pods are read again before deciding."""
        core = MagicMock()
        core.list_namespaced_pod.side_effect = [
            _listing(
                [
                    _order_pod("submission-592041", node_name="node-1"),
                    _order_pod("submission-592042", held=True),
                ]
            ),
            _listing([_order_pod("submission-592042", held=True)]),
        ]
        with patch(WORKER_MODULE + ".logger"):
            released = release_held_pods(
                core,
                _batch_listing([_order_job("submission-592041")]),
                ORDER_STALL_SECONDS,
                True,
                ORDER_NOW,
                {},
            )
        self.assertEqual(released, [])
        core.patch_namespaced_pod.assert_not_called()

    def test_a_pod_back_resets_the_grace_even_when_nothing_is_released(
        self,
    ):
        """A released Pod waits, so the Jobs are not read; Job 41 has its
        Pod again, and a later gap gets a grace period of its own."""
        since = {
            "submission-592041": ORDER_NOW - timedelta(hours=1),
            "submission-592030": ORDER_NOW - timedelta(hours=1),
        }
        core = _core_listing(
            [
                _order_pod("submission-592041", node_name="node-1"),
                _order_pod("submission-592040", released_at=ORDER_NOW),
                _order_pod("submission-592042", held=True),
            ]
        )
        batch = _batch_listing([])
        with patch(WORKER_MODULE + ".logger"):
            released = release_held_pods(
                core, batch, ORDER_STALL_SECONDS, True, ORDER_NOW, since
            )
        self.assertEqual(released, [])
        batch.list_namespaced_job.assert_not_called()
        self.assertEqual(list(since), ["submission-592030"])

    def test_a_job_that_has_its_pod_again_is_forgotten(self):
        since = {
            "submission-592041": ORDER_NOW,
            "submission-592050": ORDER_NOW,
        }
        self._release(
            [_order_job("submission-592050")], between_pods_since=since
        )
        self.assertEqual(since, {})


class TestReleaseHeldPodsWithTheClient(unittest.TestCase):
    """The pinned kubernetes client predates scheduling gates: Pods and
    Jobs are read raw, and the release goes out as a JSON patch."""

    def test_reads_raw_and_patches_with_a_json_patch(self):
        api_client = client.ApiClient()
        api_client.call_api = MagicMock(
            side_effect=[
                _listing([_order_pod("submission-592013", held=True)]),
                _listing([]),
                _listing([_order_pod("submission-592013", held=True)]),
                MagicMock(),
            ]
        )
        release_held_pods(
            client.CoreV1Api(api_client),
            client.BatchV1Api(api_client),
            ORDER_STALL_SECONDS,
            True,
            ORDER_NOW,
            {},
        )
        pods_call, jobs_call, pods_again_call, patch_call = (
            api_client.call_api.call_args_list
        )
        self.assertIn("/pods", pods_call.args[0])
        self.assertIn("/jobs", jobs_call.args[0])
        self.assertIn("/pods", pods_again_call.args[0])
        for call in (pods_call, jobs_call, pods_again_call):
            self.assertFalse(call.kwargs["_preload_content"])
        self.assertEqual(patch_call.args[1], "PATCH")
        # call_api(path, method, path_params, query_params, header_params)
        self.assertEqual(
            patch_call.args[4]["Content-Type"],
            "application/json-patch+json",
        )
        self.assertEqual(patch_call.kwargs["body"][0]["op"], "test")
        self.assertEqual(
            patch_call.kwargs["_request_timeout"],
            SUBMISSION_ORDER_REQUEST_TIMEOUT,
        )


class TestMayPatchPods(unittest.TestCase):
    def _review(self, allowed):
        with patch(WORKER_MODULE + ".client.AuthorizationV1Api") as api:
            create = api.return_value.create_self_subject_access_review
            create.return_value = client.V1SelfSubjectAccessReview(
                spec=client.V1SelfSubjectAccessReviewSpec(),
                status=client.V1SubjectAccessReviewStatus(allowed=allowed),
            )
            result = may_patch_pods("api client")
        api.assert_called_once_with("api client")
        review = create.call_args.args[0]
        attributes = review.spec.resource_attributes
        self.assertEqual(
            (attributes.namespace, attributes.verb, attributes.resource),
            ("default", "patch", "pods"),
        )
        self.assertEqual(
            create.call_args.kwargs["_request_timeout"],
            SUBMISSION_ORDER_REQUEST_TIMEOUT,
        )
        return result

    def test_allowed(self):
        self.assertTrue(self._review(True))

    def test_not_allowed(self):
        self.assertFalse(self._review(False))


class TestSubmissionOrder(unittest.TestCase):
    def _order(self, in_order=True):
        order = SubmissionOrder(in_order)
        self.make_api_client = MagicMock()
        order.connect(self.make_api_client, 3600)
        return order

    def _check(self, order, allowed=(True,), release_error=None, clock=None):
        """Run order.check() once per entry of clock (default once)."""
        clock = clock or [0]
        with patch(
            WORKER_MODULE + ".may_patch_pods", side_effect=list(allowed)
        ) as self.may_patch, patch(
            WORKER_MODULE + ".release_held_pods", side_effect=release_error
        ) as release, patch(
            WORKER_MODULE + ".time.monotonic", side_effect=clock
        ), patch(WORKER_MODULE + ".logger") as self.logger:
            for _ in clock:
                order.check(ORDER_NOW)
        return release

    def test_nothing_happens_before_main_connects_it(self):
        order = SubmissionOrder(True)
        with patch(WORKER_MODULE + ".release_held_pods") as release:
            order.check(ORDER_NOW)
        release.assert_not_called()
        self.assertFalse(order.holds_new_jobs())

    def test_new_jobs_are_held_once_the_worker_may_release_them(self):
        order = self._order()
        self.assertFalse(order.holds_new_jobs())
        release = self._check(order)
        self.assertTrue(order.holds_new_jobs())
        core, batch, stall_seconds, in_order, now, between = (
            release.call_args.args
        )
        self.assertIsInstance(core, client.CoreV1Api)
        self.assertIsInstance(batch, client.BatchV1Api)
        self.assertEqual(
            stall_seconds, get_active_deadline_seconds(3600) + 20 * 60
        )
        self.assertTrue(in_order)
        self.assertEqual(now, ORDER_NOW)
        self.assertIs(between, order.between_pods_since)

    def test_without_permission_nothing_is_held(self):
        order = self._order()
        release = self._check(order, allowed=(False,))
        release.assert_not_called()
        self.assertFalse(order.holds_new_jobs())
        self.assertIn(
            "cannot start submissions in order",
            self.logger.error.call_args[0][0],
        )

    def test_permission_is_asked_again_with_each_new_client(self):
        """Including after a denial: it may be granted later."""
        order = self._order()
        release = self._check(
            order,
            allowed=(False, True),
            clock=[0, 10, SUBMISSION_ORDER_CLIENT_SECONDS],
        )
        self.assertEqual(self.may_patch.call_count, 2)
        self.assertEqual(self.make_api_client.call_count, 2)
        self.assertEqual(release.call_count, 1)
        self.assertTrue(order.holds_new_jobs())

    def test_a_refused_call_stops_holding_until_permission_is_confirmed(self):
        for status_code in (401, 403):
            with self.subTest(status=status_code):
                order = self._order()
                self._check(
                    order,
                    allowed=(True,),
                    release_error=ApiException(status=status_code),
                )
                self.assertFalse(order.holds_new_jobs())
                self.assertIsNone(order.allowed)

    def test_turned_off_it_holds_nothing_and_releases_every_held_pod(self):
        order = self._order(in_order=False)
        release = self._check(order)
        self.assertFalse(order.holds_new_jobs())
        self.assertFalse(release.call_args.args[3])

    def test_errors_are_logged_and_a_new_client_made(self):
        order = self._order()
        self._check(
            order,
            # The new client asks for permission again.
            allowed=(True, True),
            release_error=[ApiException(status=500), []],
            clock=[0, 10],
        )
        self.assertEqual(self.make_api_client.call_count, 2)
        self.logger.exception.assert_called_once()
        # A server error says nothing about permission.
        self.assertTrue(order.holds_new_jobs())

    def test_a_failed_renewal_stops_holding_new_jobs(self):
        """The EKS token request fails: until Kubernetes confirms again that
        this worker may patch Pods, new Jobs are not held."""
        order = self._order()
        self.make_api_client.side_effect = [MagicMock(), RuntimeError("down")]
        self._check(order, clock=[0, SUBMISSION_ORDER_CLIENT_SECONDS])
        self.assertFalse(order.holds_new_jobs())
        self.assertIsNone(order.allowed)

    def test_a_failed_permission_check_is_tried_again(self):
        order = self._order()
        self._check(
            order, allowed=(ApiException(status=500), True), clock=[0, 10]
        )
        self.assertTrue(order.allowed)


class TestMainStartsSubmissionsInOrder(unittest.TestCase):
    def test_each_loop_releases_the_next_submission_before_a_message(self):
        with patch(WORKER_MODULE + ".EvalAI_Interface") as evalai_cls, patch(
            WORKER_MODULE + ".GracefulKiller"
        ) as killer, patch(WORKER_MODULE + ".get_api_client"), patch(
            WORKER_MODULE + ".get_core_v1_api_object"
        ), patch(WORKER_MODULE + ".time.sleep") as sleep, patch(
            WORKER_MODULE + ".process_next_message"
        ) as process, patch.object(
            submission_order, "check"
        ) as check, patch.object(
            submission_order, "connect", wraps=submission_order.connect
        ) as connect:
            evalai = evalai_cls.return_value
            evalai.get_challenge_by_queue_name.return_value = {
                "title": "Test",
                "remote_evaluation": 0,
                "cpu_only_jobs": True,
                "is_static_dataset_code_upload": False,
                "id": 1,
                "submission_time_limit": 100,
            }
            evalai.get_aws_eks_cluster_details.return_value = {
                "name": "c",
                "cluster_endpoint": "https://e",
            }
            steps = MagicMock()
            steps.attach_mock(check, "check")
            steps.attach_mock(process, "process")
            killer.return_value.kill_now = False
            loops = {"count": 0}

            def count_loops(*args):
                # Ends the test even if nothing else in the loop runs.
                loops["count"] += 1
                if loops["count"] >= 2:
                    killer.return_value.kill_now = True
                if loops["count"] > 5:
                    raise AssertionError("main() did not stop")

            sleep.side_effect = count_loops
            main()
        self.assertEqual(connect.call_args.args[1], 100)
        self.assertEqual(
            [name for name, _, _ in steps.mock_calls],
            ["check", "process", "check", "process"],
        )
        # The factory's EKS token request is bounded.
        with patch(WORKER_MODULE + ".get_api_client") as get_api_client:
            connect.call_args.args[0]()
        self.assertEqual(
            get_api_client.call_args.kwargs["timeout"],
            SUBMISSION_ORDER_REQUEST_TIMEOUT,
        )


class TestSubmissionOrderSettings(unittest.TestCase):
    def test_bool_env(self):
        for raw, expected in (
            ("false", False),
            ("0", False),
            ("Off", False),
            ("true", True),
            ("1", True),
        ):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"SOME_FLAG": raw}
            ):
                self.assertIs(
                    _get_bool_env("SOME_FLAG", not expected), expected
                )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SOME_FLAG", None)
            self.assertTrue(_get_bool_env("SOME_FLAG", True))
        with patch.dict(os.environ, {"SOME_FLAG": "maybe"}), patch(
            WORKER_MODULE + ".logger"
        ) as mock_logger:
            self.assertTrue(_get_bool_env("SOME_FLAG", True))
        mock_logger.warning.assert_called_once()

    def test_submission_pk_of_job(self):
        self.assertEqual(get_submission_pk_of_job("submission-42"), 42)
        for name in ("submission-42-on-demand", "other", "", None):
            with self.subTest(name=name):
                self.assertIsNone(get_submission_pk_of_job(name))


class TestApiClientTokenTimeout(unittest.TestCase):
    def test_the_token_request_gets_the_timeout_when_given(self):
        evalai = MagicMock()
        evalai.get_aws_eks_bearer_token.return_value = {
            "aws_eks_bearer_token": "token"
        }
        get_api_client("c", "https://e", {"id": 1}, evalai, timeout=(1, 2))
        evalai.get_aws_eks_bearer_token.assert_called_once_with(
            1, timeout=(1, 2)
        )
        evalai.reset_mock()
        get_api_client("c", "https://e", {"id": 1}, evalai)
        evalai.get_aws_eks_bearer_token.assert_called_once_with(1)
