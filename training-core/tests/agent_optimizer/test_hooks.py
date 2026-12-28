"""hooks.invoke_operation 路由与错误处理测试。"""

from unittest.mock import MagicMock, patch

import pytest

from backend.agent_optimizer.definitions import (
    PHASE_1A_READONLY_OPERATIONS,
    PHASE_1B_WRITE_OPERATIONS,
    PHASE_4_ANALYSIS_OPERATIONS,
    PHASE_4_WRITE_OPERATIONS,
)


class TestPhase1bRouting:
    """Phase 1B 写操作经由写适配器路由。"""

    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training_write.execute_write_operation")
    def test_submit_job_routed_to_write_adapter(self, mock_write_exec, mock_get_plugin):
        """验证提交作业操作路由到写适配器执行。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_write_exec.return_value = {"success": True, "job": {"id": 1}}

        result = invoke_operation({
            "operation_id": "training.submit_job",
            "args": {"project_id": 1, "name": "test"},
            "actor_context": {"user_id": 1},
        })
        assert result["success"] is True
        mock_write_exec.assert_called_once()
        assert mock_write_exec.call_args[0][0] == "training.submit_job"

    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training_write.execute_write_operation")
    def test_kill_job_routed_to_write_adapter(self, mock_write_exec, mock_get_plugin):
        """验证终止作业操作路由到写适配器执行。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_write_exec.return_value = {"success": True, "job_id": 1, "state": "killed"}

        result = invoke_operation({
            "operation_id": "training.kill_job",
            "args": {"job_id": 1},
            "actor_context": {"user_id": 1},
        })
        assert result["success"] is True
        mock_write_exec.assert_called_once()
        assert mock_write_exec.call_args[0][0] == "training.kill_job"

    @pytest.mark.parametrize("op_id", PHASE_1B_WRITE_OPERATIONS)
    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training_write.execute_write_operation")
    def test_all_phase1b_operations_accepted(self, mock_write_exec, mock_get_plugin, op_id):
        """验证 Phase 1B 全部写操作均被接受并成功执行。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_write_exec.return_value = {"success": True}

        result = invoke_operation({"operation_id": op_id, "args": {}})
        assert result["success"] is True, f"{op_id} was rejected"

    @patch("backend.agent_optimizer.hooks.get_plugin", side_effect=RuntimeError("not loaded"))
    def test_phase1b_plugin_unavailable(self, _):
        """验证插件不可用时返回 plugin_unavailable 错误。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({"operation_id": "training.submit_job"})
        assert result["success"] is False
        assert result["error"] == "plugin_unavailable"


class TestPhase4WriteRouting:
    """Phase 4 写操作路由与审批门控测试。"""

    @pytest.mark.parametrize("op_id", PHASE_4_WRITE_OPERATIONS)
    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training_write.execute_write_operation")
    def test_all_phase4_write_operations_routed(self, mock_write_exec, mock_get_plugin, op_id):
        """验证 Phase 4 写操作均路由到写适配器并进入待审批状态。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_write_exec.return_value = {"success": False, "status": "pending_approval"}
        args = {
            "training.modify_envpreset": {
                "preset_id": "preset-1", "kind": "docker", "spec_json": {},
            },
            "training.delete_dataset": {"dataset_id": "dataset-1"},
            "training.delete_project": {"project_id": "project-1"},
            "training.delete_experiment": {"experiment_id": "experiment-1"},
            "training.delete_envpreset": {"preset_id": "preset-1"},
        }[op_id]

        result = invoke_operation({"operation_id": op_id, "args": args})

        assert result["status"] == "pending_approval"
        mock_write_exec.assert_called_once()
        assert mock_write_exec.call_args[0][0] == op_id


class TestPhase4AnalysisRouting:
    """已注册的分析操作必须路由到对应服务。"""

    @patch("backend.agent_optimizer.services.curve_analysis.analyze_training_curves")
    def test_analyze_curves_routed_with_actor_context(self, mock_analyze):
        """验证曲线分析操作携带 actor_context 路由到分析服务。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_analyze.return_value = {"job_id": "job-1", "issues": ()}
        actor = {"user_id": 7, "is_superuser": False}

        result = invoke_operation({
            "operation_id": "training.analyze_curves",
            "args": {"job_id": "job-1"},
            "actor_context": actor,
        })

        assert result["success"] is True
        assert result["analysis"]["job_id"] == "job-1"
        mock_analyze.assert_called_once_with({
            "job_id": "job-1",
            "actor_context": actor,
        })

    @patch("backend.agent_optimizer.services.hpo.propose_hpo_trials")
    def test_propose_hpo_routed(self, mock_propose):
        """验证 HPO 试验提案操作路由到 HPO 服务。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_propose.return_value = {
            "trials": [{"lr": 0.001}],
            "strategy": "random",
            "budget_ok": True,
        }

        result = invoke_operation({
            "operation_id": "training.propose_hpo",
            "args": {"search_space": {"name": "s", "params": {}}},
        })

        assert result["success"] is True
        assert result["trials"] == [{"lr": 0.001}]
        mock_propose.assert_called_once_with({"search_space": {"name": "s", "params": {}}})

    @pytest.mark.parametrize("op_id", PHASE_4_ANALYSIS_OPERATIONS)
    @patch("backend.agent_optimizer.services.curve_analysis.analyze_training_curves")
    @patch("backend.agent_optimizer.services.hpo.propose_hpo_trials")
    def test_all_phase4_analysis_operations_accepted(self, mock_propose, mock_analyze, op_id):
        """验证 Phase 4 全部分析操作均被接受。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_analyze.return_value = {"job_id": "job-1"}
        mock_propose.return_value = {"trials": [], "strategy": "random", "budget_ok": True}
        args = {"job_id": "job-1"} if op_id == "training.analyze_curves" else {"search_space": {"params": {}}}

        result = invoke_operation({"operation_id": op_id, "args": args})

        assert result["success"] is True, f"{op_id} was rejected"


