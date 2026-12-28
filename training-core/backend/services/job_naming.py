"""训练任务名的自动生成。

用户在提交页留空任务名时，后端先落一个「入口脚本 · 提交时间」的占位名，
再由本模块异步用 LLM 依据真实上下文改写：代码提交信息、分支、数据集版本、
入口与参数。用户手填过名字则完全不介入（``name_source`` 保护）。

失败是常态路径：未配置模型、上游超时、输出不合规都保持占位名，不重试、
不阻断任务，也不向用户报错——名字只是可检索性优化，不是任务正确性的一部分。
"""
from __future__ import annotations

from typing import Mapping

from src.plugin_sdk import Log

__all__ = [
    'JOB_NAME_SOURCE_AUTO',
    'JOB_NAME_SOURCE_USER',
    'build_name_prompt',
    'generate_job_name_handler',
    'schedule_job_name_generation',
]

# 任务名的来源标记，落在 ``TrainingJob.name_source``。
JOB_NAME_SOURCE_USER = 'user'
JOB_NAME_SOURCE_AUTO = 'auto'

_NAME_INSTRUCTIONS = (
    '你为机器学习训练任务起一个便于日后检索的短名称。'
    '综合代码提交信息、分支、数据集与训练参数，概括这次训练在做什么；'
    '像资料库条目一样具体，不要泛泛说「训练任务」。'
    '使用与上下文相同的语言；不超过 24 个汉字或 60 个字符；'
    '只输出名称本身，不要引号、句号、解释或前缀。'
)


def _truncate(value: object, limit: int) -> str:
    """把任意值转成不超过 limit 字符的单行文本。"""
    text = ' '.join(str(value or '').split())
    return text[:limit]


def build_name_prompt(context: Mapping[str, object]) -> str:
    """把任务上下文拼成给模型的输入。

    只放与「这次训练在做什么」相关的信息，避免把内部 ID 或敏感数据喂给模型。

    Args:
        context: 含 entrypoint / args / commit_subject / branch / datasets 等键。

    Returns:
        模型输入正文。
    """
    lines: list[str] = []
    entry = _truncate(context.get('entrypoint'), 200)
    if entry:
        lines.append(f'入口命令：{entry}')
    args = _truncate(context.get('args'), 300)
    if args:
        lines.append(f'启动参数：{args}')
    commit_subject = _truncate(context.get('commit_subject'), 200)
    if commit_subject:
        lines.append(f'代码提交说明：{commit_subject}')
    branch = _truncate(context.get('branch'), 120)
    if branch:
        lines.append(f'代码分支：{branch}')
    datasets = _truncate(context.get('datasets'), 200)
    if datasets:
        lines.append(f'数据集：{datasets}')
    profile = _truncate(context.get('profile_name'), 120)
    if profile:
        lines.append(f'数据消费模板：{profile}')
    return '\n'.join(lines)


def _plugin():
    """返回当前插件实例；未绑定时抛 RuntimeError 由调用方降级。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件实例不可用')
    return plugin


def schedule_job_name_generation(plugin, job_id: str) -> None:
    """任务提交后入队一次名称生成。

    幂等键按 job 固定：重复提交只会有一个生成任务，避免模型被反复调用。

    Args:
        plugin: 插件实例（提供 ``host_enqueue_task``）。
        job_id: 任务 ID。
    """
    safe_id = str(job_id or '').strip()
    if not safe_id:
        return
    try:
        plugin.host_enqueue_task(
            'default',
            'training_core.generate_job_name',
            {'job_id': safe_id},
            idempotency_key=f'training-core:job-name:{safe_id}',
        )
    except Exception as exc:
        # 入队失败不影响任务本身：占位名依然可读。
        Log.warning(f'[training-core] 任务名生成入队失败 job={safe_id}: {type(exc).__name__}')


def generate_job_name_handler(payload: Mapping[str, object]) -> dict[str, object]:
    """worker 入口：读取任务上下文，调 LLM 生成名称并回写。

    Args:
        payload: 含 ``job_id`` 的 worker 载荷。

    Returns:
        执行结果摘要，供 worker 日志记录。
    """
    from .job_naming_context import collect_name_context

    if set(payload) - {'job_id'}:
        raise ValueError('任务命名参数无效')

    job_id = str(payload.get('job_id') or '').strip()
    if not job_id:
        return {'updated': False, 'reason': 'missing_job_id'}

    try:
        context = collect_name_context(job_id)
    except Exception as exc:  # noqa: BLE001 - 读上下文失败不应让 worker 重试到死信
        Log.warning(f'[training-core] 任务名上下文读取失败 job={job_id}: {type(exc).__name__}')
        return {'updated': False, 'reason': 'context_unavailable'}
    if context is None:
        return {'updated': False, 'reason': 'job_not_found_or_user_named'}

    prompt = build_name_prompt(context)
    if not prompt:
        return {'updated': False, 'reason': 'empty_context'}

    try:
        result = _plugin().ctx.llm.text(
            prompt=prompt,
            instructions=_NAME_INSTRUCTIONS,
            max_chars=60,
            timeout_seconds=60,
        )
    except Exception as exc:  # noqa: BLE001 - LLM 通道异常按不可用处理
        Log.debug(
            f'[training-core] 任务名生成通道异常 job={job_id}: '
            f'{type(exc).__name__}'
        )
        return {'updated': False, 'reason': 'generation_unavailable'}
    if not result.ok or not result.text.strip():
        # 静默降级：保留占位名，不重试、不告警给用户。
        Log.debug(f'[training-core] 任务名生成跳过 job={job_id}')
        return {'updated': False, 'reason': 'generation_unavailable'}

    return apply_job_name_handler({'job_id': job_id, 'name': result.text.strip()[:200], 'attempt': 0})


def apply_job_name_handler(payload: Mapping[str, object]) -> dict[str, object]:
    """worker 入口：把生成的任务名回写到任务记录。

    任务名已被用户改写或任务已消失时静默跳过；写入暂不可用时按
    30 秒间隔重试至上限（120 次），超时后放弃并保持占位名。

    Args:
        payload: 含 ``job_id`` / ``name`` / ``attempt`` 的 worker 载荷。

    Returns:
        执行结果摘要，供 worker 日志记录。

    Raises:
        ValueError: 回写参数非法。
    """
    from .job_naming_context import apply_generated_name

    job_id, name, attempt = payload.get('job_id'), payload.get('name'), payload.get('attempt')
    if (
        set(payload) != {'job_id', 'name', 'attempt'}
        or type(job_id) is not str or not job_id.strip() or len(job_id) > 128
        or type(name) is not str or not name.strip() or len(name) > 200
        or type(attempt) is not int or not 0 <= attempt <= 120
    ):
        raise ValueError('任务名称回写参数无效')
    try:
        updated = apply_generated_name(job_id, name)
        if updated is None:
            if attempt == 120:
                return {'updated': False, 'reason': 'write_timeout'}
            _plugin().host_enqueue_task(
                'default', 'training_core.apply_job_name',
                {'job_id': job_id, 'name': name, 'attempt': attempt + 1},
                delay_seconds=30,
                idempotency_key=f'training-core:apply-name:{job_id}:{attempt + 1}',
            )
            return {'updated': False, 'reason': 'deferred'}
    except Exception as exc:  # noqa: BLE001 - 回写失败只影响名称
        Log.warning(f'[training-core] 任务名写回失败 job={job_id}: {type(exc).__name__}')
        return {'updated': False, 'reason': 'write_failed'}
    return {'updated': updated, 'length': len(name)}
