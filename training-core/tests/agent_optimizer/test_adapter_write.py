"""写适配器的测试——审批门控的 submit_job 与 kill_job。"""

from unittest.mock import MagicMock

import pytest

from backend.agent_optimizer.adapters.training_write import execute_write_operation, execute_approved_operation


def _approval(approval_id: str, status: str = "pending", reason: str = ""):
    """构造审批 SDK 决策，避免测试依赖旧字典契约。"""
    from src.plugin_sdk.services.business_approval import BusinessApprovalDecision

    return BusinessApprovalDecision(
        approval_id=approval_id,
        status=status,
        reason=reason,
    )


@pytest.fixture
def mock_plugin(monkeypatch):
    """把进程内 core 直调缝替换为 mock；``call_plugin_api`` 是同一 mock 的别名。"""
    plugin = MagicMock()
    plugin.write_audit = MagicMock()
    plugin.publish_event = MagicMock()
    core_api = MagicMock()
    monkeypatch.setattr('backend.inprocess_api.call_core_api', core_api)
    plugin.call_plugin_api = core_api
    return plugin


@pytest.fixture
def actor():
    """最小 actor 载荷：仅身份与项目字段。"""
    return {"user_id": 1, "project_id": "proj-10"}


@pytest.fixture
def rich_actor():
    """agent-core operation toolset 实际下发的 8 键 actor。

    其中 allowed_tools / permission_codes 等是本地上游策略事实；下游
    training-core 的身份载荷只接受纯身份字段，转发前必须剥离。
    """
    return {
        "user_id": 1,
        "project_id": "proj-10",
        "is_superuser": False,
        "allowed_nodes": ["node-a"],
        "allowed_node_groups": ["g1"],
        "allowed_tools": ["training.submit_job"],
        "blocked_tools": [],
        "permission_codes": ["training.job.submit"],
        "has_two_factor": True,
        "approval_verified": True,
    }