class TestPhase1aRouting:
    """只读操作路由到只读适配器。"""

    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training.execute_operation")
    def test_read_operation_routed(self, mock_exec, mock_get_plugin):
        """验证只读操作路由到训练只读适配器执行。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_exec.return_value = {"success": True, "data": "ok"}

        result = invoke_operation({
            "operation_id": "training.list_projects",
            "args": {},
            "actor_context": {"user_id": 1},
        })
        assert result["success"] is True
        mock_exec.assert_called_once()
        call_args = mock_exec.call_args
        assert call_args[0][0] == "training.list_projects"

    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.scheduler.execute_scheduler_read")
    @patch("backend.agent_optimizer.adapters.training.execute_operation")
    def test_all_phase1a_operations_accepted(self, mock_exec, mock_scheduler_read, mock_get_plugin):
        """验证 Phase 1A 全部只读操作均被接受。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_exec.return_value = {"success": True}
        mock_scheduler_read.return_value = {"success": True}

        for op_id in PHASE_1A_READONLY_OPERATIONS:
            result = invoke_operation({"operation_id": op_id, "args": {}})
            assert result["success"] is True, f"{op_id} was rejected"

    @patch("backend.agent_optimizer.hooks.get_plugin")
    @patch("backend.agent_optimizer.adapters.training.execute_operation")
    def test_actor_context_forwarded(self, mock_exec, mock_get_plugin):
        """验证 actor_context 被原样透传到只读适配器。"""
        from backend.agent_optimizer.hooks import invoke_operation

        mock_get_plugin.return_value = MagicMock()
        mock_exec.return_value = {"success": True}

        ctx = {"user_id": 1, "project_id": 10}
        invoke_operation({
            "operation_id": "training.list_projects",
            "args": {},
            "actor_context": ctx,
        })
        call_args = mock_exec.call_args[0]
        assert call_args[2] is ctx


class TestMissingOperationId:
    """缺少 operation_id 时的错误处理测试。"""

    def test_missing_operation_id_returns_error(self):
        """验证缺少 operation_id 时返回 missing_operation_id。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({})
        assert result["success"] is False
        assert result["error"] == "missing_operation_id"

    def test_none_operation_id_returns_error(self):
        """验证 operation_id 为 None 时返回 missing_operation_id。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({"operation_id": None})
        assert result["success"] is False
        assert result["error"] == "missing_operation_id"

    def test_non_string_operation_id_returns_error(self):
        """验证 operation_id 非字符串时返回 invalid_argument。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({"operation_id": 123})
        assert result["success"] is False
        assert result["error"] == "invalid_argument"


class TestUnknownOperation:
    """未知操作 ID 的错误处理测试。"""

    def test_unknown_id_returns_error(self):
        """验证未知操作 ID 返回包含 unknown operation 的错误。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({"operation_id": "training.bogus"})
        assert result["success"] is False
        assert "unknown operation" in result["error"]


class TestInvalidPayloadTypes:
    """args 和 actor_context 非 dict 时应返回错误。"""

    def test_non_dict_payload_returns_error(self):
        """验证载荷本身不是 dict 时返回 invalid_argument。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation(["training.list_projects"])
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_unknown_top_level_field_returns_error(self):
        """验证未知顶层字段被拒绝并列出字段名。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({
            "operation_id": "training.list_projects",
            "args": {},
            "actor_context": {},
            "unexpected": "value",
        })
        assert result["success"] is False
        assert result["error"] == "unknown_field"
        assert result["fields"] == ["unexpected"]

    def test_non_dict_args_returns_error(self):
        """验证 args 非 dict 时返回 invalid_argument。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({
            "operation_id": "training.list_projects",
            "args": "not-a-dict",
        })
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_non_dict_actor_context_returns_error(self):
        """验证 actor_context 非 dict 时返回 invalid_argument。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({
            "operation_id": "training.list_projects",
            "actor_context": "not-a-dict",
        })
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_none_args_returns_error(self):
        """验证 args 为 None 时被拦截为失败。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({
            "operation_id": "training.list_projects",
            "args": None,
        })
        # None 不是 dict，应被校验拦截
        assert result["success"] is False


class TestPluginUnavailable:
    """插件不可用时的错误处理测试。"""

    @patch("backend.agent_optimizer.hooks.get_plugin", side_effect=RuntimeError("not loaded"))
    def test_plugin_unavailable_returns_error(self, _):
        """验证插件未加载时返回 plugin_unavailable。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({"operation_id": "training.list_projects"})
        assert result["success"] is False
        assert result["error"] == "plugin_unavailable"


class TestEmptyPayload:
    """空载荷处理测试。"""

    def test_empty_payload_handled(self):
        """验证空载荷返回失败而非崩溃。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({})
        assert result["success"] is False
