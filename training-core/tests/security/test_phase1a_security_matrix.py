"""训练插件跨插件安全矩阵。

跨插件安全边界，单插件测试无法覆盖。
每个测试只断言一条具体的安全属性。

覆盖类别：
  跨插件 IDOR
  审批门控
  跨插件 API 的调用方插件 id 强制校验
  容器标签注入（按字面值存放，不做 shell 转义）
  沙箱边界（runner 不得导入 training-core 模型）
  资源池超额防御
  Outbox 篡改防御
  插件禁用矩阵（agent-optimizer 可选，docker-runner 门控）
"""
from __future__ import annotations

import importlib
import inspect
import re
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
import training_core_test_factories as F


pytestmark = pytest.mark.security

from src.tests.plugin_modules import load_plugin_module as _load_plugin_module


@pytest.fixture
def stack_ready():
    """返回由 training-core 数据库夹具恢复好的活跃插件管理器。"""
    from src.apps.plugin.core.manager import plugin_manager

    return plugin_manager


# 辅助函数：把 importlib 调用延迟到测试内部，此时模块级 sys.path / sys.modules
# 的准备工作已稳定。
def _settlement():
    """导入并返回结算服务模块。"""
    return importlib.import_module('plugins.training-core.backend.services.settlement')


def _dtos():
    """导入并返回 DTO 模块。"""
    return importlib.import_module('plugins.training-core.backend.dtos')


def _submission():
    """导入并返回任务提交服务模块。"""
    return importlib.import_module('plugins.training-core.backend.services.submission')


def _job_query():
    """导入并返回任务查询服务模块。"""
    return importlib.import_module('plugins.training-core.backend.services.job_query')


def _project_svc():
    """导入并返回项目服务模块。"""
    return importlib.import_module('plugins.training-core.backend.services.project')


def _approval_gate():
    """导入并返回审批门控模块。"""
    return importlib.import_module('plugins.training-core.backend.services.approval_gate')


def _exceptions():
    """导入并返回插件异常模块。"""
    return importlib.import_module('plugins.training-core.backend.exceptions')


def _factories(*, user_id: int, pool_total='100', over_committed=False):
    """构造用户额度、项目、实验与环境预设版本三件套。

    Args:
        user_id: 归属用户 id。
        pool_total: 项目池 GPU 小时总量。
        over_committed: 项目是否处于超额状态。

    Returns:
        (项目, 实验, 环境预设版本) 三元组。
    """
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(
        owner_user_id=user_id, pool_total=pool_total, over_committed=over_committed,
    )
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env_version = F.make_env_preset_version(
        project_id=project.id, created_by_id=user_id, kind='docker',
    )
    return project, exp, env_version


def _submit(*, user_id, project, experiment, env_version, gpu_count=1, runtime_seconds=3600,
            submitted_via='human', agent_session_id=None):
    """以合法 sdk_call_context 提交一个最小任务，返回提交结果。

    Args:
        user_id: 提交者用户 id。
        project: 所属项目。
        experiment: 所属实验。
        env_version: 环境预设版本。
        gpu_count: 申请的 GPU 数量。
        runtime_seconds: 最长运行时长（秒）。
        submitted_via: 提交来源（human 或 agent）。
        agent_session_id: Agent 会话 id，Agent 提交时必填。

    Returns:
        提交服务返回的任务提交结果对象。
    """
    submission_module = _submission()
    spec = submission_module.JobSpec(
        project_id=str(project.id),
        experiment_id=str(experiment.id),
        env_preset_version_id=str(env_version.id),
        dataset_version_ids=(),
        entrypoint='train.py',
        args=(),
        env_vars={},
        secret_refs=(),
        working_dir='/workspace',
        gpu_request={'count': gpu_count, 'kind': 'gpu'},
        node_constraint={},
        priority=0,
        timeout_seconds=0,
        max_runtime_seconds=runtime_seconds,
        repro_bundle_input={
            'git_commit_sha': 'a' * 40,
            'image_digest': 'sha256:' + 'b' * 64,
            'seed': 42,
        },
        idempotency_key=str(uuid.uuid4()),
        submitted_via=submitted_via,
        agent_session_id=agent_session_id,
    )
    actor = _dtos().ActorContext(
        user_id=user_id,
        username=f'user{user_id}',
        is_superuser=False,
    )
    with F.sdk_call_context(
        caller_plugin_id='training-core',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.job.submit',
    ):
        return submission_module.SubmissionService.submit(actor, spec)