class TestSubmitJobAutoApprove:
    """submit_job 自动批准路径：阈值与预算判定。"""

    def test_auto_approve_within_threshold(self, mock_plugin, actor):
        """阈值内且预算充足时自动批准提交。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},  # budget snapshot
            {"id": "job-42", "name": "test-job"},  # submit result
        ]
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 3.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        assert result["job"]["id"] == "job-42"
        submit_call = mock_plugin.call_plugin_api.call_args_list[2]
        assert submit_call[0][0] == "training.job.submit"
        assert submit_call[1]["submitted_via"] == "agent"
        assert submit_call[1]["submitted_by_user_id"] == 1

    def test_rich_upstream_actor_is_reduced_to_identity_fields(
        self, mock_plugin, rich_actor,
    ):
        """上游 8 键 actor 转发时必须剥离本地策略键，只保留身份字段。

        training-core 对该载荷做"未知字段即拒绝"校验；若不剥离，
        ``allowed_tools`` / ``permission_codes`` 会让整条写调用失败。
        """
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
            {"id": "job-42", "name": "test-job"},
        ]
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 3.0,
             "experiment_id": "exp-1"},
            rich_actor,
            mock_plugin,
        )
        assert result["success"] is True

        for call in mock_plugin.call_plugin_api.call_args_list:
            forwarded = call[1]["actor_context"]
            assert set(forwarded) <= {
                "user_id", "username", "is_superuser", "service_caller_plugin_id",
            }, f"转发给 training-core 的身份载荷含本地策略键: {sorted(forwarded)}"
            assert forwarded["user_id"] == 1

    def test_auto_approve_at_exact_threshold(self, mock_plugin, actor):
        """估算恰好等于阈值时应仍自动批准（边界含等号）。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
            {"id": "job-43", "name": "boundary-job"},
        ]
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True

    def test_auto_approve_rejected_when_budget_insufficient(self, mock_plugin, actor):
        """阈值内但预算不足时拒绝并写审计/发事件。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "1.0"},  # 预算不足
        ]
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 3.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "budget_exhausted"
        mock_plugin.write_audit.assert_called_once()
        mock_plugin.publish_event.assert_called_once()

    def test_no_gpu_hours_but_has_threshold_requests_approval(self, mock_plugin, actor, monkeypatch):
        """有阈值但未提供 estimated_gpu_hours 时走审批。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-no-hours"))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"
        assert result["approval_id"] == "appr-no-hours"

    def test_no_threshold_requests_approval(self, mock_plugin, actor, monkeypatch):
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10"}
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-1"))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 3.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"

    def test_missing_project_id(self, mock_plugin, actor):
        """缺少 project_id 应返回 missing_project_id 错误。"""
        result = execute_write_operation(
            "training.submit_job",
            {"name": "test"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "missing_project_id"

    def test_empty_name_rejected(self, mock_plugin, actor):
        """空任务名应被拒绝为 invalid_argument。"""
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "", "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_negative_gpu_hours_rejected(self, mock_plugin, actor):
        """负数 estimated_gpu_hours 应被拒绝为 invalid_argument。"""
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": -5,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_project_not_found(self, mock_plugin, actor):
        """项目不存在时应返回 project_not_found 错误。"""
        mock_plugin.call_plugin_api.return_value = None
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-999", "name": "test", "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "project_not_found"


class TestSubmitJobApprovalGate:
    """submit_job 审批门控：超阈值发起审批与审批服务异常处理。"""

    def test_beyond_threshold_requests_approval(self, mock_plugin, actor, monkeypatch):
        """估算超阈值时应发起审批并返回 pending_approval。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "2.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        calls = []
        monkeypatch.setattr(approval_service, 'request', lambda request: calls.append(request) or _approval("appr-123"))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"
        assert result["approval_id"] == "appr-123"
        assert calls[0].operation == "training.submit_job"
        assert calls[0].resource_id == "proj-10"

    def test_approval_service_error(self, mock_plugin, actor, monkeypatch):
        """审批服务抛异常时应归为 approval_service_error。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "2.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: (_ for _ in ()).throw(RuntimeError("approval service down")))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "approval_service_error"

    def test_approval_unavailable_returns_error(self, mock_plugin, actor, monkeypatch):
        """审批服务不可用时返回错误而非 success。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "2.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("", "unavailable", "service down"))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "approval_unavailable"

    def test_pending_context_preserved_for_callback(self, mock_plugin, actor, monkeypatch):
        """审批请求应保存 pending_context 以便回调重放。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "2.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        captured = {}
        def _capture(request):
            captured.update(request.pending_context)
            return _approval("appr-ctx")
        monkeypatch.setattr(approval_service, 'request', _capture)
        execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0,
             "experiment_id": "exp-1"},
            actor,
            mock_plugin,
        )
        assert captured["operation"] == "training.submit_job"
        assert captured["args"]["name"] == "test"
        assert captured["actor_context"]["user_id"] == 1


