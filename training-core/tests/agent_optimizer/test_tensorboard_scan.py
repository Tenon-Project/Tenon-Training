"""Tests for the TensorBoard event file scanner worker handler."""
from __future__ import annotations

import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest


def _mock_plugin(stdout: str = ''):
    """Build a mock plugin instance with host port seams."""
    plugin = MagicMock()
    plugin.plugin_id = 'training-core'

    handle = MagicMock()
    handle.stdout = stdout
    handle.handle_id = 'h-123'
    handle.exit_code = 0
    plugin.host_execute_command_on_node.return_value = handle
    plugin.host_get_command_handle.return_value = handle
    plugin.host_request_node_artifact_upload.return_value = MagicMock(handle_id='upload-1')

    return plugin


def _mock_scan_cache():
    """Build a declared cache namespace without exposing physical Redis keys."""
    store: dict[tuple[tuple[str, object], ...], str] = {}
    namespace = MagicMock()

    def cache_key(key):
        return tuple(sorted(dict(key.fields).items()))

    namespace.get.side_effect = lambda *, key, default=None: store.get(cache_key(key), default)
    namespace.set.side_effect = lambda *, key, value, ttl_seconds: store.__setitem__(
        cache_key(key), value
    )
    return namespace, store, cache_key


@contextmanager
def _bound_scanner(plugin, cache_namespace):
    with patch('backend.agent_optimizer.services.tensorboard_scan._resolve_plugin', return_value=plugin), patch(
        'backend.agent_optimizer.services.tensorboard_scan._scan_cache_namespace',
        return_value=cache_namespace,
    ), patch(
        'backend.inprocess_api.call_core_api',
        side_effect=lambda api_name, **kwargs: plugin.call_plugin_api(api_name, **kwargs),
    ):
        yield


def _make_running_job(job_id: str, node_uuid: str) -> dict:
    """Build a minimal running job dict as returned by training.job.list."""
    return {
        'id': job_id,
        'state': 'running',
        'assigned_node_uuids_json': [node_uuid],
    }


def _make_jobs(*jobs):
    """Return a list of job dicts."""
    return list(jobs)


class TestScanSkipsNonRunningJobs:
    """Jobs not in running state should not be scanned."""

    def test_scan_skips_non_running_jobs(self):
        """When training.job.list returns only non-running jobs, nothing is scanned."""
        from backend.agent_optimizer.services.tensorboard_scan import scan_tensorboard_jobs

        plugin = _mock_plugin()
        # Return jobs in non-running states.
        plugin.call_plugin_api.return_value = [
            {'id': 'j1', 'state': 'queued', 'assigned_node_uuids_json': ['n1']},
            {'id': 'j2', 'state': 'completed', 'assigned_node_uuids_json': ['n2']},
            {'id': 'j3', 'state': 'failed', 'assigned_node_uuids_json': ['n3']},
        ]
        scan_cache, _, _ = _mock_scan_cache()

        with _bound_scanner(plugin, scan_cache):
            result = scan_tensorboard_jobs()

        # service 传给 training-core 的是它期望的过滤条件组合。
        # actor_context 不能再用 user_id:0（会跨项目读到别人的数据），
        # 改为以 service_caller_plugin_id 走 observer 通道，并由 filters 的 project_ids 收窄范围。
        plugin.call_plugin_api.assert_called_once_with(
            'training.job.list',
            actor_context={'service_caller_plugin_id': 'training-agent-optimizer'},
            filters={'state': 'running'},
        )


class TestScanDispatchesFindCommand:
    """Running jobs with assigned nodes should trigger a find command."""

    def test_scan_dispatches_find_command(self):
        """A running job with an assigned node dispatches find on that node."""
        from backend.agent_optimizer.services.tensorboard_scan import _TB_LOGS_DIR, scan_tensorboard_jobs

        node_uuid = 'node-abc-123'
        job = _make_running_job('job-1', node_uuid)

        plugin = _mock_plugin()  # empty stdout → no files found
        plugin.call_plugin_api.return_value = _make_jobs(job)
        scan_cache, _, _ = _mock_scan_cache()

        with _bound_scanner(plugin, scan_cache):
            scan_tensorboard_jobs()

        plugin.host_execute_command_on_node.assert_called_once()
        call_kwargs = plugin.host_execute_command_on_node.call_args
        assert call_kwargs.kwargs.get('node_uuid') == node_uuid
        shell = call_kwargs.kwargs.get('shell')
        assert 'find' in shell
        assert _TB_LOGS_DIR in shell
        assert 'events.out.tfevents' in shell


