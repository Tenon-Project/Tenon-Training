"""项目代码仓库的自动开通。

代码仓库属于项目的基础设施，跟随项目生命周期由系统自动创建：项目创建事件
到达后排队一次托管仓库开通任务，用户既不需要也不能手动新建仓库。

本模块只负责把「开通意图」幂等地写入托管操作表并入队；真正的远端创建由
`managed_repositories.worker` 调用 Workspace / SCM 完成。失败（常见于代码
平台短暂不可用）由 `managed-repository-reconciler` 周期任务重试。
"""
from __future__ import annotations

import re
from typing import Mapping

from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.logger import Log
from src.plugin_sdk.service import PluginService

from .. import _require_plugin
from ..exceptions import Conflict, ValidationError
from ..managed_repository_contracts import ManagedRepositoryCreate, ManagedRepositoryOperation, canonical_id, positive
from ..repositories.code_delivery import CodeDeliveryRepository
from ..repositories.managed_repositories import ManagedRepositoryRepository

# 与托管仓库契约的字符集一致：字母数字开头，允许 . _ -，最长 100。
_REPOSITORY_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
# slug 与项目名都不符合仓库名契约时的稳定回退前缀。
_FALLBACK_PREFIX = 'code'
# 结论性仓库状态：使用中，或用户显式归档（不再自动重建）。
# `provisioning` / `provisioning_failed` 必须允许继续推进，否则一次平台
# 抖动就会让该项目的自动开通永久失效。
_SETTLED_REPOSITORY_STATUSES = frozenset({'active', 'archived'})


def _repository_name(project_id: str) -> str:
    """由项目 slug / 名称推导仓库名，保证重复入队时得到同一个名字。

    只读取推导需要的两列，避免为取名付出整条项目记录的契约成本。
    中文项目名不满足托管仓库的字符集，此时回退到「前缀 + 项目短标识」，
    仍然稳定且同项目内唯一。
    """
    row = _require_plugin().ctx.data.repository('Project').get(
        key=RecordKey(project_id), select=('slug', 'name'),
    )
    if row is not None:
        for field in ('slug', 'name'):
            text = str(row.fields.get(field) or '').strip()
            if _REPOSITORY_NAME.fullmatch(text) is not None:
                return text
    return f'{_FALLBACK_PREFIX}-{project_id.replace("-", "")[:12]}'


def _idempotency_key(project_id: str) -> str:
    """自动开通的稳定幂等键：同一项目只对应一个托管仓库操作。"""
    return f'auto-repository:{project_id}'


def _has_settled_repository(project_id: str) -> bool:
    """项目是否已经有结论性的仓库（使用中或用户显式归档）。

    归档是用户的显式决定，不再自动重建；`provisioning` 与
    `provisioning_failed` 都不在此列——前者是开通中断的中间态，后者是
    开通失败留下的行，两者都必须允许后续 rearm/retry 重新推进。
    """
    return any(
        row.status in _SETTLED_REPOSITORY_STATUSES
        for row in CodeDeliveryRepository(_require_plugin().ctx.data).repositories(project_id)
    )


def ensure_project_repository(
    project_id: str,
    *,
    owner_user_id: int,
    allow_retry: bool = False,
) -> bool:
    """幂等地为项目开通代码仓库。

    调用方必须在数据库事务之外执行：本函数会写托管操作表并投递 Worker 任务。
    返回是否新提交了一次开通请求。

    ``allow_retry=False``（默认）时绝不复活失败操作：失败的重试策略只在
    `managed_repositories.reconcile` 里由 `rearm_candidates` 统一决定（错误码
    白名单、代次上限、冷却窗口），否则补建等旁路会绕过全部约束形成热循环。
    """
    plugin = _require_plugin()
    project_id = canonical_id(project_id)
    positive(owner_user_id)
    if _has_settled_repository(project_id):
        return False
    repository = ManagedRepositoryRepository(plugin.ctx.data)
    try:
        request = ManagedRepositoryCreate.parse(
            {'name': _repository_name(project_id), 'description': ''},
            project_id=project_id,
            user_id=owner_user_id,
            idempotency_key=_idempotency_key(project_id),
        )
        record, created = repository.request(request)
    except Conflict as error:
        if error.code != 'training.repository.idempotency_conflict':
            raise
        # 项目改名后重新推导的名字与既有操作不一致；此时以库中记录为准，
        # 不要因幂等冲突让该项目永久开通不成功。
        record = repository.by_project(project_id)
        if record is None:
            raise
        created = False
    if created:
        _enqueue(plugin, record)
        return True
    if not allow_retry or record.state != 'failed':
        # 已有在途/已终结操作：交给 reconciler 按统一策略推进。
        return False
    try:
        revived = repository.retry(
            record.id, user_id=owner_user_id, expected_version=record.version,
        )
    except Conflict:
        return False
    _enqueue(plugin, revived)
    return True


