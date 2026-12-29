"""HPO 搜索空间定义与搜索器实现。

参考 Determined AI 的 SearchMethod 接口设计，适配 Python + Tenon 插件架构。

搜索空间类型：
- ``const`` — 固定值
- ``int`` — 整数范围 [minval, maxval]
- ``double`` — 浮点范围 [minval, maxval]
- ``log`` — 对数均匀分布 base^uniform(minval, maxval)
- ``categorical`` — 分类值列表

搜索策略：
- ``random`` — 随机采样，达到 max_trials 后停止
- ``grid`` — 网格搜索，枚举所有参数组合
- ``asha`` — 异步连续减半（ASHA），带 early stopping

每个搜索器实现 ``snapshot()`` / ``restore()`` 以支持崩溃恢复。
"""
from __future__ import annotations

import json
import math
import random as _random
import re
from dataclasses import dataclass, field
from typing import Any

import optuna

from ..exceptions import ValidationError
from ..models import JobEnvNamespace


STRATEGIES = frozenset({'random', 'grid', 'asha'})
DIRECTIONS = frozenset({'minimize', 'maximize'})
HP_TYPES = frozenset({'const', 'int', 'double', 'log', 'categorical'})

MAX_SEARCH_SPACE_KEYS = 50
MAX_CATEGORICAL_VALS = 100
MAX_GRID_TOTAL = 1000
MAX_TRIALS_LIMIT = 500
MAX_CONCURRENT_LIMIT = 20
MAX_HPO_PARAM_NAME_LENGTH = 64
_HPO_PARAM_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_-]*$')


@dataclass
class HparamSpec:
    """单个超参数规格。"""
    type: str
    minval: float = 0.0
    maxval: float = 0.0
    base: float = 10.0
    count: int = 0
    vals: list[Any] = field(default_factory=list)
    val: Any = None

    def validate(self, name: str) -> None:
        """校验参数规格。"""
        if self.type not in HP_TYPES:
            raise ValidationError(f'超参数 {name!r} 类型非法: {self.type!r}')
        if self.type == 'const':
            if self.val is None:
                raise ValidationError(f'超参数 {name!r} const 类型需要 val')
        elif self.type == 'int':
            if not isinstance(self.minval, (int, float)) or not isinstance(self.maxval, (int, float)):
                raise ValidationError(f'超参数 {name!r} int 类型需要 minval/maxval')
            if int(self.minval) > int(self.maxval):
                raise ValidationError(f'超参数 {name!r} minval > maxval')
        elif self.type == 'double':
            if not isinstance(self.minval, (int, float)) or not isinstance(self.maxval, (int, float)):
                raise ValidationError(f'超参数 {name!r} double 类型需要 minval/maxval')
            if self.minval > self.maxval:
                raise ValidationError(f'超参数 {name!r} minval > maxval')
        elif self.type == 'log':
            if not isinstance(self.minval, (int, float)) or not isinstance(self.maxval, (int, float)):
                raise ValidationError(f'超参数 {name!r} log 类型需要 minval/maxval')
            if self.minval > self.maxval:
                raise ValidationError(f'超参数 {name!r} minval > maxval')
            if self.base <= 0 or self.base == 1:
                raise ValidationError(f'超参数 {name!r} log 类型 base 必须为正数且不等于 1')
        elif self.type == 'categorical':
            if not self.vals or len(self.vals) > MAX_CATEGORICAL_VALS:
                raise ValidationError(f'超参数 {name!r} categorical 类型需要 vals（1-{MAX_CATEGORICAL_VALS} 项）')


def hpo_param_env_name(name: str) -> str:
    """把超参数名映射为下发给试验任务的环境变量名。

    Args:
        name: 搜索空间中的超参数名。

    Returns:
        形如 ``SM_HPO_PARAM_<大写名称>`` 的环境变量名，连字符统一为下划线。
    """
    return f'{JobEnvNamespace.HPO_PARAM_PREFIX}{str(name).upper().replace("-", "_")}'