class TestSubmitJobPriorityNormalization:
    """Agent 工具 priority 暴露 low/normal/high 档位，后端 JobSpec 需要 int。

    回归：LLM 照 schema 传 "normal" 曾让 api_job_submit 的 int() 抛
    ValueError，任务静默创建失败（E68）。归一收口在 _do_submit_job，
    同时覆盖直连与审批重放两条路径。
    """

    def _auto_args(self, **extra):
        """自动批准路径的标准提交参数，可叠加额外字段。"""
        base = {
            "project_id": "proj-10", "name": "test",
            "estimated_gpu_hours": 3.0, "experiment_id": "exp-1",
        }
        base.update(extra)
        return base

    def _auto_side_effects(self):
        """自动批准路径的 core 调用序列：项目 → 预算 → 提交结果。"""
        return [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
            {"id": "job-prio", "name": "test"},
        ]

    def _submit_kwargs(self, mock_plugin):
        """取第三次 core 调用（training.job.submit）的关键字参数。"""
        return mock_plugin.call_plugin_api.call_args_list[2][1]

    def test_tier_normal_maps_to_zero(self, mock_plugin, actor):
        """priority=normal 应映射为 0。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        result = execute_write_operation(
            "training.submit_job", self._auto_args(priority="normal"), actor, mock_plugin)
        assert result["success"] is True
        assert self._submit_kwargs(mock_plugin)["priority"] == 0

    def test_tier_high_maps_to_1000(self, mock_plugin, actor):
        """priority=high 应映射为 1000。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority="high"), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == 1000

    def test_tier_low_maps_to_minus_1000(self, mock_plugin, actor):
        """priority=low 应映射为 -1000。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority="low"), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == -1000

    def test_tier_is_case_insensitive(self, mock_plugin, actor):
        """档位字符串应大小写不敏感（HIGH 等价 high）。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority="HIGH"), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == 1000

    def test_int_passthrough(self, mock_plugin, actor):
        """整数 priority 应原样透传。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority=500), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == 500

    def test_int_string_parsed(self, mock_plugin, actor):
        """数字字符串 priority（"250"）应解析为整数。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority="250"), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == 250

    def test_int_clamped_to_max(self, mock_plugin, actor):
        """超过上限的整数 priority 应被钳制到 1000。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority=99999), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == 1000

    def test_int_clamped_to_min(self, mock_plugin, actor):
        """低于下限的整数 priority 应被钳制到 -1000。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority=-99999), actor, mock_plugin)
        assert self._submit_kwargs(mock_plugin)["priority"] == -1000

    def test_none_dropped_from_submit(self, mock_plugin, actor):
        """priority=None 应从提交参数中剔除而非传 None。"""
        mock_plugin.call_plugin_api.side_effect = self._auto_side_effects()
        execute_write_operation(
            "training.submit_job", self._auto_args(priority=None), actor, mock_plugin)
        assert "priority" not in self._submit_kwargs(mock_plugin)

    def test_invalid_string_rejected_before_submit(self, mock_plugin, actor):
        """非法档位字符串应在提交前被拒，不触达 training.job.submit。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
        ]
        result = execute_write_operation(
            "training.submit_job", self._auto_args(priority="urgent"), actor, mock_plugin)
        assert result["success"] is False
        assert result["error"] == "invalid_argument"
        # 未到达 training.job.submit，仅 project.get + budget 两次
        assert len(mock_plugin.call_plugin_api.call_args_list) == 2

    def test_bool_rejected(self, mock_plugin, actor):
        """布尔值 priority 应被拒绝（bool 不是合法整数输入）。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
        ]
        result = execute_write_operation(
            "training.submit_job", self._auto_args(priority=True), actor, mock_plugin)
        assert result["success"] is False
        assert result["error"] == "invalid_argument"

    def test_replay_path_also_normalizes(self, mock_plugin, actor):
        """审批重放路径（execute_approved_operation）同样归一 priority。"""
        mock_plugin.call_plugin_api.side_effect = [{"id": "job-replay"}]
        result = execute_approved_operation(
            mock_plugin,
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "experiment_id": "exp-1",
             "priority": "normal"},
            actor,
        )
        assert result["success"] is True
        # 无 estimated_gpu_hours → 跳过预算复查，仅 1 次 submit 调用
        assert mock_plugin.call_plugin_api.call_args_list[0][1]["priority"] == 0


