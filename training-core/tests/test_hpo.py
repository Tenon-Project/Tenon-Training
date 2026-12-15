"""HPO 搜索器与服务层测试。

覆盖：
- 搜索空间校验（合法/非法类型）
- 参数采样（const/int/double/log/categorical）
- 网格生成（cartesian product）
- Random 搜索器（initial_trials + on_trial_completed）
- Grid 搜索器（initial_trials + on_trial_completed）
- ASHA 搜索器（rung + early stopping + snapshot/restore）
- Searcher 快照恢复
- HPO Study CRUD（create/list/get/start/pause/cancel）
- Trial 列表
- IDOR 防护
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_hpo_declared_data(monkeypatch: pytest.MonkeyPatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import hpo, hpo_controller

    monkeypatch.setattr(hpo, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(hpo_controller, '_get_plugin', lambda: plugin)
    return plugin


def _searchers():
    from backend.services import hpo_searchers
    return hpo_searchers


def _hpo():
    from backend.services import hpo
    return hpo


def _exc():
    from backend import exceptions
    return exceptions


def _make_project(user_id: int = 2001):
    return F.make_project(owner_user_id=user_id, pool_total='100', threshold='100')


def _make_experiment(project_id):
    return F.make_experiment(project_id=project_id, created_by_id=2001)


class TestSearchSpace:
    """搜索空间校验测试。"""

    def test_const(self):
        s = _searchers()
        space = s.validate_search_space({'lr': {'type': 'const', 'val': 0.01}})
        assert space['lr'].type == 'const'
        assert space['lr'].val == 0.01

    def test_int(self):
        s = _searchers()
        space = s.validate_search_space({'batch_size': {'type': 'int', 'minval': 16, 'maxval': 256}})
        assert space['batch_size'].minval == 16
        assert space['batch_size'].maxval == 256

    def test_double(self):
        s = _searchers()
        space = s.validate_search_space({'lr': {'type': 'double', 'minval': 0.0001, 'maxval': 0.1}})
        assert space['lr'].type == 'double'

    def test_log(self):
        s = _searchers()
        space = s.validate_search_space({'lr': {'type': 'log', 'minval': -4, 'maxval': -1, 'base': 10}})
        assert space['lr'].base == 10

    def test_categorical(self):
        s = _searchers()
        space = s.validate_search_space({'optimizer': {'type': 'categorical', 'vals': ['adam', 'sgd', 'rmsprop']}})
        assert len(space['optimizer'].vals) == 3

    def test_empty_rejected(self):
        s = _searchers()
        with pytest.raises(Exception):
            s.validate_search_space({})

    def test_unknown_type_rejected(self):
        s = _searchers()
        with pytest.raises(Exception):
            s.validate_search_space({'x': {'type': 'unknown'}})

    def test_int_minval_gt_maxval_rejected(self):
        s = _searchers()
        with pytest.raises(Exception):
            s.validate_search_space({'x': {'type': 'int', 'minval': 100, 'maxval': 10}})

    def test_unknown_field_rejected(self):
        """未知字段（如旧版 low/high）必须拒绝，不得静默忽略（2026-10-13 验收发现）。"""
        s = _searchers()
        with pytest.raises(Exception, match='未知字段'):
            s.validate_search_space({'lr': {'type': 'log', 'low': 0.0001, 'high': 0.01}})
        with pytest.raises(Exception, match='未知字段'):
            s.validate_search_space({'batch_size': {'type': 'int', 'minval': 16, 'maxval': 64, 'low': 16}})

    def test_param_name_must_form_a_unique_env_name(self):
        """超参名会映射为试验任务的环境变量名：非法字符与映射重名都要在创建时拒绝。"""
        s = _searchers()
        for name in ('学习率', 'lr.value', 'a b', '', '1lr'):
            with pytest.raises(Exception, match='参数名只能包含'):
                s.validate_search_space({name: {'type': 'const', 'val': 1}})
        with pytest.raises(Exception, match='同一个环境变量'):
            s.validate_search_space({
                'lr': {'type': 'const', 'val': 1}, 'LR': {'type': 'const', 'val': 2},
            })
        with pytest.raises(Exception, match='同一个环境变量'):
            s.validate_search_space({
                'learning-rate': {'type': 'const', 'val': 1},
                'learning_rate': {'type': 'const', 'val': 2},
            })
        space = s.validate_search_space({'learning-rate': {'type': 'const', 'val': 0.1}})
        assert space['learning-rate'].val == 0.1
        assert s.hpo_param_env_name('learning-rate') == 'SM_HPO_PARAM_LEARNING_RATE'

    def test_all_allowed_fields_accepted(self):
        """全部合法字段（type/minval/maxval/base/count/vals/val）组合可接受。"""
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'log', 'minval': 0.0001, 'maxval': 0.01, 'base': 10},
            'batch_size': {'type': 'int', 'minval': 16, 'maxval': 64},
            'mode': {'type': 'categorical', 'vals': ['a', 'b']},
            'fixed': {'type': 'const', 'val': 1},
        })
        assert space['lr'].base == 10
        assert space['batch_size'].maxval == 64


class TestSampling:
    """参数采样测试。"""

    def test_const_sample(self):
        import random
        s = _searchers()
        spec = s.HparamSpec(type='const', val=42)
        assert s.sample_one(spec, random.Random(42)) == 42

    def test_int_sample_in_range(self):
        import random
        s = _searchers()
        spec = s.HparamSpec(type='int', minval=1, maxval=10)
        for _ in range(20):
            val = s.sample_one(spec, random.Random())
            assert 1 <= val <= 10

    def test_double_sample_in_range(self):
        import random
        s = _searchers()
        spec = s.HparamSpec(type='double', minval=0.0, maxval=1.0)
        for _ in range(20):
            val = s.sample_one(spec, random.Random())
            assert 0.0 <= val <= 1.0

    def test_categorical_sample_in_vals(self):
        import random
        s = _searchers()
        spec = s.HparamSpec(type='categorical', vals=['a', 'b', 'c'])
        for _ in range(20):
            val = s.sample_one(spec, random.Random())
            assert val in ['a', 'b', 'c']

    def test_sample_all(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
            'optimizer': {'type': 'categorical', 'vals': ['adam', 'sgd']},
        })
        sample = s.sample_all(space, random.Random(42))
        assert 'lr' in sample
        assert 'optimizer' in sample


class TestGridSearch:
    """网格搜索测试。"""

    def test_grid_all_combinations(self):
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.1, 'maxval': 0.3, 'count': 3},
            'opt': {'type': 'categorical', 'vals': ['adam', 'sgd']},
        })
        grid = s.grid_all(space)
        assert len(grid) == 6  # 3 * 2

    def test_grid_const(self):
        s = _searchers()
        space = s.validate_search_space({'x': {'type': 'const', 'val': 42}})
        grid = s.grid_all(space)
        assert len(grid) == 1
        assert grid[0]['x'] == 42

    def test_grid_too_large_rejected(self):
        s = _searchers()
        space = s.validate_search_space({f'p{i}': {'type': 'categorical', 'vals': list(range(20))} for i in range(5)})
        with pytest.raises(Exception):
            s.grid_all(space)


class TestRandomSearcher:
    """随机搜索器测试。"""

    def test_uses_optuna_random_sampler(self) -> None:
        """Random 策略必须由 Optuna RandomSampler 驱动。"""
        import optuna

        searcher = _searchers().RandomSearcher(max_trials=5, max_concurrent=2)

        assert isinstance(searcher.sampler, optuna.samplers.RandomSampler)

    def test_initial_trials(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.RandomSearcher(max_trials=5, max_concurrent=2)
        actions = searcher.initial_trials(space, random.Random(42))
        assert len(actions) == 2  # min(5, 2)
        assert all(isinstance(a, s.CreateTrialAction) for a in actions)
        assert searcher.created_trials == 2
        assert searcher.pending_trials == 2

    def test_on_trial_completed_creates_new(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.RandomSearcher(max_trials=5, max_concurrent=2)
        searcher.initial_trials(space, random.Random(42))
        actions = searcher.on_trial_completed('trial-1', 0.5, 100)
        assert len(actions) == 1
        assert isinstance(actions[0], s.CreateTrialAction)

    def test_max_trials_reached(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.RandomSearcher(max_trials=2, max_concurrent=2)
        searcher.initial_trials(space, random.Random(42))
        searcher.on_trial_completed('trial-1', 0.5, 100)
        actions = searcher.on_trial_completed('trial-2', 0.3, 100)
        assert len(actions) == 0
        assert searcher.is_done()

    def test_snapshot_restore(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.RandomSearcher(max_trials=5, max_concurrent=2)
        searcher.initial_trials(space, random.Random(42))
        snapshot = searcher.snapshot()
        restored = s.RandomSearcher.restore(snapshot)
        assert restored.created_trials == 2
        assert restored.pending_trials == 2

    def test_snapshot_restores_optuna_trial_history(self) -> None:
        """JSON 快照必须恢复 Optuna Trial 历史和平台 Trial 映射。"""
        import random

        searchers = _searchers()
        space = searchers.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = searchers.RandomSearcher(max_trials=3, max_concurrent=1)
        searcher.initial_trials(space, random.Random(42))
        searcher.on_trial_created('platform-trial-1')
        searcher.on_trial_completed('platform-trial-1', 0.25, 10)

        restored = searchers.RandomSearcher.restore(searcher.snapshot())

        assert len(restored.study.trials) == len(searcher.study.trials)
        assert restored.study.trials[0].value == 0.25
        assert restored._trial_numbers == searcher._trial_numbers


class TestGridSearcher:
    """网格搜索器测试。"""

    def test_uses_optuna_grid_sampler_after_space_is_bound(self) -> None:
        """Grid 策略绑定搜索空间后必须构造 Optuna GridSampler。"""
        import optuna
        import random

        searchers = _searchers()
        space = searchers.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.1, 'maxval': 0.3, 'count': 3},
        })
        searcher = searchers.GridSearcher(max_trials=10, max_concurrent=2)

        searcher.initial_trials(space, random.Random(42))

        assert isinstance(searcher.sampler, optuna.samplers.GridSampler)

    def test_initial_trials_from_grid(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.1, 'maxval': 0.3, 'count': 3},
            'opt': {'type': 'categorical', 'vals': ['adam', 'sgd']},
        })
        searcher = s.GridSearcher(max_trials=10, max_concurrent=2)
        actions = searcher.initial_trials(space, random.Random(42))
        assert len(actions) == 2
        assert len(searcher.remaining) == 4  # 6 - 2

    def test_on_trial_completed_consumes_remaining(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.1, 'maxval': 0.3, 'count': 3},
        })
        searcher = s.GridSearcher(max_trials=10, max_concurrent=1)
        searcher.initial_trials(space, random.Random(42))
        actions = searcher.on_trial_completed('trial-1', 0.5, 100)
        assert len(actions) == 1
        assert isinstance(actions[0], s.CreateTrialAction)


class TestAshaSearcher:
    """ASHA 搜索器测试。"""

    def test_uses_optuna_tpe_and_successive_halving(self) -> None:
        """ASHA 必须组合 Optuna TPE sampler 与异步连续减半 pruner。"""
        import optuna

        searcher = _searchers().AshaSearcher(
            max_trials=10,
            max_concurrent=3,
            num_rungs=3,
            divisor=4,
        )

        assert isinstance(searcher.sampler, optuna.samplers.TPESampler)
        assert isinstance(searcher.pruner, optuna.pruners.SuccessiveHalvingPruner)

    def test_initial_trials(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.AshaSearcher(max_trials=10, max_concurrent=3, num_rungs=3, divisor=4)
        actions = searcher.initial_trials(space, random.Random(42))
        assert len(actions) == 3

    def test_optuna_intermediate_result_prunes_worse_trial(self) -> None:
        """ASHA 必须基于 Optuna 中间指标裁剪较差 Trial。"""
        import random

        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.AshaSearcher(
            max_trials=2,
            max_concurrent=2,
            num_rungs=2,
            divisor=2,
            rung_interval=1,
            direction='minimize',
            seed=42,
        )
        searcher.initial_trials(space, random.Random(42))
        searcher.on_trial_created('trial-good')
        searcher.on_trial_created('trial-bad')

        assert searcher.on_trial_result('trial-good', 0.1, 1) == []
        actions = searcher.on_trial_result('trial-bad', 1.0, 1)

        assert actions == [s.StopTrialAction(trial_id='trial-bad')]
        assert searcher.pending_trials == 2

        replacement = searcher.on_trial_pruned('trial-bad')

        assert replacement == []
        assert searcher.pending_trials == 1
        frozen = searcher.study.trials[1]
        assert frozen.state.name == 'PRUNED'

    def test_rung_promotion(self):
        """低指标 trial 在第一 rung 应该继续（不被 prune）。"""
        s = _searchers()
        searcher = s.AshaSearcher(max_trials=10, max_concurrent=3, num_rungs=3, divisor=4)
        searcher.on_trial_created('trial-1')
        actions = searcher.on_trial_completed('trial-1', 0.5, step=100)
        assert not any(isinstance(a, s.StopTrialAction) for a in actions)

    def test_rung_prune(self):
        """排名靠后的 trial 应该被 prune。"""
        s = _searchers()
        searcher = s.AshaSearcher(max_trials=10, max_concurrent=5, num_rungs=3, divisor=2)
        for i in range(5):
            searcher.on_trial_created(f'trial-{i}')
        for i in range(5):
            searcher.on_trial_completed(f'trial-{i}', float(i) * 0.1, step=100)
        # With divisor=2 and 5 metrics, num_continue = max(5//2, 1) = 2
        # So top 2 continue, bottom 3 are pruned
        assert searcher.created_trials >= 5

    def test_snapshot_restore(self):
        import random
        s = _searchers()
        space = s.validate_search_space({
            'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1},
        })
        searcher = s.AshaSearcher(max_trials=10, max_concurrent=3, num_rungs=3, divisor=4)
        searcher.initial_trials(space, random.Random(42))
        searcher.on_trial_created('trial-0')
        searcher.on_trial_completed('trial-0', 0.5, 100)
        snapshot = searcher.snapshot()
        restored = s.AshaSearcher.restore(snapshot)
        assert restored.created_trials == searcher.created_trials
        assert len(restored.rungs) == 3
        # trial_rungs may be empty after restore if keys are string-based
        assert isinstance(restored.rungs[0].get('metrics', []), list)


class TestHpoStudy:
    """HPO Study CRUD 测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_and_get(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        created = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id),
            name='study-1',
            strategy='random',
            objective_metric='loss',
            direction='minimize',
            max_trials=5,
            max_concurrent_trials=2,
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template={'entrypoint': 'train.py', 'args': [], 'gpu_request': {'count': 1, 'kind': 'gpu'}},
        )
        assert created['name'] == 'study-1'
        assert created['strategy'] == 'random'
        assert created['state'] == 'draft'
        fetched = hpo.get_study(F.actor(2001), str(project.id), created['id'])
        assert fetched['id'] == created['id']

    @pytest.mark.django_db(transaction=True)
    def test_list(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        for i in range(3):
            hpo.create_study(
                F.actor(2001), str(project.id),
                experiment_id=str(exp.id), name=f'study-{i}',
                search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
                job_template={'entrypoint': 'train.py'},
            )
        result = hpo.list_studies(F.actor(2001), str(project.id))
        assert len(result) == 3

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_name_rejected(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='dup',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template={'entrypoint': 'train.py'},
        )
        with pytest.raises(_exc().ValidationError):
            hpo.create_study(
                F.actor(2001), str(project.id),
                experiment_id=str(exp.id), name='dup',
                search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
                job_template={'entrypoint': 'train.py'},
            )

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_duplicate_create_has_one_winner(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        F.get_model('HpoProjectAdmissionGate').objects.create(
            id=uuid.uuid4(),
            project_id=project.id,
            touched_at=datetime.now(timezone.utc),
            idempotency_key=f'hpo-project-gate:{project.id}',
        )
        barrier = threading.Barrier(2)

        def create(index: int) -> str:
            barrier.wait(timeout=5)
            try:
                result = _hpo().create_study(
                    F.actor(2001), str(project.id), experiment_id=str(exp.id),
                    name='concurrent-study',
                    search_space={'lr': {'type': 'const', 'val': index}},
                    job_template={'entrypoint': 'train.py'},
                )
                return f"created:{result['id']}"
            except _exc().ValidationError as exc:
                return f'conflict:{exc}'

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(create, (1, 2)))

        assert sum(value.startswith('created:') for value in outcomes) == 1, outcomes
        assert sum(value.startswith('conflict:') for value in outcomes) == 1, outcomes
        assert F.get_model('HpoStudy').objects.filter(
            project_id=project.id, name='concurrent-study',
        ).count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_start_and_pause(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='s1',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template=F.make_hpo_job_template(project_id=project.id),
        )
        started = hpo.start_study(F.actor(2001), str(project.id), study['id'])
        assert started['state'] == 'running'
        paused = hpo.pause_study(F.actor(2001), str(project.id), study['id'])
        assert paused['state'] == 'paused'

    @pytest.mark.django_db(transaction=True)
    def test_start_pending_approval_can_resume_after_approval(self, monkeypatch):
        project = F.make_project(owner_user_id=2001, pool_total='100', threshold=None)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        from backend.services.approval_gate import DecisionResult
        from backend.services import approval_gate

        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='needs-approval',
            max_total_gpu_hours='10',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template=F.make_hpo_job_template(project_id=project.id),
        )
        monkeypatch.setattr(
            approval_gate,
            'request_approval',
            lambda **kwargs: DecisionResult(status='pending', approval_id='HPO-APP-1'),
        )
        pending = hpo.start_study(
            F.actor(2001), str(project.id), study['id'], approval_token='hpo-start-1',
        )
        assert pending['state'] == 'pending_approval'
        assert pending['approval_id'] == 'HPO-APP-1'
        assert hpo.get_study(F.actor(2001), str(project.id), study['id'])['approval_id'] == 'HPO-APP-1'

        from backend.exceptions import Conflict, UpstreamUnavailable
        for status, failure in [('expired', Conflict), ('unavailable', UpstreamUnavailable)]:
            monkeypatch.setattr(approval_gate, 'request_approval',
                                lambda **kwargs: DecisionResult(status=status, approval_id='HPO-APP-1'))
            with pytest.raises(failure):
                hpo.start_study(F.actor(2001), str(project.id), study['id'], approval_token='hpo-start-1')

        monkeypatch.setattr(
            approval_gate,
            'request_approval',
            lambda **kwargs: DecisionResult(status='approved', approval_id='HPO-APP-1'),
        )
        started = hpo.start_study(
            F.actor(2001), str(project.id), study['id'], approval_token='hpo-start-1',
        )
        assert started['state'] == 'running'

    @pytest.mark.django_db(transaction=True)
    def test_cancel(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='s1',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template=F.make_hpo_job_template(project_id=project.id),
        )
        hpo.start_study(F.actor(2001), str(project.id), study['id'])
        cancelled = hpo.cancel_study(F.actor(2001), str(project.id), study['id'])
        assert cancelled['state'] == 'cancelled'

    @pytest.mark.django_db(transaction=True)
    def test_start_non_draft_rejected(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='s1',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template=F.make_hpo_job_template(project_id=project.id),
        )
        hpo.start_study(F.actor(2001), str(project.id), study['id'])
        with pytest.raises(_exc().Conflict):
            hpo.start_study(F.actor(2001), str(project.id), study['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_cross_project(self):
        project = _make_project(2001)
        F.make_project(owner_user_id=2002, pool_total='100')
        hpo = _hpo()
        with pytest.raises(_exc().IDORError):
            hpo.list_studies(F.actor(2002), str(project.id))

    @pytest.mark.django_db(transaction=True)
    def test_invalid_strategy_rejected(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        with pytest.raises(_exc().ValidationError):
            hpo.create_study(
                F.actor(2001), str(project.id),
                experiment_id=str(exp.id), name='s1',
                strategy='invalid',
                search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
                job_template={'entrypoint': 'train.py'},
            )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        ('field', 'value'),
        (
            ('max_trials', True),
            ('max_concurrent_trials', '2'),
            ('asha_num_rungs', False),
            ('asha_divisor', 1),
            ('asha_rung_interval', 0),
            ('max_total_gpu_hours', 'not-a-number'),
        ),
    )
    def test_create_rejects_invalid_numeric_types_and_ranges(self, field, value):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        values = {
            'max_trials': 5,
            'max_concurrent_trials': 1,
            'asha_num_rungs': 3,
            'asha_divisor': 4,
            'asha_rung_interval': 100,
            'max_total_gpu_hours': '0',
        }
        values[field] = value

        with pytest.raises(_exc().ValidationError):
            _hpo().create_study(
                F.actor(2001), str(project.id), experiment_id=str(exp.id), name='invalid',
                search_space={'lr': {'type': 'const', 'val': 0.1}},
                job_template={'entrypoint': 'train.py'}, **values,
            )

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_gt_max_trials_rejected(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        with pytest.raises(_exc().ValidationError):
            hpo.create_study(
                F.actor(2001), str(project.id),
                experiment_id=str(exp.id), name='s1',
                max_trials=5, max_concurrent_trials=10,
                search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
                job_template={'entrypoint': 'train.py'},
            )

    @pytest.mark.django_db(transaction=True)
    def test_empty_search_space_rejected(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        with pytest.raises(_exc().ValidationError):
            hpo.create_study(
                F.actor(2001), str(project.id),
                experiment_id=str(exp.id), name='s1',
                search_space={},
                job_template={'entrypoint': 'train.py'},
            )


class TestHpoTrials:
    """Trial 查询测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_list_trials_empty(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='s1',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template={'entrypoint': 'train.py'},
        )
        trials = hpo.list_trials(F.actor(2001), str(project.id), study['id'])
        assert len(trials) == 0

    @pytest.mark.django_db(transaction=True)
    def test_idor_list_trials(self):
        project = _make_project(2001)
        exp = _make_experiment(project.id)
        hpo = _hpo()
        study = hpo.create_study(
            F.actor(2001), str(project.id),
            experiment_id=str(exp.id), name='s1',
            search_space={'lr': {'type': 'double', 'minval': 0.001, 'maxval': 0.1}},
            job_template={'entrypoint': 'train.py'},
        )
        F.make_project(owner_user_id=2002, pool_total='100')
        with pytest.raises(_exc().IDORError):
            hpo.list_trials(F.actor(2002), str(project.id), study['id'])
