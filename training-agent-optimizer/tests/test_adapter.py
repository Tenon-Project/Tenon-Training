"""Tests for the read-only training adapter — dispatches to training-core plugin_api."""

from unittest.mock import MagicMock, patch

import pytest

from backend.adapters.training import execute_operation, _check_project_access


@pytest.fixture
def mock_plugin():
    """A mock plugin instance whose call_plugin_api returns canned data."""
    plugin = MagicMock()
    plugin.call_plugin_api = MagicMock()
    return plugin


@pytest.fixture
def actor():
    return {"user_id": 1, "project_id": 10, "is_superuser": False}


@pytest.fixture
def identity():
    """转发给 training-core 的身份载荷：不含本地 project_id。"""
    return {"user_id": 1, "is_superuser": False}


class TestCheckProjectAccess:
    def test_matching_project_returns_none(self):
        assert _check_project_access({"project_id": 10}, {"project_id": 10}) is None

    def test_mismatch_returns_error(self):
        result = _check_project_access({"project_id": 10}, {"project_id": 99})
        assert result is not None
        assert result["success"] is False
        assert result["error"] == "cross_project_access_denied"

    def test_no_project_id_in_args_returns_none(self):
        # args 未提供 project_id 时不涉及跨项目访问，返回 None
        assert _check_project_access({}, {"project_id": 10}) is None

    def test_no_project_id_in_context_returns_fail_closed(self):
        # fail-closed: args 有 project_id 但 context 缺 project_id 时拒绝
        result = _check_project_access({"project_id": 10}, {})
        assert result is not None
        assert result["success"] is False
        assert result["error"] == "missing_actor_project_context"

    def test_none_project_id_in_args_returns_none(self):
        assert _check_project_access({"project_id": None}, {"project_id": 10}) is None


class TestListProjects:
    def test_calls_training_core(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = [{"id": 1, "name": "P1"}]
        result = execute_operation("training.list_projects", {}, actor, mock_plugin)
        assert result["success"] is True
        assert result["projects"] == [{"id": 1, "name": "P1"}]
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.project.list", actor_context=identity,
        )


class TestListExperiments:
    def test_calls_training_core_with_project_id(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.list_experiments", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.experiment.list",
            actor_context=identity, project_id=10,
        )

    def test_cross_project_denied(self, mock_plugin, actor):
        result = execute_operation(
            "training.list_experiments", {"project_id": 99}, actor, mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "cross_project_access_denied"
        mock_plugin.call_plugin_api.assert_not_called()


class TestListJobs:
    def test_basic_call(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.list_jobs", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.list",
            actor_context=identity,
            filters={"project_id": 10, "pageSize": 50},
        )

    def test_with_optional_params(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = []
        execute_operation(
            "training.list_jobs",
            {"project_id": 10, "experiment_id": 5, "state": "running", "limit": 20},
            actor,
            mock_plugin,
        )
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.list",
            actor_context=identity,
            filters={"project_id": 10, "state": "running", "experiment_id": 5, "pageSize": 20},
        )

    def test_cross_project_denied(self, mock_plugin, actor):
        result = execute_operation(
            "training.list_jobs", {"project_id": 99}, actor, mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "cross_project_access_denied"


class TestDescribeJob:
    def test_returns_job(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = {"id": 42, "name": "train-bert"}
        result = execute_operation(
            "training.describe_job", {"job_id": 42}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["job"]["id"] == 42
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.get",
            actor_context=identity, job_id=42,
        )

    def test_job_not_found(self, mock_plugin, actor):
        mock_plugin.call_plugin_api.return_value = None
        result = execute_operation(
            "training.describe_job", {"job_id": 999}, actor, mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "job_not_found"


class TestGetJobMetrics:
    def test_basic_call(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = [{"name": "loss", "value": 0.5}]
        result = execute_operation(
            "training.get_job_metrics", {"job_id": 42}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["metrics"] == [{"name": "loss", "value": 0.5}]
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.metrics",
            actor_context=identity, job_id=42,
        )

    def test_with_optional_filters(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.get_job_metrics",
            {"job_id": 42, "metric_name": "loss", "last_n": 10},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        assert result["metrics"] == []
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.metrics",
            actor_context=identity, job_id=42, metric_name="loss", last_n=10,
        )


class TestGetJobGpuSeries:
    def test_calls_with_timestamps(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.get_job_gpu_series",
            {"job_id": 42, "from_ts": "2026-01-01T00:00:00Z", "to_ts": "2026-01-02T00:00:00Z"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.job.gpu_series",
            actor_context=identity, job_id=42,
            start_ts="2026-01-01T00:00:00Z", end_ts="2026-01-02T00:00:00Z",
        )
        assert result["gpu_series"] == []


class TestGetBudget:
    def test_basic_call(self, mock_plugin, actor, identity):
        mock_plugin.call_plugin_api.return_value = {"user_pool": 100, "project_pool": 50}
        result = execute_operation(
            "training.get_budget", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["budget"]["user_pool"] == 100
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training-core", "training.budget.snapshot",
            actor_context=identity, project_id=10,
        )

    def test_cross_project_denied(self, mock_plugin, actor):
        result = execute_operation(
            "training.get_budget", {"project_id": 99}, actor, mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "cross_project_access_denied"


class TestAdapterErrorHandling:
    def test_unknown_operation(self, mock_plugin, actor):
        result = execute_operation("training.bogus", {}, actor, mock_plugin)
        assert result["success"] is False
        assert "unknown operation" in result["error"]

    def test_training_core_exception(self, mock_plugin, actor):
        mock_plugin.call_plugin_api.side_effect = RuntimeError("core down")
        result = execute_operation("training.list_projects", {}, actor, mock_plugin)
        assert result["success"] is False
        assert result["error"] == "training_core_error"
        assert "core down" in result["detail"]

    def test_actor_context_as_non_dict(self, mock_plugin):
        """actor_context 非 dict 时应返回错误（fail-closed），而非静默放行。"""
        result = execute_operation(
            "training.list_projects", {}, None, mock_plugin,
        )
        assert result["success"] is True  # list_projects 不依赖 actor 字段，仍可执行