def _enqueue(plugin: 'PluginService', record: ManagedRepositoryOperation) -> None:
    """把开通操作投递给 Worker；投递失败由 reconciler 兜底。"""
    from .managed_repositories import _enqueue as enqueue_operation

    enqueue_operation(plugin, record)


_EVENT_NAME = 'training.project.created'
_SOURCE_PLUGIN = 'training-core'


def _event_payload(event_data: object) -> dict[str, object] | None:
    """把事件总线投递的载荷归一为字典；无法识别的形状直接忽略。"""
    if isinstance(event_data, Mapping):
        return dict(event_data)
    if type(event_data) is PluginEvent and isinstance(event_data.data, Mapping):
        return dict(event_data.data)
    return None


def _verified_payload(event_data: PluginEvent) -> dict[str, object] | None:
    """校验事件身份后再取载荷。

    事件总线按事件名分发，任何持有 `event.publish` 的插件都能发布同名事件；
    因此必须核对事件名与来源插件，否则别的插件可以为任意项目伪造开通请求。

    宿主侧 `bind_event_handler` 始终先做 `PluginEvent.from_any` 归一，
    所以处理器只会收到 `PluginEvent`；不做裸 mapping 兼容分支。
    """
    if type(event_data) is not PluginEvent:
        Log.warning('[training-core/auto-repository] 收到非 PluginEvent 载荷，忽略')
        return None
    if event_data.name != _EVENT_NAME or event_data.source_plugin != _SOURCE_PLUGIN:
        Log.warning(
            f'[training-core/auto-repository] 拒绝非本域项目创建事件 '
            f'name={event_data.name} source={event_data.source_plugin}'
        )
        return None
    return _event_payload(event_data)


def _project_owner(project_id: str) -> int | None:
    """从数据层读取项目负责人；不信任事件载荷里的用户身份。

    返回 None 表示项目不存在或已归档，此时不应开通仓库。
    """
    row = _require_plugin().ctx.data.repository('Project').get(
        key=RecordKey(project_id), select=('owner_user_id', 'archived'),
    )
    if row is None or row.fields.get('archived') is not False:
        return None
    owner_user_id = row.fields.get('owner_user_id')
    return owner_user_id if type(owner_user_id) is int and owner_user_id > 0 else None


def on_project_created(event_data: object) -> None:
    """消费 `training.project.created`，为新建项目自动开通代码仓库。

    事件由 Outbox 在项目创建事务提交后发布，因此这里不在事务内，
    可以安全地写操作表并入队 Worker 任务。负责人一律以数据层为准。
    """
    payload = _verified_payload(event_data)
    if payload is None:
        return
    project_id = payload.get('project_id')
    if type(project_id) is not str:
        Log.warning('[training-core/auto-repository] 项目创建事件载荷无效，跳过自动开通')
        return
    try:
        project_id = canonical_id(project_id)
    except ValidationError:
        Log.warning('[training-core/auto-repository] 项目标识非法，跳过自动开通')
        return
    owner_user_id = _project_owner(project_id)
    if owner_user_id is None:
        Log.warning(
            f'[training-core/auto-repository] 项目不存在或已归档，跳过自动开通 project={project_id}',
        )
        return
    try:
        ensure_project_repository(project_id, owner_user_id=owner_user_id)
    except (ValidationError, Conflict) as exc:
        Log.warning(
            f'[training-core/auto-repository] 自动开通被拒绝 project={project_id} '
            f'code={exc.code}'
        )

    except Exception as exc:
        # 事件已发布；失败不能让 Outbox 重投，交给 reconciler 与手工入口兜底。
        Log.warning(
            f'[training-core/auto-repository] 自动开通失败 project={project_id} '
            f'error={type(exc).__name__}'
        )


__all__ = (
    'ensure_project_repository',
    'on_project_created',
)