@pytest.mark.django_db(transaction=True)
class TestIDORAcrossPlugins:
    """跨插件 IDOR：结算、状态推进与任务读取都受调用方身份与项目成员关系约束。"""

    def test_cross_user_cannot_settle_others_job(self, stack_ready):
        """用户 B 不能结算用户 A 的任务：结算要求调用方为 training-scheduler。"""
        user_a = 8001
        project, exp, env = _factories(user_id=user_a)
        submission = _submit(
            user_id=user_a, project=project, experiment=exp, env_version=env,
        )

        exceptions = _exceptions()
        with pytest.raises(exceptions.CrossPluginAuthzError):
            _settlement().SettlementService.settle(
                caller_plugin_id='training-agent-optimizer',
                actor=_dtos().ActorContext(user_id=8002, username='b', is_superuser=False),
                job_id=submission.job_id,
                actual_gpu_hours=Decimal('1'),
                outcome='completed',
            )

    def test_cross_project_cannot_dispatch_via_job_update(self, stack_ready):
        """只有 training-scheduler/training-runner-* 能推进任务状态，其它插件被拒。"""
        user = 8010
        project, exp, env = _factories(user_id=user)
        submission = _submit(
            user_id=user, project=project, experiment=exp, env_version=env,
        )
        exceptions = _exceptions()
        with pytest.raises(exceptions.CrossPluginAuthzError):
            _job_query().update_state(
                caller_plugin_id='training-agent-optimizer',
                job_id=submission.job_id,
                new_state='allocating',
            )

    def test_agent_job_lookup_uses_actual_project_membership(self, stack_ready):
        """Agent 可查询所在项目任务，且无法列出或读取其他项目的实际任务。"""
        from src.apps.agent.tools.base import ToolContext
        from src.apps.agent.tools.registry import find_tool
        from src.apps.user_manager.models import User

        viewer = User.objects.create(userName="training-viewer", passwordSalt=uuid.uuid4().hex)
        owner = User.objects.create(userName="training-other-owner", passwordSalt=uuid.uuid4().hex)
        visible_project, visible_experiment, visible_environment = _factories(user_id=viewer.pk)
        hidden_project, hidden_experiment, hidden_environment = _factories(user_id=owner.pk)
        visible_job = _submit(
            user_id=viewer.pk, project=visible_project, experiment=visible_experiment,
            env_version=visible_environment,
        )
        hidden_job = _submit(
            user_id=owner.pk, project=hidden_project, experiment=hidden_experiment,
            env_version=hidden_environment,
        )

        context = ToolContext(user=viewer, user_id=viewer.pk, username=viewer.userName)
        list_jobs = find_tool("training.list_jobs").spec.handler
        describe_job = find_tool("training.describe_job").spec.handler
        visible = list_jobs({"project_id": str(visible_project.pk)}, context)
        assert [job["id"] for job in visible["jobs"]] == [str(visible_job.job_id)]
        hidden = list_jobs({"project_id": str(hidden_project.pk)}, context)
        assert hidden == {"success": True, "jobs": []}
        denied = describe_job({"job_id": str(hidden_job.job_id)}, context)
        assert denied["outcome"] == "failed"
        assert "job" not in denied