class TestScanUploadsNewFiles:
    """When find returns event files, an artifact upload should be requested."""

    def test_scan_uploads_new_files(self):
        """Event files found on a node trigger artifact upload."""
        from backend.agent_optimizer.services.tensorboard_scan import scan_tensorboard_jobs

        node_uuid = 'node-abc-123'
        job_id = 'job-1'
        job = _make_running_job(job_id, node_uuid)

        stdout = '/workspace/tb-logs/events.out.tfevents.123\n/workspace/tb-logs/events.out.tfevents.456\n'
        plugin = _mock_plugin(stdout=stdout)
        plugin.call_plugin_api.return_value = _make_jobs(job)
        scan_cache, _, _ = _mock_scan_cache()

        with _bound_scanner(plugin, scan_cache):
            result = scan_tensorboard_jobs()

        assert result['scanned'] == 1
        assert result['uploaded'] == 1
        assert result['errors'] == 0

        plugin.host_request_node_artifact_upload.assert_called_once()
        upload_kwargs = plugin.host_request_node_artifact_upload.call_args.kwargs
        assert upload_kwargs['node_uuid'] == node_uuid
        assert job_id in upload_kwargs['namespace_key']
        assert 'tb-events' in upload_kwargs['namespace_key']


class TestScanSkipsAlreadyScannedFiles:
    """Jobs scanned recently should be skipped to avoid re-upload."""

    def test_scan_skips_already_scanned_files(self):
        """If a job+node was scanned less than 60s ago, skip re-upload."""
        from backend.agent_optimizer.services.tensorboard_scan import scan_tensorboard_jobs

        node_uuid = 'node-abc-123'
        job_id = 'job-1'
        job = _make_running_job(job_id, node_uuid)

        stdout = '/workspace/tb-logs/events.out.tfevents.abc\n'
        plugin = _mock_plugin(stdout=stdout)
        plugin.call_plugin_api.return_value = _make_jobs(job)

        # Pre-populate the declared job/node cursor with a recent timestamp.
        scan_cache, store, cache_key = _mock_scan_cache()
        from src.plugin_sdk.cache_namespace import CacheKey

        store[cache_key(CacheKey({"job_id": job_id, "node_uuid": node_uuid}))] = str(time.time())

        with _bound_scanner(plugin, scan_cache):
            result = scan_tensorboard_jobs()

        # Files were found but upload was skipped due to recent scan.
        assert result['scanned'] == 1
        assert result['uploaded'] == 0
        plugin.host_request_node_artifact_upload.assert_not_called()

    def test_multi_node_job_scans_all_nodes_independently(self):
        """多节点 job 的每个节点应独立扫描，第一个节点上传不应阻止后续节点。"""
        from backend.agent_optimizer.services.tensorboard_scan import scan_tensorboard_jobs

        node_a = 'node-a'
        node_b = 'node-b'
        job_id = 'job-multi'
        job = {
            'id': job_id,
            'state': 'running',
            'assigned_node_uuids_json': [node_a, node_b],
        }

        stdout = '/workspace/tb-logs/events.out.tfevents.abc\n'
        plugin = _mock_plugin(stdout=stdout)
        plugin.call_plugin_api.return_value = _make_jobs(job)
        scan_cache, _, _ = _mock_scan_cache()

        with _bound_scanner(plugin, scan_cache):
            result = scan_tensorboard_jobs()

        # 两个节点都应上传（不再因 job_id 级去重跳过第二个节点）
        assert result['scanned'] == 2
        assert result['uploaded'] == 2
        assert plugin.host_request_node_artifact_upload.call_count == 2


class TestScanToleratesNodeUnavailability:
    """If a node is unreachable, the scan should log and continue."""

    def test_scan_tolerates_node_unavailability(self):
        """An unreachable node causes an error count but doesn't abort the scan."""
        from backend.agent_optimizer.services.tensorboard_scan import scan_tensorboard_jobs

        node_ok = 'node-ok'
        node_bad = 'node-bad'
        job_bad = _make_running_job('job-bad', node_bad)
        job_ok = _make_running_job('job-ok', node_ok)

        stdout_ok = '/workspace/tb-logs/events.out.tfevents.ok\n'
        plugin = _mock_plugin(stdout=stdout_ok)
        plugin.call_plugin_api.return_value = _make_jobs(job_bad, job_ok)
        scan_cache, _, _ = _mock_scan_cache()

        call_count = [0]

        def _side_effect_execute(*args, **kwargs):
            call_count[0] += 1
            node = kwargs.get('node_uuid')
            if node == node_bad:
                raise ConnectionError('node unreachable')
            handle = MagicMock()
            handle.stdout = stdout_ok
            handle.handle_id = f'h-{call_count[0]}'
            handle.exit_code = 0
            plugin.host_get_command_handle.return_value = handle
            return handle

        plugin.host_execute_command_on_node.side_effect = _side_effect_execute

        with _bound_scanner(plugin, scan_cache):
            result = scan_tensorboard_jobs()

        # Both jobs were attempted (one per node).
        assert result['scanned'] == 2
        # Only the reachable node's job was uploaded.
        assert result['uploaded'] == 1
        # The unreachable node counts as an error.
        assert result['errors'] == 1