class TestSubmitJobIdempotencyKey:
    """后端 JobSpec.idempotency_key 必填且唯一。

    回归（E69）：Agent 提交路径此前从不给 JobSpec 设幂等键，审批执行到
    submission_v3 时抛「idempotency_key 必填」静默失败。现由适配器注入：
    LLM 显式键优先，否则按提交身份确定性派生，保证审批重放幂等收敛。
    """

    def _auto_args(self, **extra):
        """幂等键测试的标准提交参数（含 config）。"""
        base = {
            "project_id": "proj-10", "name": "test",
            "estimated_gpu_hours": 3.0, "experiment_id": "exp-1",
            "config": {"entrypoint": "train.py"},
        }
        base.update(extra)
        return base

    def _side_effects(self):
        """幂等键测试的 core 调用序列：项目 → 预算 → 提交结果。"""
        return [
            {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"},
            {"pool_remaining_gpu_hours": "100.0"},
            {"id": "job-idem"},
        ]

    def _submit_config(self, mock_plugin):
        """取 training.job.submit 调用中的 config 字段。"""
        return mock_plugin.call_plugin_api.call_args_list[2][1]["config"]

    def test_derived_key_injected_into_config(self, mock_plugin, actor):
        """未提供显式键时应注入 agent-sub: 前缀的派生幂等键。"""
        mock_plugin.call_plugin_api.side_effect = self._side_effects()
        result = execute_write_operation(
            "training.submit_job", self._auto_args(), actor, mock_plugin)
        assert result["success"] is True
        key = self._submit_config(mock_plugin)["idempotency_key"]
        assert key.startswith("agent-sub:")
        assert 1 <= len(key) <= 128

    def test_derived_key_is_stable_for_same_submission(self, mock_plugin, actor):
        """同一逻辑提交（含审批重放）派生同一键 → 幂等收敛。"""
        from backend.agent_optimizer.adapters.training_write import _derive_idempotency_key
        args = self._auto_args()
        assert _derive_idempotency_key(args, actor) == _derive_idempotency_key(args, actor)

    def test_derived_key_differs_for_different_name(self, mock_plugin, actor):
        """任务名不同应派生不同幂等键。"""
        from backend.agent_optimizer.adapters.training_write import _derive_idempotency_key
        a = self._auto_args(name="job-a")
        b = self._auto_args(name="job-b")
        assert _derive_idempotency_key(a, actor) != _derive_idempotency_key(b, actor)

    def test_derived_key_differs_for_different_user(self, mock_plugin, actor):
        """提交用户不同应派生不同幂等键。"""
        from backend.agent_optimizer.adapters.training_write import _derive_idempotency_key
        args = self._auto_args()
        other = {**actor, "user_id": 99}
        assert _derive_idempotency_key(args, actor) != _derive_idempotency_key(args, other)

    def test_explicit_top_level_key_preferred(self, mock_plugin, actor):
        """顶层显式 idempotency_key 应优先于派生键。"""
        mock_plugin.call_plugin_api.side_effect = self._side_effects()
        execute_write_operation(
            "training.submit_job",
            self._auto_args(idempotency_key="my-client-key-123"), actor, mock_plugin)
        assert self._submit_config(mock_plugin)["idempotency_key"] == "my-client-key-123"

    def test_explicit_config_key_preferred(self, mock_plugin, actor):
        """config 内显式 idempotency_key 应优先于派生键。"""
        mock_plugin.call_plugin_api.side_effect = self._side_effects()
        execute_write_operation(
            "training.submit_job",
            self._auto_args(config={"entrypoint": "t.py", "idempotency_key": "cfg-key-xyz"}),
            actor, mock_plugin)
        assert self._submit_config(mock_plugin)["idempotency_key"] == "cfg-key-xyz"

    def test_config_created_when_absent(self, mock_plugin, actor):
        """参数无 config 时应自动创建并注入幂等键。"""
        mock_plugin.call_plugin_api.side_effect = self._side_effects()
        args = self._auto_args()
        del args["config"]
        result = execute_write_operation(
            "training.submit_job", args, actor, mock_plugin)
        assert result["success"] is True
        assert "idempotency_key" in self._submit_config(mock_plugin)

    def test_replay_path_injects_key(self, mock_plugin, actor):
        """审批重放路径同样应注入派生幂等键。"""
        mock_plugin.call_plugin_api.side_effect = [{"id": "job-replay"}]
        result = execute_approved_operation(
            mock_plugin,
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "experiment_id": "exp-1",
             "config": {"entrypoint": "t.py"}},
            actor,
        )
        assert result["success"] is True
        cfg = mock_plugin.call_plugin_api.call_args_list[0][1]["config"]
        assert cfg["idempotency_key"].startswith("agent-sub:")


