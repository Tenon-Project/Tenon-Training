"""training-cvat 领域 DTO 定义。

以冻结 dataclass 描述操作主体、CVAT 连接、导入任务、审计快照、
导出格式与 CVAT 资源/分页/异步请求等跨层数据结构。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Optional, Tuple


# CVAT 导入任务的合法状态集合（不可变 frozenset）。
IMPORT_STATES = frozenset({
    'queued',
    'exporting',
    'waiting_cvat',
    'importing',
    'validating',
    'completed',
    'failed',
    'cancelled',
})


@dataclass(frozen=True)
class ActorContext:
    """操作主体上下文，承载当前请求的用户身份。"""

    user_id: int
    username: str = ''
    is_superuser: bool = False

    @property
    def is_anonymous(self) -> bool:
        """判断主体是否为匿名用户（user_id 非正数）。"""
        return self.user_id <= 0


def actor_plugin_payload(actor: ActorContext) -> dict[str, object]:
    """将本地操作主体 DTO 序列化为跨插件 API 边界使用的载荷。

    Args:
        actor: 操作主体上下文，必须是 ActorContext 实例。

    Returns:
        包含 user_id/username/is_superuser 的字典。

    Raises:
        TypeError: actor 不是 ActorContext 实例时。
    """
    if not isinstance(actor, ActorContext):
        raise TypeError('actor must be an ActorContext')
    return {
        'user_id': actor.user_id,
        'username': actor.username,
        'is_superuser': actor.is_superuser,
    }


@dataclass(frozen=True)
class CvatConnectionDTO:
    """CVAT 连接的对外展示 DTO，不含 Token 明文。"""

    id: str
    project_id: str
    name: str
    base_url: str
    token_configured: bool
    organization_slug: str
    enabled: bool
    created_by_user_id: int
    last_test_status: str
    last_tested_at: Optional[datetime]
    last_test_version: str
    last_test_template_count: int
    last_test_error_code: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CvatConnectionCreate:
    """创建 CVAT 连接的命令参数，携带待配置的 Token 明文。"""

    name: str
    base_url: str
    token: str
    organization_slug: str = ''
    enabled: bool = True


@dataclass(frozen=True)
class CvatConnectionConfig:
    """CVAT 连接的内部配置视图，Token 以 Secret 引用保存。"""

    id: str
    project_id: str
    base_url: str
    token_secret_ref: str
    organization_slug: str = ''
    version: int = 0


@dataclass(frozen=True)
class CvatConnectionHealth:
    """CVAT 连接连通性测试结果。"""

    ok: bool
    name: str
    version: str


@dataclass(frozen=True)
class CvatImportRunDTO:
    """CVAT 导入任务的完整状态 DTO。

    覆盖导入生命周期（queued → exporting → waiting_cvat → importing →
    validating → completed/failed/cancelled）、目标数据集版本绑定、
    内容哈希与校验摘要、取消/忽略/取代等标志位。
    """

    id: str
    project_id: str
    connection_id: str
    source_kind: str
    source_id: int
    source_name_snapshot: str
    dataset_name: str
    template_id: str
    format_name_snapshot: str
    include_images: bool
    requested_version: str
    cvat_request_id: str
    status: str
    progress: int
    poll_count: int
    cancel_requested: bool
    dataset_id: Optional[str]
    dataset_version_id: Optional[str]
    consumption_profile_id: Optional[str]
    content_hash: str
    data_entry_path: str
    validation_summary: Mapping[str, object]
    error_code: str
    error_summary: str
    created_by_user_id: int
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime]
    dismissed: bool = False
    card_cancelled: bool = False
    superseded_by_id: Optional[str] = None
    target_dataset_id: Optional[str] = None
    target_branch_id: Optional[str] = None
    source_version_id: Optional[str] = None
    bootstrap_main: bool = False


@dataclass(frozen=True)
class CreateCvatImportCommand:
    """发起 CVAT 导入的命令参数。"""

    project_id: str
    connection_id: str
    source_kind: str
    source_id: int
    source_name: str
    template_id: str
    dataset_name: str
    version: str


@dataclass(frozen=True)
class CvatImportAuditSnapshotDTO:
    """导入审计快照 DTO，记录导出时的资源修订与标签 schema 哈希。"""

    id: str
    import_run_id: str
    resource_revision: str
    label_schema_hash: str
    exported_at: Optional[datetime]
    summary: Mapping[str, object]
    created_at: datetime


@dataclass(frozen=True)
class CvatExportFormat:
    """CVAT 数据集导出格式描述（维度、可导入/导出能力）。"""

    name: str
    enabled: bool
    dimension: str
    importable: bool
    exportable: bool


@dataclass(frozen=True)
class CvatResource:
    """CVAT 资源（项目或任务）的目录条目。"""

    id: int
    name: str
    updated_date: str
    subset: str = ''


@dataclass(frozen=True)
class CvatPage:
    """CVAT 分页结果：条目元组、总数与下一页游标。"""

    items: Tuple[CvatResource, ...]
    count: int
    next_page: Optional[int]


@dataclass(frozen=True)
class CvatAsyncRequest:
    """CVAT 异步请求状态（导出/导入任务的进度与结果地址）。"""

    id: str
    status: str
    progress: int
    message: str
    result_url: str
    operation: str


__all__ = (
    'ActorContext',
    'actor_plugin_payload',
    'CvatConnectionCreate',
    'CvatConnectionDTO',
    'CvatConnectionConfig',
    'CvatConnectionHealth',
    'CvatAsyncRequest',
    'CvatExportFormat',
    'CvatImportAuditSnapshotDTO',
    'CvatImportRunDTO',
    'CreateCvatImportCommand',
    'CvatPage',
    'CvatResource',
    'IMPORT_STATES',
)
