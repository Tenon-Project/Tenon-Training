"""节点按进程加速器采样的启停策略。

训练任务运行期间打开 per-process GPU 采样可以让加速器曲线归因到具体任务
（``job_id_hint``），但采样状态是**节点级**的：同一节点上可能有多个任务。

因此这里采用保守策略：

- 派发成功后只做「确保开启」，不做覆盖写：已有其他任务开启时保持其参数。
- 清理时先读当前状态，只有确认本 Runner 是该节点的最后一个活跃任务才关闭，
  否则保留采样，避免打断其他任务的曲线。

所有失败都只记日志：采样是增强能力，节点未开启安全开关、缺少 NVML 或端口
未授权时，任务本身仍必须正常派发与清理。
"""
from __future__ import annotations

from typing import Callable, Optional

from src.plugin_sdk import Log


PLUGIN_ID = 'training-runner-docker'

# 采样参数：1 秒粒度实时采集并逐秒上报，不超过宿主端口上限。
DEFAULT_SAMPLE_INTERVAL_SECONDS = 1
DEFAULT_BATCH_SECONDS = 1
DEFAULT_MAX_SAMPLES_PER_BATCH = 60


def _sampling_actor(actor_context: dict, node_uuid: str) -> dict:
    """构造仅限当前节点的采样 actor。

    宿主端口按 actor 的真实可见节点集合裁决，并拒绝自报超级用户；Runner
    的派发信封里没有 ``allowed_nodes``，采样只针对本任务已分配的节点，
    因此这里把申请范围收窄为单个节点，并固定 ``is_superuser`` 为 False
    （该字段本就不应参与采样授权）。
    """
    return {
        'user_id': int(actor_context.get('user_id') or 0),
        'is_superuser': False,
        'allowed_nodes': [node_uuid],
    }


def ensure_sampling_enabled(
    *,
    actor_context: dict,
    node_uuid: str,
    job_id: str,
    enable: Optional[Callable[[dict, str], None]],
    read_config: Optional[Callable[[dict, str], object]],
    is_node_busy: Callable[[str, str], bool],
) -> bool:
    """确保节点已开启 per-process GPU 采样。

    Args:
        actor_context: 任务提交者身份，供宿主做节点访问校验。
        node_uuid: 任务分配到的节点。
        job_id: 当前任务 ID，仅用于日志定位。
        enable: 宿主 ``host_enable_per_process_gpu`` 适配器。
        read_config: 宿主 ``host_get_per_process_gpu_config`` 适配器。
        is_node_busy: 判断该节点是否还有其它活跃任务；有则跳过重配。

    Returns:
        是否新发起了启用动作（已有其它任务在采样时返回 ``False``）。
    """
    if enable is None or read_config is None:
        return False
    if not node_uuid:
        return False
    actor = _sampling_actor(actor_context, node_uuid)
    try:
        current = read_config(actor, node_uuid)
    except Exception as exc:
        Log.warning(
            f'[{PLUGIN_ID}] 读取节点按进程加速器采样配置失败 node={node_uuid} '
            f'job={job_id}: {type(exc).__name__}: {exc}'
        )
        current = None

    if _is_enabled(current):
        # 已有任务开启采样：沿用其参数，避免覆盖其他任务的配置。
        return False
    if is_node_busy(node_uuid, job_id):
        # 其他任务已在用该节点，交由应当前状态即可。
        return False

    try:
        enable(
            actor,
            node_uuid,
            sample_interval_seconds=DEFAULT_SAMPLE_INTERVAL_SECONDS,
            batch_seconds=DEFAULT_BATCH_SECONDS,
            max_samples_per_batch=DEFAULT_MAX_SAMPLES_PER_BATCH,
        )
    except Exception as exc:
        # 节点未开 safe.per_proc_gpu、缺少 pynvml 或未授权都会走到这里。
        Log.warning(
            f'[{PLUGIN_ID}] 启用节点按进程加速器采样未生效 node={node_uuid} '
            f'job={job_id}: {type(exc).__name__}: {exc}'
        )
        return False
    return True


def release_sampling(
    *,
    actor_context: dict,
    node_uuid: str,
    job_id: str,
    disable: Optional[Callable[[dict, str], None]],
    is_node_busy: Callable[[str, str], bool],
) -> bool:
    """在节点上已无其它任务时关闭采样。

    Args:
        actor_context: 任务提交者身份。
        node_uuid: 任务分配到的节点。
        job_id: 刚结束的任务 ID，用于判断是否还有其它活跃任务。
        disable: 宿主 ``host_disable_per_process_gpu`` 适配器。
        is_node_busy: 判断该节点是否还有其它活跃任务。

    Returns:
        是否发起了关闭动作。
    """
    if disable is None or not node_uuid:
        return False
    if is_node_busy(node_uuid, job_id):
        # 仍有其它任务在跑：保留采样，避免打断它们的曲线。
        return False
    try:
        disable(_sampling_actor(actor_context, node_uuid), node_uuid)
    except Exception as exc:
        Log.info(
            f'[{PLUGIN_ID}] 关闭节点按进程加速器采样未生效 node={node_uuid} '
            f'job={job_id}: {type(exc).__name__}'
        )
        return False
    return True


def _is_enabled(config: object) -> bool:
    """判断宿主返回的采样配置是否已启用。

    宿主返回的配置可能是映射，也可能是不可变配置对象；直接对对象做真值
    判断会恒为真，导致关闭后再也无法重新开启。这里仅对映射取值，其余
    形态按"未知即视为未开启"处理，由 `ensure_sampling_enabled` 重新启用。
    """
    if isinstance(config, dict):
        return bool(config.get('enabled'))
    return False


def node_has_other_active_job(node_uuid: str, job_id: str) -> bool:
    """判断节点上是否还有除当前任务外的活跃执行。

    采样是节点级的，只有确认没有其它任务依赖它时才允许关闭。
    """
    from . import state_cache

    try:
        handle_ids = state_cache.list_active_execs()
    except Exception as exc:
        # 读不到活跃索引时按"仍在使用"处理，宁可保留采样也不误关。
        Log.debug(f'[{PLUGIN_ID}] 读取活跃执行失败，按占用处理: {exc}')
        return True
    for handle_id in handle_ids or ():
        try:
            exec_state = state_cache.load_exec_state(handle_id)
        except Exception:
            continue
        if not isinstance(exec_state, dict):
            continue
        if str(exec_state.get('node_uuid') or '') != node_uuid:
            continue
        if str(exec_state.get('job_id') or '') == job_id:
            continue
        return True
    return False


__all__ = (
    'DEFAULT_BATCH_SECONDS',
    'DEFAULT_MAX_SAMPLES_PER_BATCH',
    'DEFAULT_SAMPLE_INTERVAL_SECONDS',
    'PLUGIN_ID',
    'ensure_sampling_enabled',
    'node_has_other_active_job',
    'release_sampling',
)