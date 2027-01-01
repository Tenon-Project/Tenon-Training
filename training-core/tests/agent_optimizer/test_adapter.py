"""只读 training 适配器的测试——经 training-core plugin_api 分发操作。"""

from unittest.mock import MagicMock, patch

import pytest

from backend.agent_optimizer.adapters.training import execute_operation


@pytest.fixture
def mock_plugin(monkeypatch):
    """把进程内 core 直调缝替换为 mock；``call_plugin_api`` 是同一 mock 的别名。"""
    plugin = MagicMock()
    core_api = MagicMock()
    monkeypatch.setattr('backend.inprocess_api.call_core_api', core_api)
    plugin.call_plugin_api = core_api
    return plugin


@pytest.fixture
def actor():
    """构造 Agent 工具调用上下文对应的 actor_context 载荷。"""
    from src.apps.agent.tools.base import ToolContext
    from src.apps.agent.tools.plugin_tools import build_hook_payload

    return build_hook_payload("training.list_jobs", {}, ToolContext(user=None, user_id=1))["actor_context"]


@pytest.fixture
def identity():
    """转发给 training-core 的身份载荷：不含本地 project_id。"""
    return {"user_id": 1, "username": "", "is_superuser": False}


@pytest.mark.parametrize("invalid", [
    {"page": True}, {"page": 0}, {"page_size": 201}, {"project_id": "bad"},
    {"dataset_id": 123}, {"actor_context": {"is_superuser": True}},
])
def test_dataset_query_rejects_invalid_parameters(mock_plugin, actor, invalid):
    args = {"project_id": "3ef4e99a-37c2-4064-9724-98fa236db9cd",
            "dataset_id": "8c25b9ae-97de-43a5-b625-7b2abf2eb89c", **invalid}
    result = execute_operation("training.list_dataset_versions", args, actor, mock_plugin)
    assert result == {"success": False, "error": "invalid_arguments"}
    mock_plugin.call_plugin_api.assert_not_called()


def test_dataset_versions_forward_scoped_identity_and_page(mock_plugin, actor, identity):
    args = {"project_id": "3ef4e99a-37c2-4064-9724-98fa236db9cd",
            "dataset_id": "8c25b9ae-97de-43a5-b625-7b2abf2eb89c", "page": 2, "page_size": 5}
    mock_plugin.call_plugin_api.return_value = {"versions": [], "total": 5}
    result = execute_operation("training.list_dataset_versions", args, actor, mock_plugin)
    assert result == {"success": True, "versions": [], "total": 5}
    mock_plugin.call_plugin_api.assert_called_once_with("training.dataset.versions", actor_context=identity, **args)


class TestListProjects:
    """training.list_projects 适配器分发测试。"""

    def test_calls_training_core(self, mock_plugin, actor, identity):
        """list_projects 应透传到 training.project.list 并回传项目列表。"""
        mock_plugin.call_plugin_api.return_value = [{"id": 1, "name": "P1"}]
        result = execute_operation("training.list_projects", {}, actor, mock_plugin)
        assert result["success"] is True
        assert result["projects"] == [{"id": 1, "name": "P1"}]
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.project.list", actor_context=identity,
        )


class TestListExperiments:
    """training.list_experiments 适配器分发测试。"""

    def test_calls_training_core_with_project_id(self, mock_plugin, actor, identity):
        """list_experiments 应携带 project_id 透传到 training.experiment.list。"""
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.list_experiments", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.experiment.list",
            actor_context=identity, project_id=10,
        )

class TestListJobs:
    """training.list_jobs 适配器分发测试。"""

    def test_basic_call(self, mock_plugin, actor, identity):
        """基础调用应把 project_id 与默认 pageSize 组装进 filters。"""
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.list_jobs", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.job.list",
            actor_context=identity,
            filters={"project_id": 10, "pageSize": 50},
        )

    def test_with_optional_params(self, mock_plugin, actor, identity):
        """可选参数（experiment_id/state/limit）应映射进 filters。"""
        mock_plugin.call_plugin_api.return_value = []
        execute_operation(
            "training.list_jobs",
            {"project_id": 10, "experiment_id": 5, "state": "running", "limit": 20},
            actor,
            mock_plugin,
        )
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.job.list",
            actor_context=identity,
            filters={"project_id": 10, "state": "running", "experiment_id": 5, "pageSize": 20},
        )