@pytest.mark.django_db(transaction=True)
class TestApprovalGating:
    """审批门控：危险操作在审批未通过或服务不可用时都不得真正落地。"""

    def test_delete_project_without_approval_blocked(self, stack_ready, monkeypatch):
        """审批返回 pending 时删除项目返回 pending_approval 状态，项目未被删除。"""
        approval_gate = _approval_gate()

        def fake_request_approval(**kwargs):
            """桩化审批请求，始终返回待审批决策。"""
            return approval_gate.DecisionResult(
                status=approval_gate.STATUS_PENDING, approval_id='ap-1',
            )

        monkeypatch.setattr(approval_gate, 'request_approval', fake_request_approval)

        user = 8030
        project, _exp, _env = _factories(user_id=user)
        actor = _dtos().ActorContext(user_id=user, username='', is_superuser=False)

        # 走项目服务的 delete_project（内部调用 approval_gate）。
        # 项目模块内的局部导入别名也必须一并 monkeypatch。
        project_svc = _project_svc()
        monkeypatch.setattr(
            project_svc, 'request_approval' if hasattr(project_svc, 'request_approval')
            else 'request_approval',
            fake_request_approval,
            raising=False,
        )
        # 服务在函数体内做 `from .approval_gate import request_approval`，
        # 因此只需给源模块打补丁即可生效。

        result = project_svc.delete_project(actor, str(project.id))
        assert result['deleted'] is False
        assert result['state'] == 'pending_approval'

        Project = importlib.import_module('src.apps.plugin.core.database').PluginModelRegistry.get(
            'training-core', 'Project',
        )
        assert Project.objects.filter(id=project.id).exists()

    def test_delete_project_approval_circuit_breaker(self, stack_ready, monkeypatch):
        """审批服务异常或超时时门控返回 unavailable，删除落到 pending_approval_unavailable。"""
        approval_gate = _approval_gate()
        project_svc = _project_svc()

        def fake_request_approval(**kwargs):
            """桩化审批请求，模拟审批服务超时不可用。"""
            return approval_gate.DecisionResult(
                status=approval_gate.STATUS_UNAVAILABLE, approval_id='',
                reason='approval service timeout',
            )

        monkeypatch.setattr(approval_gate, 'request_approval', fake_request_approval)

        user = 8031
        project, _exp, _env = _factories(user_id=user)
        actor = _dtos().ActorContext(user_id=user, username='', is_superuser=False)

        result = project_svc.delete_project(actor, str(project.id))
        assert result['deleted'] is False
        assert result['state'] == 'pending_approval_unavailable'

        Project = importlib.import_module('src.apps.plugin.core.database').PluginModelRegistry.get(
            'training-core', 'Project',
        )
        assert Project.objects.filter(id=project.id).exists()

    def test_agent_delete_project_uses_domain_approval(self, stack_ready, monkeypatch):
        """Agent 删除项目走 training-core 领域审批，不会直接删除。"""
        from unittest.mock import MagicMock
        import importlib

        hooks = _load_plugin_module('training-core', 'agent_optimizer/hooks')
        write_adapter = importlib.import_module(
            'plugins.training-core.backend.agent_optimizer.adapters.training_write'
        )
        plugin = MagicMock()
        captured: list[tuple] = []
        monkeypatch.setattr(hooks, 'get_plugin', lambda _plugin_id: plugin)
        monkeypatch.setattr(
            write_adapter,
            '_call_core',
            lambda api_name, **kwargs: captured.append((api_name, kwargs)) or {
                'deleted': False,
                'state': 'pending_approval',
                'approval_id': 'approval-1',
            },
        )
        result = hooks.invoke_operation({
            'operation_id': 'training.delete_project',
            'args': {'project_id': '00000000-0000-4000-8000-000000000001'},
            'actor_context': {'user_id': 8040, 'project_id': 1},
        })
        assert result['success'] is False
        assert result['status'] == 'pending_approval'
        assert captured and captured[0][0] == 'training.project.delete'

    def test_agent_write_operation_routes_to_approval_adapter(self, stack_ready):
        """已注册的 Agent 写操作会路由到带审批门控的适配器。"""
        hooks = _load_plugin_module('training-core', 'agent_optimizer/hooks')
        result = hooks.invoke_operation({
            'operation_id': 'training.submit_job',
            'args': {'project_id': '1', 'name': 'security-matrix'},
            'actor_context': {'user_id': 8040, 'project_id': 1},
        })
        assert result.get('error') not in {
            'unknown operation: training.submit_job',
            'unknown_field',
        }