def validate_search_space(space: dict[str, Any]) -> dict[str, HparamSpec]:
    """校验搜索空间 JSON，返回 HparamSpec 字典。

    超参数会按名称映射为试验任务的环境变量，因此参数名必须是合法的环境
    变量名片段，且映射后不得重名——否则试验要么在节点侧以「环境变量名非法」
    失败，要么两个参数互相覆盖。
    """
    if not isinstance(space, dict):
        raise ValidationError('search_space 必须是对象')
    if not space:
        raise ValidationError('search_space 不能为空')
    if len(space) > MAX_SEARCH_SPACE_KEYS:
        raise ValidationError(f'search_space 参数数不能超过 {MAX_SEARCH_SPACE_KEYS}')
    out: dict[str, HparamSpec] = {}
    env_names: dict[str, str] = {}
    for name, raw in space.items():
        if not isinstance(name, str) or not _HPO_PARAM_NAME_RE.fullmatch(name):
            raise ValidationError(
                f'search_space 参数名只能包含字母、数字、下划线和连字符，且以字母或下划线开头: {name!r}'
            )
        if len(name) > MAX_HPO_PARAM_NAME_LENGTH:
            raise ValidationError(f'参数名过长: {name!r}')
        env_name = hpo_param_env_name(name)
        if env_name in env_names:
            raise ValidationError(
                f'参数 {name!r} 与参数 {env_names[env_name]!r} 对应同一个环境变量 {env_name}'
            )
        env_names[env_name] = name
        if not isinstance(raw, dict):
            raise ValidationError(f'参数 {name!r} 必须是对象')
        allowed_keys = {'type', 'minval', 'maxval', 'base', 'count', 'vals', 'val'}
        unknown = set(raw) - allowed_keys
        if unknown:
            raise ValidationError(f'参数 {name!r} 含未知字段: {sorted(unknown)}')
        spec = HparamSpec(
            type=str(raw.get('type', '')),
            minval=float(raw.get('minval', 0) or 0),
            maxval=float(raw.get('maxval', 0) or 0),
            base=float(raw.get('base', 10) or 10),
            count=int(raw.get('count', 0) or 0),
            vals=raw.get('vals', []) or [],
            val=raw.get('val'),
        )
        spec.validate(name)
        out[name] = spec
    return out


def sample_one(spec: HparamSpec, rng: _random.Random) -> Any:
    """从单个参数规格采样一个值。"""
    if spec.type == 'const':
        return spec.val
    if spec.type == 'int':
        return int(rng.randint(int(spec.minval), int(spec.maxval)))
    if spec.type == 'double':
        return rng.uniform(spec.minval, spec.maxval)
    if spec.type == 'log':
        return spec.base ** rng.uniform(spec.minval, spec.maxval)
    if spec.type == 'categorical':
        return rng.choice(spec.vals)
    raise ValidationError(f'未知参数类型: {spec.type!r}')


def sample_all(space: dict[str, HparamSpec], rng: _random.Random) -> dict[str, Any]:
    """从搜索空间采样一组参数。"""
    return {name: sample_one(spec, rng) for name, spec in space.items()}


def grid_axes(spec: HparamSpec) -> list[Any]:
    """生成单个参数的网格轴值。"""
    if spec.type == 'const':
        return [spec.val]
    if spec.type == 'int':
        count = max(1, spec.count) if spec.count else min(int(spec.maxval) - int(spec.minval) + 1, 10)
        count = min(count, int(spec.maxval) - int(spec.minval) + 1)
        if count == 1:
            return [int(round((int(spec.minval) + int(spec.maxval)) / 2))]
        return [int(round(int(spec.minval) + i * (int(spec.maxval) - int(spec.minval)) / (count - 1)))
                for i in range(count)]
    if spec.type == 'double':
        count = max(1, spec.count)
        if count == 1:
            return [(spec.minval + spec.maxval) / 2]
        return [spec.minval + i * (spec.maxval - spec.minval) / (count - 1) for i in range(count)]
    if spec.type == 'log':
        count = max(1, spec.count)
        if count == 1:
            return [spec.base ** ((spec.minval + spec.maxval) / 2)]
        return [spec.base ** (spec.minval + i * (spec.maxval - spec.minval) / (count - 1))
                for i in range(count)]
    if spec.type == 'categorical':
        return list(spec.vals)
    raise ValidationError(f'未知参数类型: {spec.type!r}')


