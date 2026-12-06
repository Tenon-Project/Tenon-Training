"""代码仓库就绪后自动准备首个代码镜像。

代码仓库由系统随项目自动开通（见 `auto_repository`）。但训练提交要求选择
一个 `ready` 的代码镜像，否则用户必须先到代码页手动「发布为代码镜像」——
这与「仓库自动无感管理」自相矛盾。

本模块接在 `training.code_repository.ready` 事件之后（Outbox 事务外），
为该仓库的默认分支建一次快照，使新项目创建后即可直接提交训练。

幂等性：
- 已有任意 `ready`/`pending`/`running` 快照时直接跳过，不重复建。
- 入队键含仓库 id，重复投递同一事件不会产生第二个快照。
"""
from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.logger import Log
from src.plugin_sdk.service import PluginService

from ..exceptions import NotFound, ValidationError
from ..repositories.code_delivery import CodeDeliveryRepository
from ..repositories.outbox_publisher import OutboxPublishRecord

def enqueue_first_snapshot(plugin: PluginService, record: OutboxPublishRecord) -> None:
    """`training.code_repository.ready` 的消费入口：建首个代码镜像。

    事件载荷由 `ManagedRepositoryRepository._event` 写入，包含 project_id /
    repository_id / actor_user_id。准备记录写入失败时由 Outbox 重试，
    已落库记录的入队失败由快照恢复任务处理。
    """
    payload = record.payload
    # OutboxPublishRecord.payload 是只读 Mapping（mappingproxy），不是 dict；
    # 用 Mapping 判断，否则真实投递时会被误判为「载荷缺失」而静默跳过。
    if not isinstance(payload, Mapping):
        Log.warning('[training-core/snapshot-bootstrap] 仓库就绪事件载荷缺失，跳过自动准备')
        return
    project_id = payload.get('project_id')
    repository_id = payload.get('repository_id')
    actor_user_id = payload.get('actor_user_id')
    if type(project_id) is not str or type(repository_id) is not str:
        Log.warning('[training-core/snapshot-bootstrap] 仓库就绪事件标识无效，跳过自动准备')
        return
    if type(actor_user_id) is not int or actor_user_id < 1:
        Log.warning('[training-core/snapshot-bootstrap] 仓库就绪事件缺少执行人，跳过自动准备')
        return
    try:
        created = ensure_first_snapshot(
            plugin, project_id=project_id, repository_id=repository_id,
            actor_user_id=actor_user_id,
        )
        if created:
            Log.info(
                f'[training-core/snapshot-bootstrap] 已自动准备首个代码镜像 '
                f'project={project_id} repository={repository_id}'
            )
    except (NotFound, ValidationError) as error:
        Log.warning(
            f'[training-core/snapshot-bootstrap] 自动准备被拒绝 '
            f'repository={repository_id} error={type(error).__name__}'
        )


def ensure_first_snapshot(
    plugin: PluginService, *, project_id: str, repository_id: str, actor_user_id: int,
) -> bool:
    """仓库还没有任何进行中或可用的代码镜像时，为其默认分支建一个。

    返回是否新提交了快照创建请求。调用方必须在数据库事务之外执行。

    ``repository_id`` 来自托管操作（= 写入 ``CodeRepository.external_id`` 的
    远端标识），因此用 `repository()` 的 public_id 语义查找。
    """
    from . import code_delivery as delivery
    from ..dtos import ActorContext

    repository_access = CodeDeliveryRepository(plugin.ctx.data)
    repository = repository_access.repository(repository_id)
    if repository is None:
        return False
    if repository.project_id != project_id:
        # 事件与仓库归属不一致：拒绝，避免跨项目误建。
        Log.warning(
            f'[training-core/snapshot-bootstrap] 仓库归属与事件不一致 '
            f'repository={repository_id}'
        )
        return False
    if repository.status != 'active':
        # 只处理真正可用的仓库；archived/失效仓库不再自动建版本。
        return False
    if repository_access.has_prepared_or_pending_snapshot(repository):
        return False
    actor = ActorContext(user_id=actor_user_id, username='', is_superuser=False)
    delivery.create_git_snapshot(
        actor, repository_id=repository_id, ref=repository.default_branch, recover_pending=True,
    )
    return True


__all__ = (
    'enqueue_first_snapshot',
    'ensure_first_snapshot',
)
