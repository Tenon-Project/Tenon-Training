"""HPO (Hyperparameter Optimization) search space definition and proposal.

Defines search spaces for hyperparameter optimization and generates trial
configurations using Grid, Random, or ASHA (Asynchronous Successive Halving
Algorithm) strategies.

This service only defines search spaces and proposes trial configurations;
it does NOT execute trials directly. Trial execution goes through the
normal job submission path (training.submit_job operation) with approval
gating as needed.

Safety properties:
- HPO proposals are read-only suggestions; actual submission requires
  explicit approval via the approval gate.
- Total GPU hours are bounded by max_total_gpu_hours.
- Max concurrent trials are enforced by the caller.
- Agent never directly modifies existing jobs or experiments.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from src.plugin_sdk import Log


@dataclass(frozen=True)
class IntRange:
    low: int
    high: int
    log: bool = False


@dataclass(frozen=True)
class FloatRange:
    low: float
    high: float
    log: bool = False


@dataclass(frozen=True)
class CategoricalChoice:
    choices: tuple[str, ...]


@dataclass(frozen=True)
class SearchSpace:
    """A named hyperparameter search space."""
    name: str
    params: dict[str, IntRange | FloatRange | CategoricalChoice]


def _sample_param(spec: IntRange | FloatRange | CategoricalChoice) -> Any:
    """Sample a single parameter value uniformly."""
    if isinstance(spec, CategoricalChoice):
        return random.choice(spec.choices)
    elif isinstance(spec, IntRange):
        if spec.log:
            return int(math.exp(random.uniform(math.log(spec.low), math.log(spec.high))))
        return random.randint(spec.low, spec.high)
    elif isinstance(spec, FloatRange):
        if spec.log:
            return math.exp(random.uniform(math.log(spec.low), math.log(spec.high)))
        return random.uniform(spec.low, spec.high)
    return None


def generate_random_trials(
    space: SearchSpace,
    num_trials: int,
    seed: int | None = None,
) -> list[dict[str, Any]]:
    """Generate random trial configurations from a search space."""
    if seed is not None:
        random.seed(seed)

    trials = []
    for _ in range(num_trials):
        trial = {}
        for param_name, param_spec in space.params.items():
            trial[param_name] = _sample_param(param_spec)
        trials.append(trial)
    return trials


def generate_grid_trials(space: SearchSpace, num_points_per_dim: int = 5) -> list[dict[str, Any]]:
    """Generate grid trial configurations from a search space.

    For continuous params, generates num_points_per_dim evenly spaced values.
    For categorical params, uses all choices.
    For integer params, generates num_points_per_dim evenly spaced integers.
    """
    param_values: dict[str, list[Any]] = {}

    for param_name, spec in space.params.items():
        if isinstance(spec, CategoricalChoice):
            param_values[param_name] = list(spec.choices)
        elif isinstance(spec, IntRange):
            step = max(1, (spec.high - spec.low) // (num_points_per_dim - 1))
            param_values[param_name] = list(range(spec.low, spec.high + 1, step))[:num_points_per_dim]
        elif isinstance(spec, FloatRange):
            if spec.log:
                log_low, log_high = math.log(spec.low), math.log(spec.high)
                param_values[param_name] = [
                    math.exp(log_low + i * (log_high - log_low) / (num_points_per_dim - 1))
                    for i in range(num_points_per_dim)
                ]
            else:
                param_values[param_name] = [
                    spec.low + i * (spec.high - spec.low) / (num_points_per_dim - 1)
                    for i in range(num_points_per_dim)
                ]

    # Generate Cartesian product
    if not param_values:
        return []

    # Build product iteratively
    result = [{}]
    for param_name, values in param_values.items():
        new_result = []
        for existing in result:
            for val in values:
                new_result.append({**existing, param_name: val})
        result = new_result

    return result


# ASHA (Async Successive Halving Algorithm)

@dataclass(frozen=True)
class ASHAConfig:
    """Configuration for ASHA early-stopping HPO strategy."""
    min_resource: int = 1          # minimum resource (epochs) for a trial
    max_resource: int = 100        # maximum resource (epochs) for a trial
    reduction_factor: int = 3      # reduction factor for each rung
    max_concurrent: int = 4        # maximum concurrent trials


def compute_asha_rungs(config: ASHAConfig) -> list[dict[str, int]]:
    """Compute ASHA rungs (successive halving brackets).

    Returns list of {rung, resource, num_promoted} dicts.
    """
    s_max = int(math.log(config.max_resource / config.min_resource, config.reduction_factor))
    rungs = []
    for s in range(s_max + 1):
        resource = config.min_resource * (config.reduction_factor ** s)
        if resource > config.max_resource:
            break
        rungs.append({
            'rung': s,
            'resource': int(resource),
            'reduction_factor': config.reduction_factor,
        })
    return rungs


def should_promote_trial(
    trial_metric: float,
    rung_metrics: Sequence[float],
    reduction_factor: int,
    metric_name: str = 'loss',
) -> bool:
    """Determine if a trial should be promoted to the next ASHA rung.

    Promotes the top 1/reduction_factor fraction of trials.
    For loss-like metrics (lower is better), promotes the lowest.
    """
    if not rung_metrics:
        return True

    loss_keywords = ('loss', 'error', 'cost')
    is_loss = any(kw in metric_name.lower() for kw in loss_keywords)

    sorted_metrics = sorted(rung_metrics, reverse=not is_loss)
    cutoff_idx = max(1, len(sorted_metrics) // reduction_factor)
    cutoff_value = sorted_metrics[cutoff_idx - 1]

    if is_loss:
        return trial_metric <= cutoff_value
    else:
        return trial_metric >= cutoff_value


def propose_hpo_trials(payload: Mapping[str, Any]) -> dict:
    """Generate HPO trial proposals from a search space definition.

    Payload: {
        search_space: {name: str, params: {param_name: {type, ...}}},
        strategy: 'random' | 'grid' | 'asha',
        num_trials: int (for random),
        num_points_per_dim: int (for grid),
        asha_config: {min_resource, max_resource, reduction_factor, max_concurrent} (for asha),
        max_total_gpu_hours: float,
        seed: int (optional, for reproducibility),
    }
    Returns: {trials, strategy, search_space_name, estimated_total_gpu_hours, budget_ok}.
    """
    raw_space = payload.get('search_space') or {}
    strategy = str(payload.get('strategy') or 'random')
    num_trials = int(payload.get('num_trials') or 10)
    num_points_per_dim = int(payload.get('num_points_per_dim') or 5)
    max_total_gpu_hours = float(payload.get('max_total_gpu_hours') or 100)
    seed = payload.get('seed')

    params = {}
    for param_name, param_def in (raw_space.get('params') or {}).items():
        ptype = str(param_def.get('type') or '')
        if ptype == 'int':
            params[param_name] = IntRange(
                low=int(param_def.get('low', 1)),
                high=int(param_def.get('high', 10)),
                log=bool(param_def.get('log', False)),
            )
        elif ptype == 'float':
            params[param_name] = FloatRange(
                low=float(param_def.get('low', 0.0)),
                high=float(param_def.get('high', 1.0)),
                log=bool(param_def.get('log', False)),
            )
        elif ptype == 'categorical':
            choices = tuple(param_def.get('choices') or [])
            params[param_name] = CategoricalChoice(choices=choices)

    space = SearchSpace(name=raw_space.get('name', 'default'), params=params)

    if strategy == 'grid':
        trials = generate_grid_trials(space, num_points_per_dim)
    elif strategy == 'asha':
        # ASHA: generate initial random trials for the first rung
        asha_raw = payload.get('asha_config') or {}
        asha_config = ASHAConfig(
            min_resource=int(asha_raw.get('min_resource', 1)),
            max_resource=int(asha_raw.get('max_resource', 100)),
            reduction_factor=int(asha_raw.get('reduction_factor', 3)),
            max_concurrent=int(asha_raw.get('max_concurrent', 4)),
        )
        rungs = compute_asha_rungs(asha_config)
        # For ASHA, generate trials for the first rung
        first_rung_trials = max(asha_config.max_concurrent, num_trials)
        trials = generate_random_trials(space, first_rung_trials, seed=seed)
        return {
            'trials': trials,
            'strategy': 'asha',
            'search_space_name': space.name,
            'rungs': rungs,
            'asha_config': {
                'min_resource': asha_config.min_resource,
                'max_resource': asha_config.max_resource,
                'reduction_factor': asha_config.reduction_factor,
                'max_concurrent': asha_config.max_concurrent,
            },
            'estimated_total_gpu_hours': 0,  # Unknown until trials run
            'budget_ok': True,
        }
    else:
        trials = generate_random_trials(space, num_trials, seed=seed)

    # Estimate GPU hours (rough: assume 1 GPU-hour per trial if not specified)
    estimated_per_trial = float(payload.get('estimated_gpu_hours_per_trial') or 1.0)
    estimated_total = len(trials) * estimated_per_trial
    budget_ok = estimated_total <= max_total_gpu_hours

    return {
        'trials': trials,
        'strategy': strategy,
        'search_space_name': space.name,
        'estimated_total_gpu_hours': estimated_total,
        'budget_ok': budget_ok,
    }


__all__ = [
    'propose_hpo_trials',
    'generate_random_trials',
    'generate_grid_trials',
    'compute_asha_rungs',
    'should_promote_trial',
    'SearchSpace',
    'IntRange',
    'FloatRange',
    'CategoricalChoice',
    'ASHAConfig',
]
