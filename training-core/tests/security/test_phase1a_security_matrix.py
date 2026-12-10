"""训练插件跨插件安全矩阵。

跨插件安全边界，单插件测试无法覆盖。
Every test asserts ONE specific security property.

Categories:
  IDOR across plugins
  Approval gating
  Caller-plugin-id enforcement on cross-plugin APIs
  Container-label injection (literal value, no shell escape)
  Sandbox boundary (runner must not import training-core models)
  Resource pool overflow defense
  Outbox tamper defense
  Disable matrix (agent-optimizer optional, docker-runner gating)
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
    """Return the live manager restored by the training-core DB fixture."""
    from src.apps.plugin.core.manager import plugin_manager

    return plugin_manager


# Helpers (defer importlib calls until inside a test where the module-scoped
# sys.path / sys.modules setup is stable).
def _settlement():
    return importlib.import_module('plugins.training-core.backend.services.settlement')


def _dtos():
    return importlib.import_module('plugins.training-core.backend.dtos')


def _submission():
    return importlib.import_module('plugins.training-core.backend.services.submission')


def _job_query():
    return importlib.import_module('plugins.training-core.backend.services.job_query')


def _project_svc():
    return importlib.import_module('plugins.training-core.backend.services.project')


def _approval_gate():
    return importlib.import_module('plugins.training-core.backend.services.approval_gate')


def _exceptions():
    return importlib.import_module('plugins.training-core.backend.exceptions')


def _factories(*, user_id: int, pool_total='100', over_committed=False):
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

    def test_cross_user_cannot_settle_others_job(self, stack_ready):
        """User B cannot settle User A's job: settle requires caller_plugin_id
        ='training-scheduler'. A direct call from any other plugin is rejected."""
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
        """Only training-scheduler/training-runner-* can advance job state.
        A direct caller from agent-optimizer is rejected by job_query.update_state."""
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

    def test_delete_project_without_approval_blocked(self, stack_ready, monkeypatch):
        """When the approval service returns 'pending', delete_project returns 202
        with state='pending_approval' — project NOT deleted."""
        approval_gate = _approval_gate()

        def fake_request_approval(**kwargs):
            return approval_gate.DecisionResult(
                status=approval_gate.STATUS_PENDING, approval_id='ap-1',
            )

        monkeypatch.setattr(approval_gate, 'request_approval', fake_request_approval)

        user = 8030
        project, _exp, _env = _factories(user_id=user)
        actor = _dtos().ActorContext(user_id=user, username='', is_superuser=False)

        # Use the project service's delete_project (which calls approval_gate).
        # We must monkeypatch the project module's local import alias too.
        project_svc = _project_svc()
        monkeypatch.setattr(
            project_svc, 'request_approval' if hasattr(project_svc, 'request_approval')
            else 'request_approval',
            fake_request_approval,
            raising=False,
        )
        # Service does `from .approval_gate import request_approval` inside the function,
        # so patching the source module is sufficient.

        result = project_svc.delete_project(actor, str(project.id))
        assert result['deleted'] is False
        assert result['state'] == 'pending_approval'

        Project = importlib.import_module('src.apps.plugin.core.database').PluginModelRegistry.get(
            'training-core', 'Project',
        )
        assert Project.objects.filter(id=project.id).exists()

    def test_delete_project_approval_circuit_breaker(self, stack_ready, monkeypatch):
        """When the approval service raises/timeouts, gate returns 'unavailable';
        delete returns 'pending_approval_unavailable' — NOT 500, NOT deleted."""
        approval_gate = _approval_gate()
        project_svc = _project_svc()

        def fake_request_approval(**kwargs):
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
        """Agent project deletion is routed through training-core approval."""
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
        """Registered writes reach the approval-gated adapter."""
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

    def test_caller_plugin_id_enforcement_on_settle(self, stack_ready):
        """Only training-scheduler may call settle."""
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
        """update_state requires caller in {scheduler, runner-*}; agent / empty rejected."""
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

    def test_job_id_hint_uses_literal_value_no_shell_escape(self, stack_ready):
        """labels and env_vars store job_id as a literal value; no command
        substitution, no shell evaluation. Tested via docker_spec direct call."""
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

    def test_runner_cannot_modify_training_core_models_directly(self):
        """Static check: runner-docker backend code must not import
        training-core models or call PluginModelRegistry.get('training-core', ...)."""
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

    def test_user_pool_unlimited_does_not_skip_project_pool_check(self, stack_ready):
        """User pool unlimited (None) but project pool is 10 GPU-hours total;
        a 100 GPU-hour job must be rejected with InsufficientProjectQuota."""
        user = 8050
        project, exp, env = _factories(user_id=user, pool_total='10')

        exceptions = _exceptions()
        with pytest.raises(exceptions.InsufficientProjectQuota):
            _submit(
                user_id=user, project=project, experiment=exp, env_version=env,
                gpu_count=100, runtime_seconds=3600,
            )

    def test_over_committed_blocks_new_submission(self, stack_ready):
        """When over_committed=True, new submissions are refused with
        OverCommittedError."""
        user = 8051
        project, exp, env = _factories(user_id=user, over_committed=True)
        exceptions = _exceptions()
        with pytest.raises(exceptions.OverCommittedError):
            _submit(
                user_id=user, project=project, experiment=exp, env_version=env,
                gpu_count=1, runtime_seconds=3600,
            )


class TestOutboxTamperDefense:

    def test_outbox_events_only_marked_published_via_publisher(self):
        """Static check: only outbox.publish_outbox_events_handler marks
        published=True. No other code path in training-core service modules
        does so."""
        services_dir = Path('plugins/training-core/backend/services')
        offending = []
        for py in services_dir.rglob('*.py'):
            if py.name == 'outbox.py':
                continue
            text = py.read_text(encoding='utf-8')
            # Detect `published=True` assignments / updates on JobOutboxEvent.
            if re.search(r'JobOutboxEvent[^\n]*\bpublished\s*=\s*True', text):
                offending.append(str(py))
            if re.search(r'\.update\([^)]*published\s*=\s*True', text):
                offending.append(str(py))
        assert not offending, (
            f'outbox publish flag written outside outbox publisher: {offending}'
        )


@pytest.mark.django_db(transaction=True)
class TestDisableMatrix:

    def test_disabling_agent_optimizer_does_not_break_training_e2e(self, stack_ready):
        """training-agent-optimizer is optional. Disabling it leaves the core
        4-plugin pipeline functional (submit + settle still work)."""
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
            # Restore for subsequent tests in this module.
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

    def test_anonymous_actor_rejected_on_job_get(self, stack_ready):
        """training.job.get with an empty actor_context is rejected with IDORError —
        scheduler must provide a real actor or a service principal."""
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
        """Another user (not a project member) cannot read the job DTO."""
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