def grid_all(space: dict[str, HparamSpec]) -> list[dict[str, Any]]:
    """生成网格搜索的全部参数组合。"""
    names = list(space.keys())
    axes = [grid_axes(space[name]) for name in names]
    total = 1
    for axis in axes:
        total *= len(axis)
    if total > MAX_GRID_TOTAL:
        raise ValidationError(f'网格搜索组合数 {total} 超过上限 {MAX_GRID_TOTAL}')
    result: list[dict[str, Any]] = []
    def _recurse(idx: int, current: dict[str, Any]) -> None:
        """递归构造网格组合：按轴逐维赋值，到达末尾时记录当前组合。"""
        if idx == len(names):
            result.append(dict(current))
            return
        for value in axes[idx]:
            current[names[idx]] = value
            _recurse(idx + 1, current)
    _recurse(0, {})
    return result


@dataclass
class CreateTrialAction:
    """创建新 trial 的动作。"""
    params: dict[str, Any]


@dataclass
class StopTrialAction:
    """停止 trial 的动作（early stopping）。"""
    trial_id: str


@dataclass
class ShutdownAction:
    """搜索完成动作。"""
    failure: bool = False


Action = CreateTrialAction | StopTrialAction | ShutdownAction


class BaseSearcher:
    """搜索器基类。"""

    strategy: str = 'base'

    def __init__(
        self,
        *,
        max_trials: int,
        max_concurrent: int,
        direction: str = 'minimize',
        seed: int = 0,
    ) -> None:
        """初始化搜索器：绑定 Optuna 采样/裁剪器并准备空搜索空间。"""
        self.max_trials = max_trials
        self.max_concurrent = max_concurrent
        self.direction = direction
        self.seed = seed
        self.created_trials = 0
        self.pending_trials = 0
        self.force_done: bool = False
        self.sampler: optuna.samplers.BaseSampler = optuna.samplers.RandomSampler(seed=seed)
        self.pruner: optuna.pruners.BasePruner = optuna.pruners.NopPruner()
        self.study: optuna.study.Study = self._create_optuna_study()
        self._space: dict[str, HparamSpec] = {}
        self._pending_optuna_numbers: list[int] = []
        self._trial_numbers: dict[str, int] = {}
        self._last_reported_steps: dict[str, int] = {}
        self._prune_requested: set[str] = set()
        self._pruned_trial_ids: set[str] = set()

    def _create_optuna_study(self) -> optuna.study.Study:
        """创建当前搜索器使用的内存 Optuna Study。"""
        return optuna.create_study(
            direction=self.direction,
            sampler=self.sampler,
            pruner=self.pruner,
        )

    def _bind_space(self, space: dict[str, HparamSpec]) -> None:
        """保存已校验搜索空间，供 Optuna ask-and-tell 使用。"""
        self._space = dict(space)

    @staticmethod
    def _suggest_one(trial: optuna.trial.Trial, name: str, spec: HparamSpec) -> Any:
        """把平台搜索空间规格映射为 Optuna suggest 调用。"""
        if spec.type == 'const':
            return trial.suggest_categorical(name, [spec.val])
        if spec.type == 'int':
            return trial.suggest_int(name, int(spec.minval), int(spec.maxval))
        if spec.type == 'double':
            return trial.suggest_float(name, float(spec.minval), float(spec.maxval))
        if spec.type == 'log':
            low = float(spec.base ** spec.minval)
            high = float(spec.base ** spec.maxval)
            return trial.suggest_float(name, low, high, log=True)
        if spec.type == 'categorical':
            return trial.suggest_categorical(name, list(spec.vals))
        raise ValidationError(f'未知参数类型: {spec.type!r}')

    def _ask_action(self) -> CreateTrialAction:
        """通过 Optuna ask 生成一条创建 Trial 动作。"""
        if not self._space:
            raise ValidationError('Optuna 搜索空间尚未绑定')
        trial = self.study.ask()
        params = {
            name: self._suggest_one(trial, name, spec)
            for name, spec in self._space.items()
        }
        self._pending_optuna_numbers.append(int(trial.number))
        self.created_trials += 1
        self.pending_trials += 1
        return CreateTrialAction(params=params)

    def _bind_external_trial(self, trial_id: str) -> None:
        """把平台 HpoTrial ID 绑定到最近 ask 的 Optuna trial。"""
        safe_trial_id = str(trial_id)
        if safe_trial_id in self._trial_numbers or not self._pending_optuna_numbers:
            return
        self._trial_numbers[safe_trial_id] = self._pending_optuna_numbers.pop(0)

    def _tell_trial(
        self,
        trial_id: str,
        *,
        value: float | None = None,
        state: optuna.trial.TrialState = optuna.trial.TrialState.COMPLETE,
    ) -> None:
        """把平台 Trial 终态反馈给 Optuna；重复反馈幂等忽略。"""
        trial_number = self._trial_numbers.get(str(trial_id))
        if trial_number is None:
            return
        try:
            if state == optuna.trial.TrialState.COMPLETE:
                self.study.tell(trial_number, value)
            else:
                self.study.tell(trial_number, state=state)
        except (RuntimeError, ValueError):
            return

    def initial_trials(self, space: dict[str, HparamSpec], rng: _random.Random) -> list[Action]:
        """返回初始 trial 创建动作。"""
        raise NotImplementedError

    def on_trial_created(self, trial_id: str) -> list[Action]:
        """trial 创建成功后回调。"""
        self._bind_external_trial(trial_id)
        return []

    def on_trial_completed(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """trial 完成并报告指标后回调。"""
        raise NotImplementedError

    def on_trial_failed(self, trial_id: str, failure_type: str) -> list[Action]:
        """trial 失败后回调。"""
        self._tell_trial(trial_id, state=optuna.trial.TrialState.FAIL)
        self.pending_trials = max(0, self.pending_trials - 1)
        return []

    def on_trial_cancelled(self, trial_id: str) -> list[Action]:
        """trial 被取消后回调。"""
        self._tell_trial(trial_id, state=optuna.trial.TrialState.FAIL)
        self.pending_trials = max(0, self.pending_trials - 1)
        return []

    def on_trial_pruned(self, trial_id: str) -> list[Action]:
        """取消链路确认后把 Trial 终态提交给 Optuna。"""
        safe_trial_id = str(trial_id)
        if safe_trial_id in self._pruned_trial_ids:
            return []
        self._tell_trial(safe_trial_id, state=optuna.trial.TrialState.PRUNED)
        self._prune_requested.discard(safe_trial_id)
        self._pruned_trial_ids.add(safe_trial_id)
        self.pending_trials = max(0, self.pending_trials - 1)
        return []

    def on_trial_result(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """接收运行中 Trial 的中间指标；非裁剪策略不产生动作。"""
        return []

    def is_done(self) -> bool:
        """搜索是否完成。force_done 为 True 时直接返回 True（预算超限等场景）。"""
        if self.force_done:
            return True
        return self.created_trials >= self.max_trials and self.pending_trials == 0

    def snapshot(self) -> dict[str, Any]:
        """序列化搜索器状态。"""
        return {
            'strategy': self.strategy,
            'max_trials': self.max_trials,
            'max_concurrent': self.max_concurrent,
            'direction': self.direction,
            'seed': self.seed,
            'created_trials': self.created_trials,
            'pending_trials': self.pending_trials,
            'force_done': self.force_done,
            'space': {
                name: {
                    'type': spec.type,
                    'minval': spec.minval,
                    'maxval': spec.maxval,
                    'base': spec.base,
                    'count': spec.count,
                    'vals': spec.vals,
                    'val': spec.val,
                }
                for name, spec in self._space.items()
            },
            'pending_optuna_numbers': list(self._pending_optuna_numbers),
            'trial_numbers': dict(self._trial_numbers),
            'last_reported_steps': dict(self._last_reported_steps),
            'prune_requested': sorted(self._prune_requested),
            'pruned_trial_ids': sorted(self._pruned_trial_ids),
            'optuna_trials': [self._serialize_optuna_trial(trial) for trial in self.study.trials],
        }

    @staticmethod
    def _serialize_optuna_trial(trial: optuna.trial.FrozenTrial) -> dict[str, Any]:
        """把 FrozenTrial 转换为 JSON 安全快照。"""
        return {
            'state': trial.state.name,
            'value': trial.value,
            'params': dict(trial.params),
            'distributions': {
                name: optuna.distributions.distribution_to_json(distribution)
                for name, distribution in trial.distributions.items()
            },
            'intermediate_values': {
                str(step): value for step, value in trial.intermediate_values.items()
            },
        }

    def _restore_common_state(self, state: dict[str, Any]) -> None:
        """恢复计数、搜索空间、Trial 映射和 Optuna 历史。"""
        self.created_trials = int(state.get('created_trials', 0) or 0)
        self.pending_trials = int(state.get('pending_trials', 0) or 0)
        self.force_done = bool(state.get('force_done', False))
        raw_space = state.get('space') or {}
        if raw_space:
            self._bind_space(validate_search_space(raw_space))
        for raw_trial in state.get('optuna_trials') or []:
            distributions = {
                name: optuna.distributions.json_to_distribution(encoded)
                for name, encoded in dict(raw_trial.get('distributions') or {}).items()
            }
            trial_state = optuna.trial.TrialState[str(raw_trial.get('state') or 'FAIL')]
            kwargs: dict[str, Any] = {
                'state': trial_state,
                'params': dict(raw_trial.get('params') or {}),
                'distributions': distributions,
                'intermediate_values': {
                    int(step): float(value)
                    for step, value in dict(raw_trial.get('intermediate_values') or {}).items()
                },
            }
            if trial_state == optuna.trial.TrialState.COMPLETE:
                kwargs['value'] = float(raw_trial.get('value'))
            self.study.add_trial(optuna.trial.create_trial(**kwargs))
        self._pending_optuna_numbers = [
            int(number) for number in state.get('pending_optuna_numbers') or []
        ]
        self._trial_numbers = {
            str(trial_id): int(number)
            for trial_id, number in dict(state.get('trial_numbers') or {}).items()
        }
        self._last_reported_steps = {
            str(trial_id): int(step)
            for trial_id, step in dict(state.get('last_reported_steps') or {}).items()
        }
        self._prune_requested = {
            str(trial_id) for trial_id in state.get('prune_requested') or []
        }
        self._pruned_trial_ids = {
            str(trial_id) for trial_id in state.get('pruned_trial_ids') or []
        }

    @classmethod
    def restore(cls, state: dict[str, Any]) -> 'BaseSearcher':
        """从快照恢复搜索器状态。"""
        raise NotImplementedError


class RandomSearcher(BaseSearcher):
    """随机搜索器。"""

    strategy = 'random'

    def initial_trials(self, space: dict[str, HparamSpec], rng: _random.Random) -> list[Action]:
        """绑定搜索空间并按并发上限产出首批创建动作。"""
        self._bind_space(space)
        count = min(self.max_trials, self.max_concurrent)
        return [self._ask_action() for _index in range(count)]

    def on_trial_completed(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """回报终值后按剩余预算继续采样。"""
        self._tell_trial(trial_id, value=metric_value)
        self.pending_trials = max(0, self.pending_trials - 1)
        if self.created_trials < self.max_trials:
            return [self._ask_action()]
        return []

    def on_trial_failed(self, trial_id: str, failure_type: str) -> list[Action]:
        """回报失败后按剩余预算继续采样。"""
        super().on_trial_failed(trial_id, failure_type)
        return [self._ask_action()] if not self.force_done and self.created_trials < self.max_trials else []

    def snapshot(self) -> dict[str, Any]:
        """序列化随机搜索器状态（与基类一致）。"""
        return super().snapshot()

    @classmethod
    def restore(cls, state: dict[str, Any]) -> 'RandomSearcher':
        """从快照重建随机搜索器。"""
        s = cls(
            max_trials=state['max_trials'],
            max_concurrent=state['max_concurrent'],
            direction=str(state.get('direction') or 'minimize'),
            seed=int(state.get('seed', 0) or 0),
        )
        s._restore_common_state(state)
        return s


class GridSearcher(BaseSearcher):
    """网格搜索器。"""

    strategy = 'grid'

    def __init__(
        self,
        *,
        max_trials: int,
        max_concurrent: int,
        direction: str = 'minimize',
        seed: int = 0,
    ) -> None:
        """初始化网格搜索器并准备空剩余组合列表。"""
        super().__init__(
            max_trials=max_trials,
            max_concurrent=max_concurrent,
            direction=direction,
            seed=seed,
        )
        self.remaining: list[dict[str, Any]] = []

    def set_grid(self, space: dict[str, HparamSpec]) -> None:
        """设置网格点。"""
        self._bind_space(space)
        self.remaining = grid_all(space)
        self.max_trials = len(self.remaining)
        search_space = {
            name: grid_axes(spec)
            for name, spec in space.items()
        }
        self.sampler = optuna.samplers.GridSampler(search_space, seed=self.seed)
        self.study = self._create_optuna_study()

    def _ask_grid_action(self) -> CreateTrialAction:
        """通过 GridSampler 获取下一组合并同步 remaining 快照。"""
        action = self._ask_action()
        for index, params in enumerate(self.remaining):
            if params == action.params:
                self.remaining.pop(index)
                break
        return action

    def initial_trials(self, space: dict[str, HparamSpec], rng: _random.Random) -> list[Action]:
        """首次调用时展开全部网格点，再按并发上限产出创建动作。"""
        if not self.remaining:
            self.set_grid(space)
        count = min(len(self.remaining), self.max_concurrent)
        return [self._ask_grid_action() for _index in range(count)]

    def on_trial_completed(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """回报终值后继续枚举剩余网格点。"""
        self._tell_trial(trial_id, value=metric_value)
        self.pending_trials = max(0, self.pending_trials - 1)
        if self.remaining:
            return [self._ask_grid_action()]
        return []

    def on_trial_failed(self, trial_id: str, failure_type: str) -> list[Action]:
        """回报失败后继续枚举剩余网格点。"""
        super().on_trial_failed(trial_id, failure_type)
        return [self._ask_grid_action()] if not self.force_done and self.remaining else []

    def snapshot(self) -> dict[str, Any]:
        """序列化网格搜索器状态，附加剩余组合列表。"""
        s = super().snapshot()
        s['remaining'] = self.remaining
        return s

    @classmethod
    def restore(cls, state: dict[str, Any]) -> 'GridSearcher':
        """从快照重建网格搜索器并恢复剩余组合。"""
        s = cls(
            max_trials=state['max_trials'],
            max_concurrent=state['max_concurrent'],
            direction=str(state.get('direction') or 'minimize'),
            seed=int(state.get('seed', 0) or 0),
        )
        raw_space = state.get('space') or {}
        if raw_space:
            s.set_grid(validate_search_space(raw_space))
        s._restore_common_state(state)
        s.remaining = list(state.get('remaining') or [])
        return s


class AshaSearcher(BaseSearcher):
    """异步连续减半搜索器（ASHA）。

    参考 Determined AI 的实现：
    - 使用 rung（阶梯）机制控制资源分配
    - 每个 rung 有一个 step 阈值（units_needed）
    - trial 报告指标后，检查是否进入新 rung
    - 在新 rung 中，只有排名前 1/divisor 的 trial 继续，其余被 prune
    - 被 prune 的 trial 发出 StopTrialAction
    """

    strategy = 'asha'

    def __init__(
        self,
        *,
        max_trials: int,
        max_concurrent: int,
        num_rungs: int = 3,
        divisor: int = 4,
        rung_interval: int = 100,
        direction: str = 'minimize',
        seed: int = 0,
    ) -> None:
        """初始化 ASHA 搜索器：绑定 TPE 采样与 SuccessiveHalving 裁剪器。"""
        super().__init__(
            max_trials=max_trials,
            max_concurrent=max_concurrent,
            direction=direction,
            seed=seed,
        )
        self.sampler = optuna.samplers.TPESampler(seed=seed)
        self.pruner = optuna.pruners.SuccessiveHalvingPruner(
            min_resource=max(1, int(rung_interval)),
            reduction_factor=max(2, int(divisor)),
        )
        self.study = self._create_optuna_study()
        self.num_rungs = num_rungs
        self.divisor = divisor
        self.rung_interval = rung_interval
        self.rungs: list[dict[str, Any]] = []
        self.trial_rungs: dict[str, int] = {}
        for i in range(num_rungs):
            downsample = divisor ** (num_rungs - i - 1)
            units_needed = max(1, rung_interval * downsample)
            self.rungs.append({'units_needed': units_needed, 'metrics': []})

    def initial_trials(self, space: dict[str, HparamSpec], rng: _random.Random) -> list[Action]:
        """绑定搜索空间并按并发上限产出首批创建动作。"""
        self._bind_space(space)
        count = min(self.max_trials, self.max_concurrent)
        return [self._ask_action() for _index in range(count)]

    def on_trial_created(self, trial_id: str) -> list[Action]:
        """新 trial 登记初始 rung。"""
        super().on_trial_created(trial_id)
        self.trial_rungs[trial_id] = 0
        return []

    def on_trial_result(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """向 Optuna ASHA pruner 报告中间指标并返回裁剪动作。"""
        safe_trial_id = str(trial_id)
        if safe_trial_id in self._prune_requested:
            return [StopTrialAction(trial_id=safe_trial_id)]
        trial_number = self._trial_numbers.get(safe_trial_id)
        if trial_number is None:
            return []
        if int(step) <= self._last_reported_steps.get(safe_trial_id, -1):
            return []
        live_trial = optuna.trial.Trial(self.study, trial_number)
        live_trial.report(float(metric_value), int(step))
        self._last_reported_steps[safe_trial_id] = int(step)
        if live_trial.should_prune():
            self._prune_requested.add(safe_trial_id)
            return [StopTrialAction(trial_id=safe_trial_id)]
        return []

    def on_trial_pruned(self, trial_id: str) -> list[Action]:
        """确认 Trial 已停止，并在并发槽位空出后继续采样。"""
        safe_trial_id = str(trial_id)
        already_pruned = safe_trial_id in self._pruned_trial_ids
        super().on_trial_pruned(safe_trial_id)
        if already_pruned or self.created_trials >= self.max_trials:
            return []
        return [self._ask_action()] if self._space else []

    def on_trial_completed(self, trial_id: str, metric_value: float, step: int) -> list[Action]:
        """trial 报告指标后，执行 early stopping 判断。"""
        self._tell_trial(trial_id, value=metric_value)
        self.pending_trials = max(0, self.pending_trials - 1)
        actions: list[Action] = []
        if self.created_trials < self.max_trials:
            if self._space:
                actions.append(self._ask_action())
            else:
                self.created_trials += 1
                self.pending_trials += 1
                actions.append(CreateTrialAction(params={}))
        return actions

    def _insert_metric(self, rung: dict[str, Any], trial_id: str, value: float) -> int:
        """将指标插入 rung（保持排序），返回插入位置。"""
        metrics = rung['metrics']
        insert_idx = 0
        for i, m in enumerate(metrics):
            if m['metric'] >= value:
                break
            insert_idx = i + 1
        metrics.insert(insert_idx, {'trial_id': trial_id, 'metric': value})
        return insert_idx

    def on_trial_failed(self, trial_id: str, failure_type: str) -> list[Action]:
        """回报失败后按剩余预算继续采样。"""
        super().on_trial_failed(trial_id, failure_type)
        if self.created_trials < self.max_trials:
            return [self._ask_action()]
        return []

    def on_trial_cancelled(self, trial_id: str) -> list[Action]:
        """回报取消后按剩余预算继续采样。"""
        super().on_trial_cancelled(trial_id)
        if self.created_trials < self.max_trials:
            return [self._ask_action()]
        return []

    def is_done(self) -> bool:
        """搜索是否完成。force_done 为 True 时直接返回 True（预算超限等场景）。"""
        if self.force_done:
            return True
        return self.created_trials >= self.max_trials and self.pending_trials == 0

    def snapshot(self) -> dict[str, Any]:
        """序列化 ASHA 搜索器状态，附加 rung 配置与进度。"""
        s = super().snapshot()
        s.update({
            'num_rungs': self.num_rungs,
            'divisor': self.divisor,
            'rung_interval': self.rung_interval,
            'rungs': self.rungs,
            'trial_rungs': self.trial_rungs,
        })
        return s

    @classmethod
    def restore(cls, state: dict[str, Any]) -> 'AshaSearcher':
        """从快照重建 ASHA 搜索器并恢复 rung 进度。"""
        s = cls(
            max_trials=state['max_trials'],
            max_concurrent=state['max_concurrent'],
            num_rungs=state.get('num_rungs', 3),
            divisor=state.get('divisor', 4),
            rung_interval=state.get('rung_interval', 100),
            direction=str(state.get('direction') or 'minimize'),
            seed=int(state.get('seed', 0) or 0),
        )
        s._restore_common_state(state)
        s.rungs = state.get('rungs', s.rungs)
        s.trial_rungs = state.get('trial_rungs', {})
        return s


def create_searcher(strategy: str, *, max_trials: int, max_concurrent: int,
                    num_rungs: int = 3, divisor: int = 4, rung_interval: int = 100,
                    direction: str = 'minimize', seed: int = 0) -> BaseSearcher:
    """创建搜索器实例。"""
    if strategy == 'random':
        return RandomSearcher(
            max_trials=max_trials, max_concurrent=max_concurrent,
            direction=direction, seed=seed,
        )
    if strategy == 'grid':
        return GridSearcher(
            max_trials=max_trials, max_concurrent=max_concurrent,
            direction=direction, seed=seed,
        )
    if strategy == 'asha':
        return AshaSearcher(
            max_trials=max_trials, max_concurrent=max_concurrent,
            num_rungs=num_rungs, divisor=divisor, rung_interval=rung_interval,
            direction=direction, seed=seed,
        )
    raise ValidationError(f'未知搜索策略: {strategy!r}')


def restore_searcher(state: dict[str, Any]) -> BaseSearcher:
    """从快照恢复搜索器。"""
    strategy = state.get('strategy', 'random')
    if strategy == 'random':
        return RandomSearcher.restore(state)
    if strategy == 'grid':
        return GridSearcher.restore(state)
    if strategy == 'asha':
        return AshaSearcher.restore(state)
    raise ValidationError(f'未知搜索策略: {strategy!r}')


__all__ = [
    'HparamSpec',
    'validate_search_space',
    'sample_one',
    'sample_all',
    'grid_all',
    'grid_axes',
    'CreateTrialAction',
    'StopTrialAction',
    'ShutdownAction',
    'Action',
    'BaseSearcher',
    'RandomSearcher',
    'GridSearcher',
    'AshaSearcher',
    'create_searcher',
    'restore_searcher',
    'STRATEGIES',
    'DIRECTIONS',
]
