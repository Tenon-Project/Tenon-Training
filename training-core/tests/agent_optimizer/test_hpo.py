"""Tests for HPO (Hyperparameter Optimization) service."""

import math

import pytest

from backend.agent_optimizer.services.hpo import (
    ASHAConfig,
    CategoricalChoice,
    FloatRange,
    IntRange,
    SearchSpace,
    compute_asha_rungs,
    generate_grid_trials,
    generate_random_trials,
    propose_hpo_trials,
    should_promote_trial,
)


class TestIntRange:
    def test_creation(self):
        r = IntRange(low=1, high=10)
        assert r.low == 1
        assert r.high == 10
        assert r.log is False

    def test_log_scale(self):
        r = IntRange(low=1, high=100, log=True)
        assert r.log is True


class TestFloatRange:
    def test_creation(self):
        r = FloatRange(low=0.0, high=1.0)
        assert r.low == 0.0
        assert r.high == 1.0


class TestCategoricalChoice:
    def test_creation(self):
        c = CategoricalChoice(choices=('a', 'b', 'c'))
        assert len(c.choices) == 3


class TestGenerateRandomTrials:
    def test_generates_correct_count(self):
        space = SearchSpace(name='test', params={
            'lr': FloatRange(low=0.001, high=0.1),
            'batch_size': IntRange(low=16, high=128),
        })
        trials = generate_random_trials(space, num_trials=5, seed=42)
        assert len(trials) == 5
        for trial in trials:
            assert 'lr' in trial
            assert 'batch_size' in trial
            assert 0.001 <= trial['lr'] <= 0.1
            assert 16 <= trial['batch_size'] <= 128

    def test_categorical_sampling(self):
        space = SearchSpace(name='test', params={
            'optimizer': CategoricalChoice(choices=('sgd', 'adam', 'rmsprop')),
        })
        trials = generate_random_trials(space, num_trials=10, seed=42)
        assert len(trials) == 10
        for trial in trials:
            assert trial['optimizer'] in ('sgd', 'adam', 'rmsprop')

    def test_seed_reproducibility(self):
        space = SearchSpace(name='test', params={
            'lr': FloatRange(low=0.001, high=0.1),
        })
        t1 = generate_random_trials(space, num_trials=5, seed=123)
        t2 = generate_random_trials(space, num_trials=5, seed=123)
        assert t1 == t2

    def test_log_scale_int(self):
        space = SearchSpace(name='test', params={
            'hidden': IntRange(low=1, high=1000, log=True),
        })
        trials = generate_random_trials(space, num_trials=20, seed=42)
        for trial in trials:
            assert 1 <= trial['hidden'] <= 1000

    def test_log_scale_float(self):
        space = SearchSpace(name='test', params={
            'lr': FloatRange(low=1e-5, high=1e-1, log=True),
        })
        trials = generate_random_trials(space, num_trials=20, seed=42)
        for trial in trials:
            assert 1e-5 <= trial['lr'] <= 1e-1

    def test_empty_params(self):
        space = SearchSpace(name='empty', params={})
        trials = generate_random_trials(space, num_trials=3, seed=42)
        assert len(trials) == 3
        for trial in trials:
            assert trial == {}


class TestGenerateGridTrials:
    def test_grid_cartesian_product(self):
        space = SearchSpace(name='test', params={
            'lr': FloatRange(low=0.0, high=1.0),
            'opt': CategoricalChoice(choices=('sgd', 'adam')),
        })
        trials = generate_grid_trials(space, num_points_per_dim=3)
        # 3 float points × 2 categorical = 6
        assert len(trials) == 6
        lr_values = {t['lr'] for t in trials}
        assert len(lr_values) == 3

    def test_int_grid(self):
        space = SearchSpace(name='test', params={
            'batch_size': IntRange(low=16, high=64),
        })
        trials = generate_grid_trials(space, num_points_per_dim=5)
        assert len(trials) == 5
        for trial in trials:
            assert isinstance(trial['batch_size'], int)

    def test_empty_params(self):
        space = SearchSpace(name='empty', params={})
        trials = generate_grid_trials(space)
        assert trials == []

    def test_log_scale_float_grid(self):
        space = SearchSpace(name='test', params={
            'lr': FloatRange(low=1e-4, high=1e-1, log=True),
        })
        trials = generate_grid_trials(space, num_points_per_dim=3)
        assert len(trials) == 3
        # Values should be log-spaced
        assert trials[0]['lr'] < trials[1]['lr'] < trials[2]['lr']