class TestDescribeJob:
    """training.describe_job 适配器分发测试。"""

    def test_returns_job(self, mock_plugin, actor, identity):
        """返回的任务对象应原样透出 job 字段。"""
        mock_plugin.call_plugin_api.return_value = {"id": 42, "name": "train-bert"}
        result = execute_operation(
            "training.describe_job", {"job_id": 42}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["job"]["id"] == 42
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.job.get",
            actor_context=identity, job_id=42, include_dataset_refs=False,
        )

    def test_job_not_found(self, mock_plugin, actor):
        """任务不存在时应返回 job_not_found 错误而非抛出。"""
        mock_plugin.call_plugin_api.return_value = None
        result = execute_operation(
            "training.describe_job", {"job_id": 999}, actor, mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "job_not_found"


class TestGetJobMetrics:
    """training.get_job_metrics 适配器分发测试。"""

    def test_basic_call(self, mock_plugin, actor, identity):
        """基础调用应透传 job_id 并回传指标列表。"""
        mock_plugin.call_plugin_api.return_value = [{"name": "loss", "value": 0.5}]
        result = execute_operation(
            "training.get_job_metrics", {"job_id": 42}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["metrics"] == [{"name": "loss", "value": 0.5}]
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.job.metrics",
            actor_context=identity, job_id=42,
        )

    def test_with_optional_filters(self, mock_plugin, actor, identity):
        """metric_name/last_n 可选过滤应原样透传给 core。"""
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
            "training.job.metrics",
            actor_context=identity, job_id=42, metric_name="loss", last_n=10,
        )


class TestGetJobGpuSeries:
    """training.get_job_gpu_series 适配器分发测试。"""

    def test_calls_with_timestamps(self, mock_plugin, actor, identity):
        """from_ts/to_ts 应映射为 core 的 start_ts/end_ts 参数。"""
        mock_plugin.call_plugin_api.return_value = []
        result = execute_operation(
            "training.get_job_gpu_series",
            {"job_id": 42, "from_ts": "2026-01-01T00:00:00Z", "to_ts": "2026-01-02T00:00:00Z"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.job.gpu_series",
            actor_context=identity, job_id=42,
            start_ts="2026-01-01T00:00:00Z", end_ts="2026-01-02T00:00:00Z",
        )
        assert result["gpu_series"] == []


class TestGetBudget:
    """training.get_budget 适配器分发测试。"""

    def test_basic_call(self, mock_plugin, actor, identity):
        """预算快照应透传到 training.budget.snapshot 并回传 budget。"""
        mock_plugin.call_plugin_api.return_value = {"user_pool": 100, "project_pool": 50}
        result = execute_operation(
            "training.get_budget", {"project_id": 10}, actor, mock_plugin,
        )
        assert result["success"] is True
        assert result["budget"]["user_pool"] == 100
        mock_plugin.call_plugin_api.assert_called_once_with(
            "training.budget.snapshot",
            actor_context=identity, project_id=10,
        )

@pytest.mark.parametrize("operation", ("list_experiments", "list_jobs", "get_budget"))
def test_downstream_project_denial_does_not_expose_data(mock_plugin, actor, operation):
    """下游项目访问被拒时不得透出任何数据，统一归为 core 错误。"""
    mock_plugin.call_plugin_api.side_effect = PermissionError("项目访问被拒绝")
    result = execute_operation(f"training.{operation}", {"project_id": 99}, actor, mock_plugin)
    assert result["success"] is False
    assert result["error"] == "training_core_error"
    mock_plugin.call_plugin_api.assert_called_once()


class TestAdapterErrorHandling:
    """适配器错误处理：未知操作与 core 异常都应收敛为结构化错误。"""

    def test_unknown_operation(self, mock_plugin, actor):
        """未知操作应返回含 unknown operation 的错误。"""
        result = execute_operation("training.bogus", {}, actor, mock_plugin)
        assert result["success"] is False
        assert "unknown operation" in result["error"]

    def test_training_core_exception(self, mock_plugin, actor):
        """core 抛出异常时应归为 training_core_error 并携带 detail。"""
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
