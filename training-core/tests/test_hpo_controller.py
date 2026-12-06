"""HPO Controller 集成测试。

覆盖 Trial -> TrainingJob 提交链路、budget 预检、并发控制、故障恢复。

测试链路：
  create_study + start_study -> hpo_controller_tick_handler
  -> _submit_trial_job -> SubmissionService.submit -> TrainingJob 创建
  -> tick 检查 job 状态 -> 收集指标 -> 完成/停止 trial
"""
from __future__ import annotations

import random
import uuid
from decimal import Decimal

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_hpo_declared_data(monkeypatch: pytest.MonkeyPatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import hpo, hpo_controller

    monkeypatch.setattr(hpo, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(hpo_controller, '_get_plugin', lambda: plugin)
    return plugin


def _hpo():
    """获取 HPO 服务模块。"""
    from backend.services import hpo
    return hpo


def _exc():
    """获取异常模块。"""
    from backend import exceptions
    return exceptions


def _make_full_study(*, max_trials=3, max_concurrent=1, max_gpu_hours='0', strategy='random',
                     search_space=None):
    """创建完整的 Study（含项目、实验、环境预设、用户池）。"""
    F.make_user_pool(user_id=301, total='100')
    project = F.make_project(owner_user_id=301, pool_total='100', threshold='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=301)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=301)
    space = search_space or {'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}}
    job_template = {
        'entrypoint': 'train.py',
        'args': [],
        'gpu_request': {'count': 1, 'kind': 'gpu'},
        'env_preset_version_id': str(env.id),
        'code_snapshot_id': F.make_hpo_job_template(project_id=project.id, created_by_id=301, environment_id=str(env.id))['code_snapshot_id'],
        'dataset_version_ids': [],
        'env_vars': {},
        'working_dir': '/workspace',
        'max_runtime_seconds': 3600,
    }
    hpo = _hpo()
    study = hpo.create_study(
        F.actor(301), str(project.id),
        experiment_id=str(exp.id),
        name=f'study-{str(project.id)[:8]}',
        strategy=strategy,
        objective_metric='loss',
        direction='minimize',
        max_trials=max_trials,
        max_concurrent_trials=max_concurrent,
        max_total_gpu_hours=str(max_gpu_hours),
        search_space=space,
        job_template=job_template,
    )
    return {
        'study': study,
        'project': project,
        'experiment': exp,
        'env': env,
        'actor': F.actor(301),
    }


class TestTrialJobSubmission:
    """Trial -> TrainingJob 提交链路测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_study_response_includes_real_trial_summary(self):
        """列表和详情摘要必须来自真实 Trial，而不是前端占位数据。"""
        setup = _make_full_study(max_trials=2, max_concurrent=1)
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])
        hpo.hpo_controller_tick_handler()
        trial = HpoTrial.objects.filter(study_id=setup['study']['id']).first()
        assert trial is not None
        HpoTrial.objects.filter(id=trial.id).update(
            state='completed', objective_value='0.25', pruned=False,
        )

        listed = hpo.list_studies(setup['actor'], str(setup['project'].id))
        assert listed[0]['trial_count'] == 1
        assert listed[0]['completed_trial_count'] == 1
        assert Decimal(str(listed[0]['best_objective_value'])) == Decimal('0.25')
        assert listed[0]['best_trial_no'] == int(trial.trial_no)

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_tick_submits_pending_trial_as_job(self):
        """controller tick 应将 pending 状态的 trial 转为 TrainingJob。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')
        TrainingJob = F.get_model('TrainingJob')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 第一次 tick：创建 initial trial 并提交为 TrainingJob
        result = hpo.hpo_controller_tick_handler()
        assert result['processed'] >= 1

        # 应有 1 个 trial，状态为 submitted（已被提交）
        trials = HpoTrial.objects.filter(study_id=setup['study']['id'])
        assert trials.count() == 1
        assert trials[0].state in ('submitted', 'running', 'completed', 'failed', 'cancelled')

        assert trials[0].job_id is not None
        assert str(trials[0].job_id) != ''

        job = TrainingJob.objects.get(id=trials[0].job_id)
        assert str(job.project_id) == str(setup['project'].id)
        assert str(job.code_snapshot_id) == setup['study']['job_template']['code_snapshot_id']
        assert str(job.env_preset_version_id) == setup['study']['job_template']['env_preset_version_id']

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_controller_persists_claim_before_processing_outside_transaction(self, monkeypatch):
        """控制器先持久 claim，外部编排不得运行在数据库事务内。"""
        from django.db import transaction

        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        observed: list[tuple[bool, bool]] = []

        def fake_process(study, *_args, **_kwargs):
            observed.append((
                transaction.get_connection().in_atomic_block,
                bool(study.controller_claim_id),
            ))
            return {
                'created': 0, '_snapshot': {'strategy': 'test'},
                '_study_state': 'running',
            }

        monkeypatch.setattr(hpo, '_process_study_tick', fake_process)

        result = hpo.hpo_controller_tick_handler()

        assert result['processed'] >= 1
        assert observed
        assert all(not in_atomic and claimed for in_atomic, claimed in observed)
        assert str(setup['study']['id']) in {
            item['study_id'] for item in result['studies']
        }

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_trial_params_injected_as_env_vars(self):
        """trial 的超参应作为 SM_HPO_PARAM_* 环境变量注入 TrainingJob。"""
        setup = _make_full_study(
            max_trials=1, max_concurrent=1,
            search_space={'lr': {'type': 'const', 'val': 0.01}},
        )
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')
        TrainingJob = F.get_model('TrainingJob')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 两次 tick：创建 + 提交
        hpo.hpo_controller_tick_handler()
        hpo.hpo_controller_tick_handler()

        trial = HpoTrial.objects.filter(study_id=setup['study']['id']).first()
        assert trial is not None
        assert trial.job_id is not None

        job = TrainingJob.objects.get(id=trial.job_id)
        env_vars = getattr(job, 'env_vars_json', {}) or {}
        assert 'SM_HPO_PARAM_LR' in env_vars
        assert env_vars['SM_HPO_PARAM_LR'] == '0.01'

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_trial_idempotency_key_prevents_duplicate_jobs(self):
        """同一 trial 的幂等键应防止重复提交 TrainingJob。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')
        TrainingJob = F.get_model('TrainingJob')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        for _ in range(5):
            hpo.hpo_controller_tick_handler()

        # 只应有 1 个 trial 和 1 个 job
        trials = HpoTrial.objects.filter(study_id=setup['study']['id'])
        assert trials.count() == 1
        jobs = TrainingJob.objects.filter(
            project_id=setup['project'].id,
        ).filter(id__in=[t.job_id for t in trials if t.job_id])
        assert jobs.count() <= 1

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_trial_link_failure_rolls_back_submitted_job(self, monkeypatch):
        """Trial 关联写入失败时，外层事务必须回滚新建 TrainingJob。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')
        HpoTrial = F.get_model('HpoTrial')
        TrainingJob = F.get_model('TrainingJob')
        study = HpoStudy.objects.get(id=setup['study']['id'])
        trial = hpo._create_trial_job(study, {'lr': 0.01}, 1, HpoTrial)
        assert trial is not None
        from src.apps.plugin.core.data_repository import PluginDataRepository
        original_update = PluginDataRepository._update

        def fail_link_update(repository, grant, request):
            if grant.name == 'HpoTrial' and request.payload.changes.get('job_id'):
                raise RuntimeError('trial link write failed')
            return original_update(repository, grant, request)

        monkeypatch.setattr(PluginDataRepository, '_update', fail_link_update)

        with pytest.raises(RuntimeError, match='trial link write failed'):
            hpo._submit_trial_job(study, trial, HpoTrial)

        assert TrainingJob.objects.filter(project_id=study.project_id).count() == 0
        persisted = HpoTrial.objects.get(id=trial.id)
        assert persisted.state == 'pending'
        assert persisted.job_id is None

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_create_and_submit_trial_rolls_back_trial_and_job_together(self, monkeypatch):
        """正常创建链关联失败时不得留下 pending Trial 或孤儿 TrainingJob。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')
        HpoTrial = F.get_model('HpoTrial')
        TrainingJob = F.get_model('TrainingJob')
        study = HpoStudy.objects.get(id=setup['study']['id'])
        from src.apps.plugin.core.data_repository import PluginDataRepository
        original_update = PluginDataRepository._update

        def fail_link_update(repository, grant, request):
            if grant.name == 'HpoTrial' and request.payload.changes.get('job_id'):
                raise RuntimeError('atomic trial link failed')
            return original_update(repository, grant, request)

        monkeypatch.setattr(PluginDataRepository, '_update', fail_link_update)

        with pytest.raises(RuntimeError, match='atomic trial link failed'):
            hpo._create_and_submit_trial_job(
                study,
                {'lr': 0.01},
                1,
                HpoTrial,
            )

        assert HpoTrial.objects.filter(study_id=study.id).count() == 0
        assert TrainingJob.objects.filter(project_id=study.project_id).count() == 0


class TestBudgetControl:
    """Budget 预检测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_budget_zero_means_no_limit(self):
        """max_total_gpu_hours=0 表示不限制预算。"""
        setup = _make_full_study(max_trials=2, max_concurrent=1, max_gpu_hours='0')
        hpo = _hpo()
        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # tick 不应因 budget 超限
        result = hpo.hpo_controller_tick_handler()
        study_result = result['studies'][0]['result']
        assert study_result.get('budget_exceeded') is False

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_budget_exceeded_completes_study(self):
        """超预算时应将 Study 标记为 completed。"""
        # 设一个极小的 budget，使第一次提交的 trial 就超限
        setup = _make_full_study(max_trials=5, max_concurrent=1, max_gpu_hours='0.0001')
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 第一次 tick：创建 trial + 提交（会预留 GPU 小时）
        hpo.hpo_controller_tick_handler()
        # 第二次 tick：提交 trial 后 budget 检查应触发
        hpo.hpo_controller_tick_handler()

        study = HpoStudy.objects.get(id=setup['study']['id'])
        # 超预算后 Study 应完成
        assert study.state == 'completed'

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_budget_check_excludes_cancelled_trials(self):
        """budget 计算应排除已取消的 trial，cancelled trial 不计入预算消耗。"""
        setup = _make_full_study(max_trials=2, max_concurrent=1, max_gpu_hours='0.0001')
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')
        from backend.services.hpo import _check_budget_exceeded

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 创建 trial + 提交
        hpo.hpo_controller_tick_handler()
        hpo.hpo_controller_tick_handler()

        # 手动取消 trial（模拟 trial 被 cancel_job 取消）
        HpoTrial.objects.filter(
            study_id=setup['study']['id'],
        ).update(state='cancelled')

        # budget 检查应排除 cancelled trial -> 不超限
        HpoStudy = F.get_model('HpoStudy')
        study = HpoStudy.objects.get(id=setup['study']['id'])
        exceeded = _check_budget_exceeded(study, HpoTrial)
        assert exceeded is False


class TestConcurrencyControl:
    """并发控制测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_max_concurrent_limits_active_trials(self):
        """max_concurrent_trials 应限制活跃 trial 数量。"""
        setup = _make_full_study(max_trials=5, max_concurrent=2)
        hpo = _hpo()
        HpoTrial = F.get_model('HpoTrial')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 第一次 tick：应创建 min(5, 2) = 2 个 trial
        hpo.hpo_controller_tick_handler()
        trials = HpoTrial.objects.filter(study_id=setup['study']['id'])
        assert trials.count() == 2

        # 活跃 trial 数应 <= 2
        active = trials.filter(state__in=('pending', 'submitted', 'running'))
        assert active.count() <= 2

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_concurrent_gt_max_trials_rejected(self):
        """max_concurrent_trials > max_trials 应被拒绝。"""
        with pytest.raises(_exc().ValidationError):
            _make_full_study(max_trials=1, max_concurrent=5)


class TestPruneCancellation:
    """ASHA 剪枝取消的身份、确认和失败恢复测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_stop_action_uses_study_creator_and_confirms_prune(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """取消成功后才标记 Trial pruned，并使用真实提交者身份。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1, strategy='asha')
        hpo = _hpo()
        from backend.services import hpo_searchers as searchers
        from backend.services import hpo_controller
        HpoStudy = F.get_model('HpoStudy')
        HpoTrial = F.get_model('HpoTrial')
        study = HpoStudy.objects.get(id=setup['study']['id'])
        trial = hpo._create_trial_job(study, {'lr': 0.01}, 1, HpoTrial)
        assert trial is not None
        job_id = uuid.uuid4()
        HpoTrial.objects.filter(id=trial.id).update(job_id=job_id, state='running')
        observed_actor_ids: list[int] = []

        def cancel_job(actor, _job_id: str) -> None:
            """记录剪枝取消所用 actor。"""
            observed_actor_ids.append(actor.user_id)

        monkeypatch.setattr(hpo_controller, 'cancel_job', cancel_job)
        searcher = searchers.AshaSearcher(max_trials=1, max_concurrent=1)
        searcher.created_trials = 1
        searcher.pending_trials = 1

        hpo._execute_actions(
            study,
            searcher,
            [searchers.StopTrialAction(trial_id=str(trial.id))],
            {},
            random.Random(42),
            HpoTrial,
        )

        trial = HpoTrial.objects.get(id=trial.id)
        assert observed_actor_ids == [301]
        assert trial.state == 'pruned'
        assert trial.pruned is True
        assert searcher.pending_trials == 0

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_stop_action_failure_keeps_trial_retryable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """取消失败时不得伪造终态，搜索器仍保留活跃计数。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1, strategy='asha')
        hpo = _hpo()
        from backend.services import hpo_searchers as searchers
        from backend.services import hpo_controller
        HpoStudy = F.get_model('HpoStudy')
        HpoTrial = F.get_model('HpoTrial')
        study = HpoStudy.objects.get(id=setup['study']['id'])
        trial = hpo._create_trial_job(study, {'lr': 0.01}, 1, HpoTrial)
        assert trial is not None
        job_id = uuid.uuid4()
        HpoTrial.objects.filter(id=trial.id).update(job_id=job_id, state='running')

        def cancel_job(_actor, _job_id: str) -> None:
            """模拟下游取消暂时失败。"""
            raise RuntimeError('runner unavailable')

        monkeypatch.setattr(hpo_controller, 'cancel_job', cancel_job)
        searcher = searchers.AshaSearcher(max_trials=1, max_concurrent=1)
        searcher.created_trials = 1
        searcher.pending_trials = 1

        hpo._execute_actions(
            study,
            searcher,
            [searchers.StopTrialAction(trial_id=str(trial.id))],
            {},
            random.Random(42),
            HpoTrial,
        )

        trial = HpoTrial.objects.get(id=trial.id)
        assert trial.state == 'running'
        assert trial.pruned is False
        assert searcher.pending_trials == 1


class TestFailureClassification:
    """Trial 失败分类测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_failed_job_classified_as_user_code(self):
        """TrainingJob state=failed 应分类为 user_code。"""
        from backend.services.hpo import _classify_trial_failure
        assert _classify_trial_failure('failed') == 'user_code'
        assert _classify_trial_failure('error') == 'user_code'

    @pytest.mark.django_db(transaction=True)
    def test_preempted_job_classified_as_resource(self):
        """TrainingJob state=preempted 应分类为 resource。"""
        from backend.services.hpo import _classify_trial_failure
        assert _classify_trial_failure('preempted') == 'resource'
        assert _classify_trial_failure('cancelled') == 'resource'
        assert _classify_trial_failure('timeout') == 'resource'
        assert _classify_trial_failure('killed') == 'resource'

    @pytest.mark.django_db(transaction=True)
    def test_unknown_state_classified_as_runner(self):
        """未知 job 状态应分类为 runner。"""
        from backend.services.hpo import _classify_trial_failure
        assert _classify_trial_failure('unknown_error') == 'runner'


class TestFaultRecovery:
    """故障恢复测试。"""

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_fresh_controller_claim_blocks_duplicate_tick(self):
        from datetime import datetime, timezone

        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')
        HpoControllerTick = F.get_model('HpoControllerTick')
        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])
        HpoStudy.objects.filter(id=setup['study']['id']).update(
            controller_claim_id='live-worker', controller_claimed_at=datetime.now(timezone.utc),
        )

        result = hpo.hpo_controller_tick_handler()

        assert result == {'processed': 0, 'studies': []}
        assert HpoControllerTick.objects.filter(study_id=setup['study']['id']).count() == 0
        assert HpoStudy.objects.get(id=setup['study']['id']).controller_claim_id == 'live-worker'

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_stale_controller_claim_is_recovered_and_released(self):
        from datetime import datetime, timedelta, timezone

        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')
        HpoControllerTick = F.get_model('HpoControllerTick')
        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])
        HpoStudy.objects.filter(id=setup['study']['id']).update(
            controller_claim_id='dead-worker',
            controller_claimed_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )

        result = hpo.hpo_controller_tick_handler()

        assert result['processed'] == 1
        assert HpoControllerTick.objects.filter(study_id=setup['study']['id']).count() == 1
        recovered = HpoStudy.objects.get(id=setup['study']['id'])
        assert recovered.controller_claim_id == ''
        assert recovered.controller_claimed_at is None

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_searcher_snapshot_persists_across_ticks(self):
        """Searcher 状态应通过 snapshot 持久化，跨 tick 恢复。"""
        setup = _make_full_study(max_trials=3, max_concurrent=1)
        hpo = _hpo()
        HpoSearcherSnapshot = F.get_model('HpoSearcherSnapshot')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        hpo.hpo_controller_tick_handler()
        snapshots = HpoSearcherSnapshot.objects.filter(study_id=setup['study']['id'])
        assert snapshots.count() == 1
        first_no = snapshots[0].snapshot_no
        first_state = snapshots[0].snapshot_json
        assert first_state['strategy'] == 'random'
        assert len(first_state['optuna_trials']) == 1
        assert first_state['trial_numbers']

        hpo.hpo_controller_tick_handler()
        snapshots = HpoSearcherSnapshot.objects.filter(study_id=setup['study']['id']).order_by('snapshot_no')
        assert snapshots.count() == 2
        assert snapshots[1].snapshot_no == first_no + 1

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_controller_tick_is_idempotent(self):
        """controller tick 应通过 HpoControllerTick 实现幂等。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoControllerTick = F.get_model('HpoControllerTick')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        hpo.hpo_controller_tick_handler()
        ticks_after_1 = HpoControllerTick.objects.filter(study_id=setup['study']['id']).count()
        assert ticks_after_1 == 1

        # 第二次 tick（应处理不同状态）
        hpo.hpo_controller_tick_handler()
        ticks_after_2 = HpoControllerTick.objects.filter(study_id=setup['study']['id']).count()
        assert ticks_after_2 == 2

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_crash_recovery_restores_searcher_state(self):
        """崩溃后从最新 snapshot 恢复 searcher 状态。"""
        setup = _make_full_study(max_trials=3, max_concurrent=1)
        hpo = _hpo()
        HpoSearcherSnapshot = F.get_model('HpoSearcherSnapshot')
        HpoTrial = F.get_model('HpoTrial')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        # 第一次 tick 创建 trial
        hpo.hpo_controller_tick_handler()
        trials_after_1 = HpoTrial.objects.filter(study_id=setup['study']['id']).count()
        assert trials_after_1 == 1

        # 第二次 tick 提交 trial（从 snapshot 恢复 searcher）
        hpo.hpo_controller_tick_handler()
        trials_after_2 = HpoTrial.objects.filter(study_id=setup['study']['id']).count()
        # 不应因恢复而重复创建 trial
        assert trials_after_2 == 1

        assert HpoSearcherSnapshot.objects.filter(study_id=setup['study']['id']).count() >= 2

    @pytest.mark.django_db(transaction=True, reset_sequences=True)
    def test_controller_tick_failure_marks_study_failed(self, monkeypatch):
        """controller tick 处理异常时应把 Study 落库为 failed。"""
        setup = _make_full_study(max_trials=1, max_concurrent=1)
        hpo = _hpo()
        HpoStudy = F.get_model('HpoStudy')

        hpo.start_study(setup['actor'], str(setup['project'].id), setup['study']['id'])

        def _raise_tick_failure(*args, **kwargs):
            """模拟搜索器恢复或提交链路异常。"""
            raise RuntimeError('searcher crashed')

        monkeypatch.setattr(hpo, '_process_study_tick', _raise_tick_failure)
        result = hpo.hpo_controller_tick_handler()

        study = HpoStudy.objects.get(id=setup['study']['id'])
        assert study.state == 'failed'
        assert result['studies'][0]['error'] == 'searcher crashed'


class TestForceDone:
    """force_done 机制测试。"""

    def test_force_done_makes_searcher_done(self):
        """force_done=True 时 is_done() 应返回 True。"""
        from backend.services.hpo_searchers import RandomSearcher, GridSearcher, AshaSearcher

        for cls in [RandomSearcher, GridSearcher, AshaSearcher]:
            searcher = cls(max_trials=10, max_concurrent=1)
            assert not searcher.is_done()
            searcher.force_done = True
            assert searcher.is_done(), f'{cls.__name__}.is_done() 应在 force_done=True 时返回 True'

    def test_force_done_persists_in_snapshot(self):
        """force_done 应在 snapshot/restore 中持久化。"""
        from backend.services.hpo_searchers import RandomSearcher, restore_searcher

        searcher = RandomSearcher(max_trials=5, max_concurrent=1)
        searcher.force_done = True
        snapshot = searcher.snapshot()
        assert snapshot.get('force_done') is True

        restored = restore_searcher(snapshot)
        assert restored.force_done is True
        assert restored.is_done()