class TestComputeASHARungs:
    def test_basic_rungs(self):
        config = ASHAConfig(min_resource=1, max_resource=27, reduction_factor=3)
        rungs = compute_asha_rungs(config)
        # 1, 3, 9, 27 → 4 rungs
        assert len(rungs) == 4
        assert rungs[0]['resource'] == 1
        assert rungs[3]['resource'] == 27

    def test_single_rung(self):
        config = ASHAConfig(min_resource=10, max_resource=10, reduction_factor=3)
        rungs = compute_asha_rungs(config)
        assert len(rungs) == 1
        assert rungs[0]['resource'] == 10

    def test_rung_has_reduction_factor(self):
        config = ASHAConfig(min_resource=1, max_resource=9, reduction_factor=3)
        rungs = compute_asha_rungs(config)
        for rung in rungs:
            assert rung['reduction_factor'] == 3


class TestShouldPromoteTrial:
    def test_promote_best_loss(self):
        # Top 1/3 of 6 trials → promote 2 best
        rung_metrics = [0.5, 0.3, 0.8, 0.1, 0.6, 0.4]
        assert should_promote_trial(0.1, rung_metrics, reduction_factor=3, metric_name='loss') is True
        assert should_promote_trial(0.3, rung_metrics, reduction_factor=3, metric_name='loss') is True
        assert should_promote_trial(0.8, rung_metrics, reduction_factor=3, metric_name='loss') is False

    def test_promote_best_accuracy(self):
        rung_metrics = [0.5, 0.7, 0.3, 0.9, 0.4, 0.6]
        assert should_promote_trial(0.9, rung_metrics, reduction_factor=3, metric_name='accuracy') is True
        assert should_promote_trial(0.3, rung_metrics, reduction_factor=3, metric_name='accuracy') is False

    def test_empty_rung_promotes(self):
        assert should_promote_trial(0.5, [], reduction_factor=3) is True


class TestProposeHpoTrials:
    def test_random_strategy(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'lr_search',
                'params': {
                    'lr': {'type': 'float', 'low': 0.001, 'high': 0.1},
                },
            },
            'strategy': 'random',
            'num_trials': 5,
            'seed': 42,
        })
        assert result['strategy'] == 'random'
        assert result['search_space_name'] == 'lr_search'
        assert len(result['trials']) == 5
        assert 'estimated_total_gpu_hours' in result
        assert 'budget_ok' in result

    def test_grid_strategy(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'grid_test',
                'params': {
                    'lr': {'type': 'float', 'low': 0.0, 'high': 1.0},
                    'opt': {'type': 'categorical', 'choices': ['sgd', 'adam']},
                },
            },
            'strategy': 'grid',
            'num_points_per_dim': 3,
        })
        assert result['strategy'] == 'grid'
        # 3 × 2 = 6 trials
        assert len(result['trials']) == 6

    def test_asha_strategy(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'asha_test',
                'params': {
                    'lr': {'type': 'float', 'low': 0.001, 'high': 0.1},
                },
            },
            'strategy': 'asha',
            'num_trials': 4,
            'asha_config': {
                'min_resource': 1,
                'max_resource': 27,
                'reduction_factor': 3,
                'max_concurrent': 4,
            },
            'seed': 42,
        })
        assert result['strategy'] == 'asha'
        assert 'rungs' in result
        assert 'asha_config' in result
        assert len(result['rungs']) == 4  # 1, 3, 9, 27

    def test_budget_check(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'budget_test',
                'params': {
                    'lr': {'type': 'float', 'low': 0.001, 'high': 0.1},
                },
            },
            'strategy': 'random',
            'num_trials': 10,
            'max_total_gpu_hours': 5,
            'estimated_gpu_hours_per_trial': 1.0,
            'seed': 42,
        })
        assert result['estimated_total_gpu_hours'] == 10.0
        assert result['budget_ok'] is False

    def test_budget_ok(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'budget_ok_test',
                'params': {
                    'lr': {'type': 'float', 'low': 0.001, 'high': 0.1},
                },
            },
            'strategy': 'random',
            'num_trials': 3,
            'max_total_gpu_hours': 100,
            'estimated_gpu_hours_per_trial': 1.0,
            'seed': 42,
        })
        assert result['budget_ok'] is True

    def test_int_param_parsing(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'int_test',
                'params': {
                    'batch_size': {'type': 'int', 'low': 16, 'high': 128},
                },
            },
            'strategy': 'random',
            'num_trials': 3,
            'seed': 42,
        })
        for trial in result['trials']:
            assert isinstance(trial['batch_size'], int)

    def test_default_strategy_is_random(self):
        result = propose_hpo_trials({
            'search_space': {
                'name': 'default_strat',
                'params': {
                    'lr': {'type': 'float', 'low': 0.0, 'high': 1.0},
                },
            },
        })
        assert result['strategy'] == 'random'

    def test_empty_search_space(self):
        result = propose_hpo_trials({
            'search_space': {},
            'strategy': 'random',
            'num_trials': 3,
            'seed': 42,
        })
        assert result['search_space_name'] == 'default'
        assert len(result['trials']) == 3