class TestKillJobAutoApprove:
    """kill_job 自动批准路径：提交者身份与项目访问校验。"""

    def test_auto_approve_when_agent_submitted_by_same_user(self, mock_plugin, actor):
        """同一用户提交的 agent 任务可自动批准取消。"""
        # 项目访问校验通过
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 1, "version": 3, "project_id": "proj-10"},
            {"id": "proj-10", "name": "test-proj"},  # project access check
            {"state": "cancelled"},  # cancel result
        ]
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        assert result["state"] == "cancelled"
        kill_call = mock_plugin.call_plugin_api.call_args_list[2]
        assert kill_call[0][0] == "training.job.cancel"
        assert kill_call[1]["version_expected"] == 3

    def test_kill_reflects_actual_state(self, mock_plugin, actor):
        """cancel 返回的 state 应反映真实结果而非硬编码 cancelled。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 1, "version": 1, "project_id": "proj-10"},
            {"id": "proj-10", "name": "test-proj"},  # project access check
            {"state": "completed"},  # job 已完成
        ]
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        assert result["success"] is True
        assert result["state"] == "completed"

    def test_requires_approval_when_different_user(self, mock_plugin, actor, monkeypatch):
        """他人提交的 agent 任务取消应走审批。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 99, "project_id": "proj-10"},
            {"id": "proj-10", "name": "test-proj"},  # project access check passes
        ]
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-456"))
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"

    def test_requires_approval_when_not_agent_submitted(self, mock_plugin, actor, monkeypatch):
        """手动提交的任务取消应走审批。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "manual", "submitted_by_user_id": 1, "project_id": "proj-10"},
            {"id": "proj-10", "name": "test-proj"},  # project access check passes
        ]
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-789"))
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"

    def test_missing_job_id(self, mock_plugin, actor):
        """缺少 job_id 应返回 missing_job_id 错误。"""
        result = execute_write_operation(
            "training.kill_job",
            {},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "missing_job_id"

    def test_job_not_found(self, mock_plugin, actor):
        """任务不存在时应返回 job_not_found 错误。"""
        mock_plugin.call_plugin_api.return_value = None
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-999"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "job_not_found"

    def test_kill_project_access_denied(self, mock_plugin, actor):
        """kill_job 时项目访问被拒应拒绝。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 1, "project_id": "proj-10"},
            None,  # project access denied
        ]
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["error"] == "project_access_denied"

    def test_kill_no_project_id_fail_closed(self, mock_plugin, actor, monkeypatch):
        """job 没有 project_id 时不能 fail-open。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 1, "project_id": None},
        ]
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-np"))
        result = execute_write_operation(
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
            mock_plugin,
        )
        # 没有 project_id 不能自动批准，应走审批
        assert result["success"] is False


class TestApprovalCallback:
    """审批通过后的回调重放：预算复查与项目访问校验。"""

    def test_execute_approved_submit(self, mock_plugin, actor):
        """审批通过后重放 submit_job — 预算仍需再次检查。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"pool_remaining_gpu_hours": "100.0"},  # budget snapshot for replay check
            {"id": "job-cb", "name": "replayed"},   # submit result
        ]
        result = execute_approved_operation(
            mock_plugin,
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 3.0, "experiment_id": "exp-1"},
            actor,
        )
        assert result["success"] is True
        assert result["job"]["id"] == "job-cb"

    def test_execute_approved_submit_budget_exhausted(self, mock_plugin, actor):
        """审批期间预算已耗尽时重放应拒绝。"""
        mock_plugin.call_plugin_api.return_value = {"pool_remaining_gpu_hours": "0.5"}
        result = execute_approved_operation(
            mock_plugin,
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 5.0, "experiment_id": "exp-1"},
            actor,
        )
        assert result["success"] is False
        assert result["error"] == "budget_exhausted"

    @pytest.mark.parametrize('config', [
        {"gpu_request": {"kind": "cpu", "count": 1, "vendor": "cpu", "min_memory_gb": 0}},
        {"gpu_count": 0},
    ])
    def test_cpu_approval_replay_ignores_negative_gpu_budget_only(self, mock_plugin, actor, config):
        mock_plugin.call_plugin_api.side_effect = [
            {"pool_remaining_gpu_hours": "-0.000278"},
            {"id": "cpu-job"},
        ]
        result = execute_approved_operation(
            mock_plugin, "training.submit_job",
            {"project_id": "proj-10", "name": "cpu", "estimated_gpu_hours": 0,
             "experiment_id": "exp-1", "config": config}, actor,
        )
        assert result["success"] is True
        assert result["job"]["id"] == "cpu-job"

    def test_zero_claimed_estimate_is_not_cpu_budget_exemption(self, mock_plugin, actor):
        mock_plugin.call_plugin_api.return_value = {"pool_remaining_gpu_hours": "-0.000278"}
        result = execute_approved_operation(
            mock_plugin, "training.submit_job",
            {"project_id": "proj-10", "name": "gpu", "estimated_gpu_hours": 0,
             "experiment_id": "exp-1", "config": {"gpu_request": {"kind": "gpu", "count": 1}}}, actor,
        )
        assert result["success"] is False
        assert result["error"] == "budget_exhausted"

    def test_execute_approved_kill(self, mock_plugin, actor):
        """审批通过后重放 kill_job — 需校验项目访问权限。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 99, "version": 2, "project_id": "proj-10"},
            {"id": "proj-10", "name": "test-proj"},  # project access check
            {"state": "cancelled"},
        ]
        result = execute_approved_operation(
            mock_plugin,
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
        )
        assert result["success"] is True
        assert result["state"] == "cancelled"

    def test_execute_approved_kill_project_access_denied(self, mock_plugin, actor):
        """审批重放 kill_job 时项目访问被拒应失败。"""
        mock_plugin.call_plugin_api.side_effect = [
            {"id": "job-42", "submitted_via": "agent", "submitted_by_user_id": 99, "version": 2, "project_id": "proj-10"},
            None,  # project access denied
        ]
        result = execute_approved_operation(
            mock_plugin,
            "training.kill_job",
            {"job_id": "job-42"},
            actor,
        )
        assert result["success"] is False
        assert result["error"] == "project_access_denied"

    def test_execute_approved_kill_job_not_found(self, mock_plugin, actor):
        """重放 kill_job 时任务不存在应返回 job_not_found。"""
        mock_plugin.call_plugin_api.return_value = None
        result = execute_approved_operation(
            mock_plugin,
            "training.kill_job",
            {"job_id": "job-404"},
            actor,
        )
        assert result["success"] is False
        assert result["error"] == "job_not_found"

    def test_execute_approved_unknown_operation(self, mock_plugin, actor):
        """重放未知写操作应返回失败。"""
        result = execute_approved_operation(
            mock_plugin,
            "training.delete_secret",
            {},
            actor,
        )
        assert result["success"] is False


class TestPhase4Writes:
    """Phase4 领域写操作（环境预设修改/数据集/项目/实验/预设删除）的分发与审批门控。"""

    @pytest.mark.parametrize(
        "operation,args,plugin_api,success_field",
        [
            (
                "training.modify_envpreset",
                {"preset_id": "preset-1", "kind": "docker", "spec_json": {"framework": "torch"}},
                "training.envpreset.modify",
                "modified",
            ),
            ("training.delete_dataset", {"dataset_id": "dataset-1"}, "training.dataset.delete", "deleted"),
            ("training.delete_project", {"project_id": "project-1"}, "training.project.delete", "deleted"),
            ("training.delete_experiment", {"experiment_id": "experiment-1"}, "training.experiment.delete", "deleted"),
            ("training.delete_envpreset", {"preset_id": "preset-1"}, "training.envpreset.delete", "deleted"),
        ],
    )
    def test_pending_domain_approval_is_returned(
        self, mock_plugin, actor, operation, args, plugin_api, success_field,
    ):
        """领域返回 pending_approval 时应原样透出审批状态与 ID。"""
        mock_plugin.call_plugin_api.return_value = {
            success_field: False,
            "state": "pending_approval",
            "approval_id": "approval-1",
        }

        result = execute_write_operation(operation, args, actor, mock_plugin)

        assert result["success"] is False
        assert result["status"] == "pending_approval"
        assert result["approval_id"] == "approval-1"
        assert result["operation"] == operation
        call = mock_plugin.call_plugin_api.call_args
        assert call[0] == (plugin_api,)
        assert call[1]["actor_context"]["user_id"] == 1
        assert "project_id" not in call[1]["actor_context"]

    @pytest.mark.parametrize(
        "operation,args,result",
        [
            (
                "training.modify_envpreset",
                {"preset_id": "preset-1", "kind": "docker", "spec_json": {"framework": "torch"}},
                {"modified": True, "state": "created", "approval_id": "approval-1", "version": {"id": "version-1"}},
            ),
            (
                "training.delete_dataset",
                {"dataset_id": "dataset-1"},
                {"deleted": True, "state": "deleted", "approval_id": "approval-1", "dataset_id": "dataset-1"},
            ),
        ],
    )
    def test_domain_success_is_returned(self, mock_plugin, actor, operation, args, result):
        """领域操作成功时应透出 success/state/approval_id。"""
        mock_plugin.call_plugin_api.return_value = result

        response = execute_write_operation(operation, args, actor, mock_plugin)

        assert response["success"] is True
        assert response["state"] == result["state"]
        assert response["approval_id"] == "approval-1"

    def test_approval_unavailable_is_not_reported_as_success(self, mock_plugin, actor):
        """审批服务不可用不得伪装成成功，应归为 approval_unavailable。"""
        mock_plugin.call_plugin_api.return_value = {
            "deleted": False,
            "state": "pending_approval_unavailable",
            "approval_id": "",
            "reason": "approval service unavailable",
        }

        result = execute_write_operation(
            "training.delete_project", {"project_id": "project-1"}, actor, mock_plugin,
        )

        assert result["success"] is False
        assert result["error"] == "approval_unavailable"

    @pytest.mark.parametrize(
        "operation,args,error",
        [
            ("training.delete_project", {}, "missing_project_id"),
            ("training.delete_dataset", {}, "missing_dataset_id"),
            ("training.delete_experiment", {}, "missing_experiment_id"),
            ("training.delete_envpreset", {}, "missing_preset_id"),
            ("training.modify_envpreset", {"preset_id": "p", "kind": "bad", "spec_json": {}}, "invalid_argument"),
        ],
    )
    def test_invalid_phase4_arguments_fail_before_domain_call(
        self, mock_plugin, actor, operation, args, error,
    ):
        """非法参数应在触达领域调用前被拒（core API 零调用）。"""
        result = execute_write_operation(operation, args, actor, mock_plugin)

        assert result["success"] is False
        assert result["error"] == error
        mock_plugin.call_plugin_api.assert_not_called()


class TestUnknownWriteOperation:
    """未知写操作的分发兜底。"""

    def test_unknown_operation_returns_error(self, mock_plugin, actor):
        """未知写操作应返回含 unknown write operation 的错误。"""
        result = execute_write_operation(
            "training.delete_secret",
            {},
            actor,
            mock_plugin,
        )
        assert result["success"] is False
        assert "unknown write operation" in result["error"]


class TestActorContextAsNonDict:
    """actor_context 缺失/非 dict 时的容错行为。"""

    def test_non_dict_actor_handled(self, mock_plugin, monkeypatch):
        """非 dict actor_context 在提交超阈值时走审批，不应崩溃。"""
        mock_plugin.call_plugin_api.return_value = {"id": "proj-10", "agent_auto_approve_threshold_gpu_hours": "5.0"}
        import src.plugin_sdk.services.business_approval as approval_service
        monkeypatch.setattr(approval_service, 'request', lambda _request: _approval("appr-000"))
        result = execute_write_operation(
            "training.submit_job",
            {"project_id": "proj-10", "name": "test", "estimated_gpu_hours": 10.0,
             "experiment_id": "exp-1"},
            None,
            mock_plugin,
        )
        assert result["success"] is False
        assert result["status"] == "pending_approval"
