"""超参优化（HPO）搜索空间定义与试验方案生成。

定义超参优化的搜索空间，并用 Grid、Random 或 ASHA（异步逐次减半算法）
策略生成候选试验配置。

本服务只定义搜索空间并给出试验建议，不直接执行试验；试验执行仍走常规任务
提交路径（training.submit_job 操作），按需经过审批门控。

安全属性：
- HPO 建议是只读产物，实际提交必须经审批门显式批准。
- 总 GPU 小时受 max_total_gpu_hours 约束。
- 最大并发试验数由调用方负责控制。
- Agent 不会直接修改已有任务或实验。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from src.plugin_sdk import Log


@dataclass(frozen=True)
class IntRange:
    """整数超参的取值区间。

    Attributes:
        low: 区间下界（含）。
        high: 区间上界（含）。
        log: 为真时按对数均匀采样，要求下界为正。
    """

    low: int
    high: int
    log: bool = False


@dataclass(frozen=True)
class FloatRange:
    """浮点超参的取值区间。

    Attributes:
        low: 区间下界（含）。
        high: 区间上界（含）。
        log: 为真时按对数均匀采样，要求下界为正。
    """

    low: float
    high: float
    log: bool = False


@dataclass(frozen=True)
class CategoricalChoice:
    """分类型超参的候选取值集合。

    Attributes:
        choices: 非空候选值元组。
    """

    choices: tuple[str, ...]


@dataclass(frozen=True)
class SearchSpace:
    """带名称的超参搜索空间。

    Attributes:
        name: 搜索空间名称。
        params: 参数名到取值区间或候选集合的映射。
    """

    name: str
    params: dict[str, IntRange | FloatRange | CategoricalChoice]


def _sample_param(spec: IntRange | FloatRange | CategoricalChoice) -> Any:
    """按取值区间或候选集合均匀采样单个超参值。

    Args:
        spec: 参数取值规格。

    Returns:
        采样得到的超参值；规格类型无法识别时返回 ``None``。
    """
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
    """从搜索空间随机生成试验配置。

    Args:
        space: 搜索空间定义。
        num_trials: 要生成的试验数量。
        seed: 随机种子，提供后结果可复现。

    Returns:
        试验配置列表，每项是参数名到采样值的映射。
    """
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
    """从搜索空间生成网格试验配置。

    连续参数按 ``num_points_per_dim`` 生成等距取值；分类参数取全部候选值；
    整数参数生成等距整数。

    Args:
        space: 搜索空间定义。
        num_points_per_dim: 每个维度的采样点数。

    Returns:
        各维取值的笛卡尔积配置列表；搜索空间无参数时返回空列表。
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

    # 生成笛卡尔积
    if not param_values:
        return []

    # 逐维迭代累积乘积
    result = [{}]
    for param_name, values in param_values.items():
        new_result = []
        for existing in result:
            for val in values:
                new_result.append({**existing, param_name: val})
        result = new_result

    return result


# ASHA（异步逐次减半算法）

@dataclass(frozen=True)
class ASHAConfig:
    """ASHA 早停策略的配置。

    Attributes:
        min_resource: 单个试验的最小资源（轮数）。
        max_resource: 单个试验的最大资源（轮数）。
        reduction_factor: 每级淘汰后保留的比例分母。
        max_concurrent: 最大并发试验数。
    """

    min_resource: int = 1          # 单个试验的最小资源（轮数）
    max_resource: int = 100        # 单个试验的最大资源（轮数）
    reduction_factor: int = 3      # 每级的缩减因子
    max_concurrent: int = 4        # 最大并发试验数


def compute_asha_rungs(config: ASHAConfig) -> list[dict[str, int]]:
    """计算 ASHA 的各级资源档位（逐次减半阶梯）。

    Args:
        config: ASHA 配置。

    Returns:
        档位列表，每项含 ``rung``、``resource`` 与 ``reduction_factor``；
        资源超过 ``max_resource`` 时停止生成。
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
    """判断试验是否应晋级到 ASHA 的下一级档位。

    每级只保留前 ``1/reduction_factor`` 的试验：损失类指标（越小越好）晋级最低值。

    Args:
        trial_metric: 待判定试验的指标值。
        rung_metrics: 同档内全部试验的指标值。
        reduction_factor: 每级的缩减因子。
        metric_name: 指标名称，用于判定优化方向。

    Returns:
        应晋级返回 ``True``；同档为空时直接放行。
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
    """按搜索空间定义生成 HPO 试验建议与成本估算。

    Args:
        payload: 含 ``search_space``（``name`` 与 ``params``），可选 ``strategy``
            （random/grid/asha）、``num_trials``、``num_points_per_dim``、
            ``asha_config``、``max_total_gpu_hours``、
            ``estimated_gpu_hours_per_trial`` 与 ``seed``。

    Returns:
        含 ``trials``、``strategy``、``search_space_name``、
        ``estimated_total_gpu_hours`` 与 ``budget_ok`` 的建议；
        ASHA 策略额外返回 ``rungs`` 与 ``asha_config``。
    """
    raw_space = payload.get('search_space') or {}
    strategy = str(payload.get('strategy') or 'random')
    num_trials = int(payload.get('num_trials') or 10)
    num_points_per_dim = int(payload.get('num_points_per_dim') or 5)
    raw_budget = payload.get('max_total_gpu_hours')
    max_total_gpu_hours = float(100 if raw_budget is None else raw_budget)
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
        # ASHA：为首个档位生成初始随机试验
        asha_raw = payload.get('asha_config') or {}
        asha_config = ASHAConfig(
            min_resource=int(asha_raw.get('min_resource', 1)),
            max_resource=int(asha_raw.get('max_resource', 100)),
            reduction_factor=int(asha_raw.get('reduction_factor', 3)),
            max_concurrent=int(asha_raw.get('max_concurrent', 4)),
        )
        rungs = compute_asha_rungs(asha_config)
        # ASHA 只针对首个档位生成试验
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
            'estimated_total_gpu_hours': 0,  # 试验实际运行前无法估算
            'budget_ok': True,
        }
    else:
        trials = generate_random_trials(space, num_trials, seed=seed)

    # 估算 GPU 小时：未指定时按每个试验 1 GPU·小时粗略估算
    raw_estimate = payload.get('estimated_gpu_hours_per_trial')
    estimated_per_trial = float(1.0 if raw_estimate is None else raw_estimate)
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
