"""训练曲线分析——自动识别训练过程中的常见问题。

分析任务已上报的指标，识别以下情形：
- 过拟合（训练损失下降、验证损失上升）
- 欠拟合（训练与验证损失均偏高且几乎不下降）
- 未收敛（损失振荡或长期停滞）
- 学习率问题（损失发散或下降过慢）
- 最优检查点建议

本服务是只读分析能力：只产出建议，绝不修改任务、实验或训练配置。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from src.plugin_sdk import Log


# 依赖注入接缝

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
    """进程内调用 core 领域 API（actor_context 缺省与剥离由注册表统一处理）。"""
    from ...inprocess_api import call_core_api

    return call_core_api(api_name, **kwargs)


_call_training_core = _default_call_training_core


def configure_analysis(call_training_core=None) -> None:
    """注入自定义的 training-core 调用实现，供测试替换领域 API。

    Args:
        call_training_core: 替代默认实现的调用函数；传 ``None`` 时保持现状。
    """
    global _call_training_core
    if call_training_core is not None:
        _call_training_core = call_training_core


def reset_analysis() -> None:
    """把 training-core 调用实现恢复为默认进程内实现。"""
    global _call_training_core
    _call_training_core = _default_call_training_core


@dataclass(frozen=True)
class AnalysisResult:
    """单个训练任务的曲线分析结论。

    Attributes:
        job_id: 被分析的训练任务 ID。
        issues: 命中的问题标签，如 ``overfitting``。
        suggestions: 面向用户的改进建议文本。
        best_step: 最优指标值所在的训练步；无数据时为 ``None``。
        best_metric_value: 最优指标值；无数据时为 ``None``。
        metric_name: 参与分析的主指标名称。
        total_steps: 参与分析的采样点数量。
        convergence_status: 收敛判定，取值 converging / overfitting /
            underfitting / no_convergence / diverging / insufficient_data。
    """

    job_id: str
    issues: tuple[str, ...]
    suggestions: tuple[str, ...]
    best_step: int | None
    best_metric_value: float | None
    metric_name: str
    total_steps: int
    convergence_status: str  # 取值：'converging'、'overfitting'、'underfitting'、'no_convergence'、'diverging'、'insufficient_data'


def _compute_moving_average(values: Sequence[float], window: int = 5) -> list[float]:
    """计算简单移动平均，用于平滑指标序列。

    Args:
        values: 原始指标序列。
        window: 平滑窗口长度。

    Returns:
        与输入等长的平滑序列；输入短于窗口时原样返回。
    """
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
    """检测过拟合：训练损失持续下降而验证损失上升。

    取最近 ``patience`` 步，比较前后半段均值：训练损失下降且验证损失上升即判定过拟合。

    Args:
        train_loss: 训练损失序列。
        val_loss: 验证损失序列。
        patience: 观察窗口步数。

    Returns:
        判定为过拟合返回 ``True``；样本不足或趋势不符返回 ``False``。
    """
    if len(train_loss) < patience * 2 or len(val_loss) < patience * 2:
        return False

    recent_train = train_loss[-patience:]
    recent_val = val_loss[-patience:]

    # 趋势判定：比较窗口内前一半与后一半的均值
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
    """检测欠拟合：训练与验证损失都仍偏高且下降极慢。

    Args:
        train_loss: 训练损失序列。
        val_loss: 验证损失序列。
        threshold: 判定「损失仍偏高」的绝对阈值。

    Returns:
        判定为欠拟合返回 ``True``；样本不足或下降明显返回 ``False``。
    """
    if len(train_loss) < 10 or len(val_loss) < 10:
        return False

    # 最近 5 步均值仍处高位
    recent_train_avg = sum(train_loss[-5:]) / 5
    recent_val_avg = sum(val_loss[-5:]) / 5

    # 与最初 5 步均值比较下降幅度
    early_train_avg = sum(train_loss[:5]) / 5
    early_val_avg = sum(val_loss[:5]) / 5

    train_decrease = early_train_avg - recent_train_avg
    val_decrease = early_val_avg - recent_val_avg

    # 损失仍高于阈值且下降幅度不足阈值的 10% 时判定欠拟合
    return (recent_train_avg > threshold and recent_val_avg > threshold
            and train_decrease < threshold * 0.1 and val_decrease < threshold * 0.1)


def _detect_no_convergence(
    loss_values: Sequence[float],
    patience: int = 20,
) -> bool:
    """检测未收敛：损失在最近若干步内振荡或长期停滞。

    Args:
        loss_values: 损失序列。
        patience: 观察窗口步数。

    Returns:
        判定为未收敛返回 ``True``；样本不足或趋势正常返回 ``False``。
    """
    if len(loss_values) < patience:
        return False

    recent = loss_values[-patience:]
    avg = sum(recent) / len(recent)
    variance = sum((x - avg) ** 2 for x in recent) / len(recent)

    # 相对均值方差过大 → 判定为振荡
    if avg > 0 and variance / (avg ** 2) > 0.1:
        return True

    # 极差相对均值极小 → 判定为停滞
    max_val = max(recent)
    min_val = min(recent)
    if avg > 0 and (max_val - min_val) / avg < 0.001:
        return True

    return False


def _detect_diverging(loss_values: Sequence[float]) -> bool:
    """检测训练发散：损失持续上升或出现 NaN/Inf。

    Args:
        loss_values: 损失序列。

    Returns:
        判定为发散返回 ``True``；样本不足或趋势正常返回 ``False``。
    """
    if len(loss_values) < 5:
        return False

    # NaN 与 Inf 检查
    if any(v != v or abs(v) == float('inf') for v in loss_values[-5:]):
        return True

    # 最近 5 步均值远超最初 5 步均值（3 倍以上）时判定发散
    early_avg = sum(loss_values[:5]) / 5
    recent_avg = sum(loss_values[-5:]) / 5

    return early_avg > 0 and recent_avg > early_avg * 3


def _find_best_step(
    metric_values: Sequence[float],
    metric_name: str,
    steps: Sequence[int],
) -> tuple[int | None, float | None]:
    """定位指标最优值所在的训练步。

    损失类指标（越小越好，名称含 loss/error/cost）取最小值；
    精度类指标（越大越好）取最大值。

    Args:
        metric_values: 指标值序列。
        metric_name: 指标名称，用于判定方向。
        steps: 与指标值一一对应的训练步序列。

    Returns:
        ``(最优步, 最优值)``；序列为空时返回 ``(None, None)``。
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
    """分析指定任务的训练曲线，返回问题标签、建议与最优检查点。

    Args:
        payload: 含 ``job_id``，可选 ``metric_name``（默认 loss）与 ``actor_context``。

    Returns:
        含 ``job_id``、``issues``、``suggestions``、``best_step``、
        ``best_metric_value``、``metric_name``、``total_steps`` 与
        ``convergence_status`` 的分析结论；缺 ``job_id`` 或指标拉取失败时含 ``error``。
    """
    job_id = str(payload.get('job_id') or '')
    metric_name = str(payload.get('metric_name') or 'loss')
    actor_context = _identity_actor(payload.get('actor_context'))

    if not job_id:
        return {'error': 'job_id is required'}

    # 从 training-core 拉取任务指标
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

    # 解析为步 / 值序列
    raw_metrics = metrics_response['metrics']
    steps = [int(m.get('step', i)) for i, m in enumerate(raw_metrics)]
    values = [float(m.get('value', 0)) for m in raw_metrics]

    # 按命名约定推导验证指标名并尝试拉取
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