@pytest.mark.django_db(transaction=True)
class TestCallerPluginIdEnforcement:
    """跨插件 API 的调用方插件 id 白名单强制校验。"""

    def test_caller_plugin_id_enforcement_on_settle(self, stack_ready):
        """只有 training-scheduler 可以调用结算接口。"""
        exceptions = _exceptions()
        for bad_caller in ('', 'agent-core', 'training-runner-docker', 'random-plugin'):
            with pytest.raises(exceptions.CrossPluginAuthzError):
                _settlement().SettlementService.settle(
                    caller_plugin_id=bad_caller,
                    actor=_dtos().ActorContext(user_id=1, username='', is_superuser=False),
                    job_id=str(uuid.uuid4()),
                    actual_gpu_hours=Decimal('0'),
                    outcome='completed',
                )

    def test_caller_plugin_id_enforcement_on_update_state(self, stack_ready):
        """状态更新要求调用方属于 {scheduler, runner-*}，agent 与空值被拒。"""
        exceptions = _exceptions()
        for bad_caller in ('', 'agent-core', 'training-agent-optimizer'):
            with pytest.raises(exceptions.CrossPluginAuthzError):
                _job_query().update_state(
                    caller_plugin_id=bad_caller,
                    job_id=str(uuid.uuid4()),
                    new_state='running',
                )


@pytest.mark.django_db(transaction=True)
class TestContainerLabelInjection:
    """容器标签与环境变量按字面值存放，不产生命令替换或 shell 求值。"""

    def test_job_id_hint_uses_literal_value_no_shell_escape(self, stack_ready):
        """labels 与 env_vars 以字面值保存 job_id，不做命令替换与 shell 求值。"""
        docker_spec = _load_plugin_module('training-runner-docker', 'services/docker_spec')
        plugin_ports = importlib.import_module('src.apps.plugin.ports.workload_runner')

        evil_job_id = str(uuid.uuid4())
        job = plugin_ports.JobSpecForRunner(
            job_id=evil_job_id,
            project_id='proj-test',
            env_preset_version_spec={
                'kind': 'docker',
                'docker_image': 'pytorch/pytorch:2.1.0-cuda12-runtime',
            },
            entrypoint='/bin/true',
            args=(),
            env_vars=(),
            working_dir='/',
            timeout_seconds=10,
            repro_bundle={},
            dataset_version_refs=(),
        )
        alloc = plugin_ports.GpuAllocationForRunner(
            job_id=evil_job_id,
            assignments=(plugin_ports.NodeGpuAssignment(
                node_uuid='node-X', gpu_indices=(0,), rendezvous=None,
            ),),
        )
        spec = docker_spec.build_docker_run_spec(job, alloc)
        payload = spec.to_node_payload()

        labels = payload.get('labels') or {}
        assert labels.get('sm.training.job_id') == evil_job_id

        env_pairs = payload.get('env') or []
        sm_env_values = []
        for item in env_pairs:
            if isinstance(item, dict) and item.get('key') == 'SM_TRAINING_JOB_ID':
                sm_env_values.append(item.get('value', ''))
        assert evil_job_id in sm_env_values

        for v in sm_env_values + [labels.get('sm.training.job_id', '')]:
            assert '$(' not in str(v)
            assert '${' not in str(v)
            assert '`' not in str(v)


class TestSandboxBoundary:
    """沙箱边界：runner 插件不得触碰 training-core 的模型内部实现。"""

    def test_runner_cannot_modify_training_core_models_directly(self):
        """静态检查：runner-docker 后端代码不得导入 training-core 模型或读取其注册表。"""
        runner_dir = Path('plugins/training-runner-docker/backend')
        offending = []
        for py in runner_dir.rglob('*.py'):
            text = py.read_text(encoding='utf-8')
            if re.search(r'from\s+plugins\.training-core\.backend\.models', text):
                offending.append(str(py))
            if re.search(r'plugins\.training-core\.backend\.models', text):
                offending.append(str(py))
            if re.search(r'PluginModelRegistry\.get\(\s*[\'"]training-core[\'"]', text):
                offending.append(str(py))
        assert not offending, (
            f'training-runner-docker leaks training-core internals: {offending}'
        )


@pytest.mark.django_db(transaction=True)
class TestResourcePoolOverflowDefense:
    """资源池超额防御：用户额度不限制时项目池上限仍然生效。"""

    def test_user_pool_unlimited_does_not_skip_project_pool_check(self, stack_ready):
        """用户额度为不限量（None）但项目池仅 10 GPU 小时时，100 GPU 小时的申请被拒。"""
        user = 8050
        project, exp, env = _factories(user_id=user, pool_total='10')

        exceptions = _exceptions()
        with pytest.raises(exceptions.InsufficientProjectQuota):
            _submit(
                user_id=user, project=project, experiment=exp, env_version=env,
                gpu_count=100, runtime_seconds=3600,
            )

    def test_over_committed_blocks_new_submission(self, stack_ready):
        """项目处于超额状态时拒绝新的任务提交。"""
        user = 8051
        project, exp, env = _factories(user_id=user, over_committed=True)
        exceptions = _exceptions()
        with pytest.raises(exceptions.OverCommittedError):
            _submit(
                user_id=user, project=project, experiment=exp, env_version=env,
                gpu_count=1, runtime_seconds=3600,
            )


