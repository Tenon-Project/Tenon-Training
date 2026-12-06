"""Training curve analysis — automatic detection of training issues.

Analyzes job metrics to identify:
- Overfitting (train loss decreasing, val loss increasing)
- Underfitting (both train and val loss high / not decreasing)
- No convergence (loss oscillating or flat)
- Learning rate issues (loss diverging or too slow)
- Best checkpoint recommendation

This is a read-only analysis service; it produces suggestions but never
modifies jobs, experiments, or training configurations directly.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from src.plugin_sdk import Log


# Injection seam

# training-core 的身份载荷只接受纯身份字段；allowed_tools / permission_codes
# 等上游本地策略键必须剥离，否则下游会判为非法身份并整条调用失败。
_IDENTITY_FIELDS = ('user_id', 'username', 'is_superuser', 'service_caller_plugin_id')


def _identity_actor(value: object) -> dict[str, object] | None:
    """把上游 actor_context 收敛为下游可接受的纯身份字典。"""
    if not isinstance(value, Mapping):
        return None
    projected = {
        key: value[key] for key in _IDENTITY_FIELDS if key in value
    }
    return projected or None


def _default_call_training_core(api_name: str, /, **kwargs):
    # 沙箱禁止直接导入宿主插件管理器，跨插件调用一律走 SDK 的 call_plugin_api。
    from src.plugin_sdk import get_plugin
    _ACTOR_CONTEXT_APIS = frozenset({
        'training.job.get',
        'training.job.metrics',
    })
    if 'actor_context' not in kwargs:
        if api_name in _ACTOR_CONTEXT_APIS:
            kwargs = dict(actor_context={
                'user_id': 0,
                'service_caller_plugin_id': 'training-agent-optimizer',
            }, **kwargs)
    elif api_name not in _ACTOR_CONTEXT_APIS:
        kwargs = {k: v for k, v in kwargs.items() if k != 'actor_context'}
    return get_plugin("training-agent-optimizer").call_plugin_api(
        'training-core', api_name, **kwargs,
    )


_call_training_core = _default_call_training_core


def configure_analysis(call_training_core=None) -> None:
    global _call_training_core
    if call_training_core is not None:
        _call_training_core = call_training_core


def reset_analysis() -> None:
    global _call_training_core
    _call_training_core = _default_call_training_core


@dataclass(frozen=True)
class AnalysisResult:
    """Result of training curve analysis for a single job."""
    job_id: str
    issues: tuple[str, ...]
    suggestions: tuple[str, ...]
    best_step: int | None
    best_metric_value: float | None
    metric_name: str
    total_steps: int
    convergence_status: str  # 'converging', 'overfitting', 'underfitting', 'no_convergence', 'diverging', 'insufficient_data'


def _compute_moving_average(values: Sequence[float], window: int = 5) -> list[float]:
    """Compute simple moving average."""
    if len(values) < window:
        return list(values)
    result = []
    for i in range(len(values)):
        start = max(0, i - window + 1)
        result.append(sum(values[start:i + 1]) / (i - start + 1))
    return result


def _detect_overfitting(
    train_loss: Sequence[float],
    val_loss: Sequence[float],
    patience: int = 10,
) -> bool:
    """Detect overfitting: train loss decreasing while val loss increasing.

    Checks the last `patience` steps: if val_loss trend is upward while
    train_loss trend is downward, it's overfitting.
    """
    if len(train_loss) < patience * 2 or len(val_loss) < patience * 2:
        return False

    recent_train = train_loss[-patience:]
    recent_val = val_loss[-patience:]

    # Check trends using simple comparison of first/second half averages
    mid = patience // 2
    train_first_half = sum(recent_train[:mid]) / mid
    train_second_half = sum(recent_train[mid:]) / mid
    val_first_half = sum(recent_val[:mid]) / mid
    val_second_half = sum(recent_val[mid:]) / mid

    return train_second_half < train_first_half and val_second_half > val_first_half


def _detect_underfitting(
    train_loss: Sequence[float],
    val_loss: Sequence[float],
    threshold: float = 0.5,
) -> bool:
    """Detect underfitting: both losses remain high and barely decreasing."""
    if len(train_loss) < 10 or len(val_loss) < 10:
        return False

    # Check if recent losses are still high
    recent_train_avg = sum(train_loss[-5:]) / 5
    recent_val_avg = sum(val_loss[-5:]) / 5

    # Check if losses are barely decreasing
    early_train_avg = sum(train_loss[:5]) / 5
    early_val_avg = sum(val_loss[:5]) / 5

    train_decrease = early_train_avg - recent_train_avg
    val_decrease = early_val_avg - recent_val_avg

    # Underfitting if losses are still high and decreasing very slowly
    return (recent_train_avg > threshold and recent_val_avg > threshold
            and train_decrease < threshold * 0.1 and val_decrease < threshold * 0.1)


def _detect_no_convergence(
    loss_values: Sequence[float],
    patience: int = 20,
) -> bool:
    """Detect non-convergence: loss oscillating or flat over many steps."""
    if len(loss_values) < patience:
        return False

    recent = loss_values[-patience:]
    avg = sum(recent) / len(recent)
    variance = sum((x - avg) ** 2 for x in recent) / len(recent)

    # High variance relative to mean → oscillating
    if avg > 0 and variance / (avg ** 2) > 0.1:
        return True

    # Check if loss is essentially flat
    max_val = max(recent)
    min_val = min(recent)
    if avg > 0 and (max_val - min_val) / avg < 0.001:
        return True

    return False


def _detect_diverging(loss_values: Sequence[float]) -> bool:
    """Detect diverging training: loss increasing or becoming NaN/Inf."""
    if len(loss_values) < 5:
        return False

    # Check for NaN/Inf
    if any(v != v or abs(v) == float('inf') for v in loss_values[-5:]):
        return True

    # Check if recent loss is much larger than early loss
    early_avg = sum(loss_values[:5]) / 5
    recent_avg = sum(loss_values[-5:]) / 5

    return early_avg > 0 and recent_avg > early_avg * 3


def _find_best_step(
    metric_values: Sequence[float],
    metric_name: str,
    steps: Sequence[int],
) -> tuple[int | None, float | None]:
    """Find the step with the best metric value.

    For loss-like metrics (lower is better), find minimum.
    For accuracy-like metrics (higher is better), find maximum.
    """
    if not metric_values:
        return None, None

    loss_keywords = ('loss', 'error', 'cost')
    is_loss = any(kw in metric_name.lower() for kw in loss_keywords)

    if is_loss:
        best_idx = min(range(len(metric_values)), key=lambda i: metric_values[i])
    else:
        best_idx = max(range(len(metric_values)), key=lambda i: metric_values[i])

    best_step = steps[best_idx] if best_idx < len(steps) else None
    best_value = metric_values[best_idx]
    return best_step, best_value


def analyze_training_curves(payload: Mapping[str, Any]) -> dict:
    """Analyze training curves for a job and return issues/suggestions.

    Payload: {job_id: str, metric_name: str (default 'loss')}
    Returns: {job_id, issues, suggestions, best_step, best_metric_value,
              metric_name, total_steps, convergence_status}
    """
    job_id = str(payload.get('job_id') or '')
    metric_name = str(payload.get('metric_name') or 'loss')
    actor_context = _identity_actor(payload.get('actor_context'))

    if not job_id:
        return {'error': 'job_id is required'}

    # Fetch job metrics from training-core
    try:
        metric_kwargs = {
            'job_id': job_id,
            'metric_name': metric_name,
            'last_n': 500,
        }
        if actor_context is not None:
            metric_kwargs['actor_context'] = actor_context
        metrics_response = _call_training_core(
            'training.job.metrics',
            **metric_kwargs,
        )
    except Exception as exc:
        Log.error(f'[training-agent-optimizer] failed to fetch metrics for job {job_id}: {exc}')
        return {'job_id': job_id, 'error': f'failed to fetch metrics: {exc}'}

    if not metrics_response or not metrics_response.get('metrics'):
        return {
            'job_id': job_id,
            'issues': (),
            'suggestions': (),
            'best_step': None,
            'best_metric_value': None,
            'metric_name': metric_name,
            'total_steps': 0,
            'convergence_status': 'insufficient_data',
        }

    # Parse metrics into step/value sequences
    raw_metrics = metrics_response['metrics']
    steps = [int(m.get('step', i)) for i, m in enumerate(raw_metrics)]
    values = [float(m.get('value', 0)) for m in raw_metrics]

    # Also try to get validation metrics
    val_metric_name = metric_name.replace('train_', 'val_')
    if val_metric_name == metric_name:
        val_metric_name = f'val_{metric_name}'

    val_values = []
    try:
        val_metric_kwargs = {
            'job_id': job_id,
            'metric_name': val_metric_name,
            'last_n': 500,
        }
        if actor_context is not None:
            val_metric_kwargs['actor_context'] = actor_context
        val_response = _call_training_core(
            'training.job.metrics',
            **val_metric_kwargs,
        )
        if val_response and val_response.get('metrics'):
            val_values = [float(m.get('value', 0)) for m in val_response['metrics']]
    except Exception as exc:
        Log.warning(
            f'[training-agent-optimizer] failed to fetch validation metric '
            f'{val_metric_name!r} for job {job_id}: {exc}'
        )

    issues = []
    suggestions = []
    convergence_status = 'converging'

    if _detect_diverging(values):
        issues.append('diverging')
        suggestions.append('学习率可能过大，建议降低学习率（如当前 LR 的 1/10）')
        convergence_status = 'diverging'
    elif val_values and _detect_overfitting(values, val_values):
        issues.append('overfitting')
        suggestions.append('检测到过拟合：训练损失下降但验证损失上升')
        suggestions.append('建议增加正则化（dropout、weight decay）或减少训练轮数')
        suggestions.append('考虑使用早停（early stopping）策略')
        convergence_status = 'overfitting'
    elif val_values and _detect_underfitting(values, val_values):
        issues.append('underfitting')
        suggestions.append('检测到欠拟合：训练和验证损失均较高且下降缓慢')
        suggestions.append('建议增大模型容量或降低正则化强度')
        suggestions.append('检查数据预处理和标签是否正确')
        convergence_status = 'underfitting'
    elif _detect_no_convergence(values):
        issues.append('no_convergence')
        suggestions.append('损失函数未收敛：可能振荡或停滞')
        suggestions.append('建议调整学习率调度策略或检查梯度裁剪设置')
        convergence_status = 'no_convergence'

    best_step, best_value = _find_best_step(values, metric_name, steps)

    result = AnalysisResult(
        job_id=job_id,
        issues=tuple(issues),
        suggestions=tuple(suggestions),
        best_step=best_step,
        best_metric_value=best_value,
        metric_name=metric_name,
        total_steps=len(steps),
        convergence_status=convergence_status,
    )

    return {
        'job_id': result.job_id,
        'issues': result.issues,
        'suggestions': result.suggestions,
        'best_step': result.best_step,
        'best_metric_value': result.best_metric_value,
        'metric_name': result.metric_name,
        'total_steps': result.total_steps,
        'convergence_status': result.convergence_status,
    }


__all__ = [
    'analyze_training_curves',
    'AnalysisResult',
    'configure_analysis',
    'reset_analysis',
]