class TestOutboxTamperDefense:
    """Outbox 篡改防御：发布标记只能由发布器写入。"""

    def test_outbox_events_only_marked_published_via_publisher(self):
        """静态检查：只有 outbox 发布器会把事件标记为 published=True。"""
        services_dir = Path('plugins/training-core/backend/services')
        offending = []
        for py in services_dir.rglob('*.py'):
            if py.name == 'outbox.py':
                continue
            text = py.read_text(encoding='utf-8')
            # 检测对 JobOutboxEvent 的 `published=True` 赋值 / 更新。
            if re.search(r'JobOutboxEvent[^\n]*\bpublished\s*=\s*True', text):
                offending.append(str(py))
            if re.search(r'\.update\([^)]*published\s*=\s*True', text):
                offending.append(str(py))
        assert not offending, (
            f'outbox publish flag written outside outbox publisher: {offending}'
        )


@pytest.mark.django_db(transaction=True)
class TestDisableMatrix:
    """插件禁用矩阵：可选插件被禁用后核心训练链路仍可用。"""

    def test_disabling_agent_optimizer_does_not_break_training_e2e(self, stack_ready):
        """training-agent-optimizer 为可选插件，禁用后提交与结算仍正常工作。"""
        manager = stack_ready
        from src.apps.plugin.models import Plugin as PluginModel

        if manager.registry.get_plugin('training-agent-optimizer') is not None:
            try:
                manager.unload_plugin('training-agent-optimizer', enforce_dependents=False)
            except Exception:
                pass
            PluginModel.objects.filter(name='training-agent-optimizer').update(status='disabled')

        try:
            user = 8060
            project, exp, env = _factories(user_id=user)
            submission = _submit(
                user_id=user, project=project, experiment=exp, env_version=env,
            )
            with F.sdk_call_context(
                caller_plugin_id='training-scheduler',
                target_plugin_id='training-core',
                capability='plugin.api',
                callable_name='training.budget.settle',
            ):
                result = _settlement().SettlementService.settle(
                    caller_plugin_id='training-scheduler',
                    actor=_dtos().ActorContext(user_id=user, username='', is_superuser=False),
                    job_id=submission.job_id,
                    actual_gpu_hours=Decimal('0.5'),
                    outcome='completed',
                )
            assert result.settled is True
        finally:
            # 恢复该插件，避免影响本模块后续测试。
            try:
                manager.enable_plugin(
                    'training-agent-optimizer',
                    confirm_sandbox_disable=True,
                    enable_dependencies=True,
                )
            except Exception:
                pass


@pytest.mark.django_db(transaction=True)
class TestPluginApiIDOR:
    """插件 API 的 actor 身份校验：匿名与非项目成员都读不到任务。"""

    def test_anonymous_actor_rejected_on_job_get(self, stack_ready):
        """空 actor_context 调用任务查询接口以 IDORError 拒绝，调度器必须给出真实 actor。"""
        user = 8070
        project, exp, env = _factories(user_id=user)
        submission = _submit(
            user_id=user, project=project, experiment=exp, env_version=env,
        )
        exceptions = _exceptions()
        with pytest.raises(exceptions.IDORError):
            _job_query().get_job(
                _dtos().ActorContext(user_id=0, username='', is_superuser=False),
                submission.job_id,
            )

    def test_non_member_cannot_get_job(self, stack_ready):
        """非项目成员的其他用户读不到任务 DTO。"""
        owner = 8071
        outsider = 8072
        project, exp, env = _factories(user_id=owner)
        submission = _submit(
            user_id=owner, project=project, experiment=exp, env_version=env,
        )
        exceptions = _exceptions()
        with pytest.raises(exceptions.IDORError):
            _job_query().get_job(
                _dtos().ActorContext(user_id=outsider, username='', is_superuser=False),
                submission.job_id,
            )
