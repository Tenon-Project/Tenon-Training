"""训练代码仓库、上传包与不可变快照的服务边界。"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import re
import uuid as uuid_mod
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Mapping
from urllib.parse import urlsplit

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.logger import Log
from src.plugin_sdk.service import SecretDelegationAcceptance
from src.plugin_sdk.time import ensure_aware_datetime

from .. import _get_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, Forbidden, IDORError, NotFound, UpstreamUnavailable, ValidationError
from ..git_urls import validate_git_url as _validate_git_url
from ..repositories.code_delivery import CodeDeliveryRepository
from ..repositories.project_access import ProjectAccessRepository


def _normalized_project_id(project_id: str, field_name: str = 'project_id') -> str:
    """把项目标识符归一为规范 UUID；非 UUID 输入收敛为 400 而非穿透到 ORM 的 500。"""
    value = str(project_id or '').strip()
    try:
        normalized = str(uuid_mod.UUID(value))
    except (TypeError, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是规范 UUID') from exc
    if normalized != value:
        raise ValidationError(f'{field_name} 必须是规范 UUID')
    return normalized
from . import _common as _C
from ._auth import actor_required, caller_required
from .storage_limits import MAX_SIGNED_SINGLE_OBJECT_BYTES


_ARCHIVE_SUFFIXES: tuple[tuple[str, str], ...] = (
    ('.tar.gz', 'tar.gz'),
    ('.tgz', 'tar.gz'),
    ('.zip', 'zip'),
)
_REF_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/\-]{0,254}$')
_HASH_RE = re.compile(r'^[0-9a-f]{64}$')
_COMMIT_SHA_RE = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
_MAX_UPLOAD_BYTES = MAX_SIGNED_SINGLE_OBJECT_BYTES
_SNAPSHOT_READY = 'ready'
_SNAPSHOT_PENDING = 'pending'
_UPLOAD_PENDING = 'pending_upload'
_UPLOAD_VERIFYING = 'verifying'
_UPLOAD_READY = 'ready'
_UPLOAD_URL_TTL_SECONDS = 3600
_UPLOAD_EXPIRY_GRACE_SECONDS = 300
_MAX_INFLIGHT_UPLOADS_PER_USER = 4
_MAX_INFLIGHT_UPLOADS_PER_PROJECT = 16
_INFLIGHT_UPLOAD_STATUSES = (
    _UPLOAD_PENDING,
    _UPLOAD_VERIFYING,
)
CODE_UPLOAD_CLEANUP_TASK_TYPE = 'training_core.cleanup_code_uploads'


def _repository() -> CodeDeliveryRepository:
    """构造代码交付仓储实例。"""
    return CodeDeliveryRepository(_get_plugin().ctx.data)


def _data():
    """读取插件数据客户端。"""
    return _get_plugin().ctx.data


def _require_member(actor: ActorContext, project_id: str) -> None:
    """验证调用者属于目标项目。"""
    if actor.is_anonymous:
        raise IDORError('未授权')
    if actor.is_superuser or actor._is_service:
        return
    if not ProjectAccessRepository(_data()).is_member(project_id, user_id=actor.user_id):
        raise IDORError('不是项目成员')


def _project_or_404(project_id: str) -> object:
    """读取项目并统一转换不存在错误。"""
    if not _repository().project_exists(project_id):
        raise NotFound('项目不存在')
    return project_id


def _archive_format(source_filename: str) -> str:
    """根据文件名返回允许的代码包格式。"""
    lower_name = source_filename.strip().lower()
    for suffix, archive_format in _ARCHIVE_SUFFIXES:
        if lower_name.endswith(suffix):
            return archive_format
    raise ValidationError('代码包只支持 .tar.gz、.tgz 或 .zip 格式')




def _validate_ref(value: str, field_name: str) -> str:
    """校验分支、标签与 Git ref 的安全字符集。"""
    result = str(value or '').strip()
    if not _REF_RE.fullmatch(result) or '..' in result or result.endswith('.lock'):
        raise ValidationError(f'{field_name} 格式非法')
    return result


def _validate_content_hash(value: str) -> str:
    """校验代码包 SHA-256。"""
    normalized = str(value or '').strip().lower()
    if not _HASH_RE.fullmatch(normalized):
        raise ValidationError('content_hash 必须是 64 位小写 SHA-256')
    return normalized


def _response_repository(row: object) -> dict[str, object]:
    """序列化仓库绑定，永不返回 Secret 内容。

    ``web_url`` 是底层代码托管服务的网页入口。平台不向用户暴露该服务，
    因此这里只下发平台自己的克隆地址（``url``），不下发网页入口。

    Args:
        row: 仓库记录。

    Returns:
        用户可见的仓库摘要。
    """
    return {
        'id': str(row.public_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'url': str(row.url),
        'credential_ref': str(row.credential_ref or ''),
        'default_branch': str(row.default_branch or 'main'),
        'status': str(row.status),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }

def _response_snapshot(
    row: object,
    *,
    repository_public_id: str | None | object = ...,
    upload_package_public_id: str | None | object = ...,
) -> dict[str, object]:
    """序列化代码快照元数据。"""
    resolved_repository_id = (
        _snapshot_repository_public_id(row.repository_id)
        if repository_public_id is ... else repository_public_id
    )
    if upload_package_public_id is ...:
        resolved_upload_package_id = _repository().upload_public_ids(
            str(row.project_id), (str(row.upload_package_id),),
        ).get(str(row.upload_package_id)) if row.upload_package_id else None
    else:
        resolved_upload_package_id = upload_package_public_id
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'repository_id': resolved_repository_id,
        'upload_package_id': resolved_upload_package_id,
        'source_kind': str(row.source_kind),
        'commit_sha': str(row.commit_sha or ''),
        'commit_subject': str(row.commit_subject or ''),
        'commit_author': str(row.commit_author or ''),
        'committed_at': row.committed_at.isoformat() if row.committed_at else None,
        'content_hash': str(row.content_hash or ''),
        'object_key': str(row.object_key or ''),
        'size_bytes': int(row.size_bytes or 0),
        'branch': str(row.branch or ''),
        'ref': str(row.ref or ''),
        'archive_format': str(row.archive_format or 'tar.gz'),
        'status': str(row.status),
        'error_message': str(row.error_message or ''),
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }


def _response_upload(row: object) -> dict[str, object]:
    """序列化上传包元数据。"""
    return {
        'id': str(row.upload_id),
        'upload_id': str(row.upload_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'object_key': str(row.object_key),
        'content_hash': str(row.content_hash),
        'size_bytes': int(row.size_bytes),
        'source_filename': str(row.source_filename),
        'archive_format': str(row.archive_format),
        'status': str(row.status),
    }


def _snapshot_repository_public_id(repository_id: object) -> str | None:
    """按内部仓库 ID 解析公开 ID；仓库不存在或无仓库时返回 None。"""
    if repository_id in (None, ''):
        return None
    repository = _repository().repository_by_internal(str(repository_id))
    return str(repository.public_id) if repository is not None else None


def _storage_plugin() -> object:
    """获取已绑定的训练插件存储能力。"""
    plugin = _get_plugin()
    if plugin is None:
        raise ValidationError('training-core 插件未加载，无法访问对象存储')
    return plugin


def _mark_snapshot_enqueue_failed(snapshot_id: str, error: object) -> None:
    """在事务提交后的入队失败时终止快照，避免记录永久卡在处理中。"""
    message = re.sub(r'https?://[^\s]+', '[REDACTED_URL]', str(error or ''))[:500]
    _repository().mark_snapshot_enqueue_failed(
        snapshot_id, error=message or '代码镜像校验任务入队失败',
    )


def _enqueue_snapshot_materialization(snapshot_id: str, *, recover_pending: bool = False) -> None:
    """在提交后排队快照物化，并将队列不可用转为可恢复失败状态。"""
    try:
        _storage_plugin().host_enqueue_task(
            'default',
            'training_core.code_snapshot.materialize',
            {'snapshot_id': snapshot_id},
            idempotency_key=f'code-snapshot:{snapshot_id}',
        )
    except Exception as exc:
        if recover_pending:
            Log.warning(f'[training-core/code-snapshot] 首个代码镜像等待重投 snapshot={snapshot_id} error={type(exc).__name__}')
            return
        _mark_snapshot_enqueue_failed(snapshot_id, exc)
        snapshot = _repository().snapshot(snapshot_id)
        if snapshot is not None and snapshot.status == _SNAPSHOT_READY:
            return
        raise UpstreamUnavailable('代码镜像任务暂时无法加入队列', code='training.code_snapshot_enqueue_failed') from exc


def _presigned_put_url(result: object) -> str:
    """从受控存储返回值中读取 PUT URL。"""
    if isinstance(result, str):
        return result
    if isinstance(result, Mapping):
        value = result.get('url')
    else:
        value = result.url
    if not isinstance(value, str) or not value:
        raise ValidationError('对象存储未返回上传地址')
    return value


def register_managed_repository(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    url: str,
    default_branch: str = 'main',
    web_url: str = '',
) -> dict[str, object]:
    """由受权控制面以调用方选择的 UUID 幂等登记托管 Git 仓库。"""
    project_id = _normalized_project_id(project_id)
    _project_or_404(project_id)
    _require_member(actor, project_id)
    try:
        normalized_repository_id = str(uuid_mod.UUID(str(repository_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValidationError('repository_id 必须是 UUID') from exc
    if normalized_repository_id != repository_id:
        raise ValidationError('repository_id 必须是规范 UUID')
    safe_url = _validate_git_url(url, allow_loopback_ssh=True)
    safe_web_url = _validate_git_url(web_url) if web_url else ''
    if safe_web_url and urlsplit(safe_web_url).scheme not in {'http', 'https'}:
        raise ValidationError('仓库浏览地址无效')
    branch = _validate_ref(default_branch, 'default_branch')
    try:
        # 与代码页开通路径一致落 web_url（平台公开路径入口）：幂等登记按
        # external_id 收敛地址副本，editor_binding 亦要求 web_url 非空。
        row = _repository().create_repository({
            'project_id': project_id, 'url': safe_url, 'web_url': safe_web_url, 'credential_ref': '',
            'default_branch': branch, 'webhook_secret_ref': '', 'status': 'active',
            'created_by_id': actor.user_id,
        }, external_id=normalized_repository_id)
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    # 登记响应携带 web_url：工作区 provision 按完整地址对断言收敛结果；
    # 列表响应（_response_repository）维持原字段面。
    return {**_response_repository(row), 'web_url': str(row.web_url or '')}


@caller_required('training-workspace')
@actor_required(allow_observer=False)
def api_register_managed_repository(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    url: str,
    default_branch: str = 'main',
    web_url: str = '',
) -> dict[str, object]:
    """登记受管代码仓库（仅 training-workspace 可调用）。"""
    from src.plugin_sdk.runtime import get_actor_user_id
    from .scm_membership import ScmMembershipQuery, _membership_snapshot

    # 机器 service actor 不得走用户面登记；超级用户按宿主惯例与
    # _require_member 一致放行（项目属主可为超级用户，worker 代属主登记
    # 时宿主按真实资料重建 actor，超级用户标志必须与 membership 边界
    # 同口径，而不是在这里被单独拒绝）。
    if actor._is_service:
        raise IDORError()
    trusted_actor = get_actor_user_id(default=None)
    if trusted_actor is not None and trusted_actor != actor.user_id:
        raise IDORError()
    membership = _membership_snapshot(ScmMembershipQuery.parse({'project_id': project_id, 'user_id': actor.user_id}), managed=False)
    if membership['desired_role'] not in {'admin', 'write'}:
        raise IDORError()
    return register_managed_repository(
        actor,
        project_id=project_id,
        repository_id=repository_id,
        url=url,
        default_branch=default_branch,
        web_url=web_url,
    )


def list_repositories(actor: ActorContext, *, project_id: str) -> list[dict[str, object]]:
    """列出项目可见的代码仓库。"""
    project_id = _normalized_project_id(project_id)
    _project_or_404(project_id)
    _require_member(actor, project_id)
    native_access = actor.user_id > 0 and ProjectAccessRepository(_data()).is_member(project_id, user_id=actor.user_id)
    editable = actor.user_id > 0 and ProjectAccessRepository(_data()).can_edit_code(project_id, user_id=actor.user_id)
    can_add_files = 'plugin.source.add.commit' in read_optional_member(_get_plugin().ctx, lambda member: member.explicit_permissions, ())
    return [{**_response_repository(row), 'managed': row.external_id is not None,
             'can_edit': row.status == 'active' and row.external_id is not None and editable,
             'can_add_files': row.status == 'active' and row.external_id is not None and editable and can_add_files,
             'can_open': row.status == 'active' and (row.external_id is None or native_access),
             # 只有平台托管且凭据可用的仓库才支持分支与提交浏览；上传包仓库
             # 和外部 Git 地址都不提供 refs，提交选择器据此过滤避免空列表误导。
             'can_browse_refs': row.status == 'active' and row.external_id is not None}
            for row in _repository().repositories(project_id)]


def repository_catalog(actor: ActorContext, *, project_id: str) -> dict[str, object]:
    """列出代码仓库及开通状态。"""
    from ..repositories.managed_repositories import ManagedRepositoryRepository

    repositories = list_repositories(actor, project_id=project_id)
    failed = any(row['status'] == 'provisioning_failed' for row in repositories)
    operation = ManagedRepositoryRepository(_data()).by_project(project_id) if not repositories or failed else None
    if not repositories:
        failed = operation is not None and operation.state == 'failed'
    return {
        'list': repositories, 'provisioning_failed': failed,
        'code_platform_unavailable': failed and operation is not None and operation.error_code == 'provider_unavailable',
    }


def _require_snapshot_membership(actor: ActorContext, project_id: str) -> None:
    """发布代码镜像必须由项目写成员发起。

    ``_require_member`` 对系统管理员放行，但版本归档的材料化阶段会按创建人
    的项目成员角色复核（见 ``managed_snapshot_sources.source_spec``）：非成员
    超管会被 API 接受、Worker 再以通用 forbidden 失败，只留下一个失败版本。
    这里提前用同一口径拒绝并给出可理解的错误。
    """
    if actor.is_anonymous or actor._is_service or not actor.is_superuser:
        return
    from .scm_membership import ScmMembershipQuery, _membership_snapshot

    member = _membership_snapshot(ScmMembershipQuery(project_id, actor.user_id), managed=False)
    if member['desired_role'] not in {'admin', 'write'}:
        raise Forbidden('需要项目写权限才能发布代码镜像')


def default_training_snapshot(actor: ActorContext, project_id: str) -> str | None:
    """取项目默认代码镜像：唯一可浏览托管仓库默认分支的最新提交镜像。

    Args:
        actor: 调用身份。
        project_id: 项目标识符。

    Returns:
        就绪镜像的公开 ID；项目没有托管仓库时返回 None。

    Raises:
        ValidationError: 可浏览托管仓库不唯一、默认分支无提交时抛出。
    """
    from .code_refs import list_commits

    managed = [row for row in list_repositories(actor, project_id=project_id) if row['managed']]
    if not managed:
        return None
    active = [row for row in managed if row['can_browse_refs']]
    if len(active) != 1:
        raise ValidationError('无法确定项目代码仓库，请检查仓库状态')
    repository = active[0]
    branch = repository['default_branch']
    commits = list_commits(actor, project_id=project_id, repository_id=repository['id'],
                           ref=branch, page=1, limit=1)['list']
    if not commits:
        raise ValidationError('项目默认分支还没有提交')
    snapshot = ensure_snapshot_for_commit(
        actor, repository_id=repository['id'], commit_sha=commits[0]['sha'], branch_name=branch,
    )
    return _ready_training_code(snapshot)


def _ready_training_code(snapshot: dict[str, object]) -> str:
    """校验镜像状态可训练：就绪返回镜像 ID，准备中或不可用抛错。"""
    if snapshot['status'] in {'pending', 'running'}:
        raise ValidationError('正在准备项目代码', code='training.code.preparing', http_status=409)
    if snapshot['status'] != 'ready':
        raise ValidationError('项目代码暂不可用，请检查仓库状态')
    return str(snapshot['id'])


def selected_training_snapshot(actor: ActorContext, project_id: str, source: dict[str, str]) -> str:
    """绑定用户选定的 Git 提交；物化过程保持内部不可见。

    Args:
        actor: 调用身份，必须是项目写成员。
        project_id: 项目标识符。
        source: 选择来源，含 ``repository_id`` 与 ``commit_sha``。

    Returns:
        就绪镜像的公开 ID。

    Raises:
        NotFound: 仓库不存在、停用或不属于当前项目。
        ValidationError: 提交已不可用或镜像尚未就绪。
    """
    from .code_refs import commit_sha, list_commits

    repository_id = source['repository_id']
    sha = commit_sha(source['commit_sha'])
    repository = _repository().repository(repository_id)
    if repository is None or str(repository.project_id) != project_id or repository.status != 'active':
        raise NotFound('代码仓库不存在或不属于当前项目')
    _require_member(actor, project_id)
    _require_snapshot_membership(actor, project_id)
    commits = list_commits(actor, project_id=project_id, repository_id=repository_id,
                           ref=sha, page=1, limit=1)['list']
    if not commits or commits[0]['sha'] != sha:
        raise ValidationError('所选代码提交已不可用，请重新选择')
    return _ready_training_code(ensure_snapshot_for_commit(
        actor, repository_id=repository_id, commit_sha=sha,
    ))


def ensure_snapshot_for_commit(
    actor: ActorContext,
    *,
    repository_id: str,
    commit_sha: str,
    branch_name: str = '',
) -> dict[str, object]:
    """确保某个提交已有可用镜像，没有则创建并排队物化。

    按完整提交摘要复用代码副本，分支移动不影响已绑定的任务。

    Args:
        actor: 调用身份，必须是项目写成员。
        repository_id: 代码仓库公开 ID。
        commit_sha: 完整提交 SHA（40 或 64 位小写十六进制）。
        branch_name: 创建时选择的分支名，用于展示与审计。

    Returns:
        镜像响应字典，含 ``reused`` 标记。

    Raises:
        NotFound: 仓库不存在。
        ValidationError: 提交 SHA 非法。
    """
    repository = _repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    project_id = repository.project_id
    _require_member(actor, project_id)
    _require_snapshot_membership(actor, project_id)
    normalized_sha = str(commit_sha or '').strip().lower()
    if not _COMMIT_SHA_RE.fullmatch(normalized_sha):
        raise ValidationError('commit_sha 必须是完整 Git commit SHA')
    existing = _repository().snapshot_for_commit(
        repository_id=repository.id, commit_sha=normalized_sha,
    )
    if existing is not None:
        return {**_response_snapshot(existing), 'reused': True}
    snapshot, created = _repository().create_git_snapshot(
        repository,
        ref=normalized_sha,
        created_by_id=actor.user_id,
        deduplicate=True,
        commit_sha=normalized_sha,
        branch_name=branch_name,
    )
    if created:
        _enqueue_snapshot_materialization(snapshot.id)
    return {**_response_snapshot(snapshot), 'reused': not created}


def create_git_snapshot(
    actor: ActorContext,
    *,
    repository_id: str,
    ref: str = '',
    recover_pending: bool = False,
) -> dict[str, object]:
    """创建 Git 快照记录，并在事务提交后排队本插件 Worker。"""
    repository = _repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    project_id = repository.project_id
    _require_member(actor, project_id)
    _require_snapshot_membership(actor, project_id)
    target_ref = _validate_ref(ref or repository.default_branch, 'ref')
    snapshot, created = _repository().create_git_snapshot(
        repository, ref=target_ref, created_by_id=actor.user_id, deduplicate=recover_pending,
    )
    if created:
        _enqueue_snapshot_materialization(snapshot.id, recover_pending=recover_pending)
    return _response_snapshot(snapshot)


@actor_required(allow_observer=False)
def api_create_git_snapshot(
    actor: ActorContext,
    *,
    repository_id: str,
    ref: str = '',
    credential_delegation: str = '',
    credential_delegation_key: str = '',
) -> dict[str, object]:
    """按完整提交 SHA 创建 Git 快照，必要时绑定凭据委托后物化。

    Args:
        actor: 调用身份，必须是项目写成员。
        repository_id: 代码仓库公开 ID。
        ref: 完整 Git commit SHA（40 或 64 位小写十六进制）。
        credential_delegation: 可选的凭据委托令牌。
        credential_delegation_key: 委托目标密钥，须与 delegation 同时提供。

    Returns:
        镜像响应字典。

    Raises:
        ValidationError: 参数格式或委托约束不满足。
        NotFound: 仓库或镜像不存在。
    """
    commit = str(ref or '').strip().lower()
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit):
        raise ValidationError('ref 必须是完整 Git commit SHA')
    delegation = str(credential_delegation or '').strip()
    if credential_delegation is not None and not isinstance(
        credential_delegation,
        str,
    ):
        raise ValidationError('credential_delegation 必须是字符串')
    if len(delegation) > 8192:
        raise ValidationError('credential_delegation 过长')
    delegation_key = str(credential_delegation_key or '').strip()
    if bool(delegation) != bool(delegation_key):
        raise ValidationError('credential_delegation 与 key 必须同时提供')
    if delegation_key and not re.fullmatch(
        r'workspace-snapshot-[0-9a-f-]{36}',
        delegation_key,
    ):
        raise ValidationError('credential_delegation_key 格式非法')
    repository = _repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    from .workspace_continuation import require_workspace_continuation
    require_workspace_continuation(actor, repository.project_id, write=True)
    _require_member(actor, repository.project_id)
    should_accept_delegation = False
    snapshot, created = _repository().create_git_snapshot(
        repository, ref=commit, created_by_id=actor.user_id, deduplicate=True,
    )
    if delegation and snapshot.status == _SNAPSHOT_PENDING and not snapshot.credential_ref:
        should_accept_delegation = True
    elif created:
        _enqueue_snapshot_materialization(snapshot.id)
    if should_accept_delegation:
        _attach_snapshot_delegated_credential(
            actor,
            snapshot_id=snapshot.id,
            project_id=snapshot.project_id,
            delegation=delegation,
            delegation_key=delegation_key,
        )
        refreshed = _repository().snapshot(snapshot.id)
        if refreshed is None:
            raise NotFound('代码镜像不存在')
        snapshot = refreshed
    return _response_snapshot(snapshot)


def _attach_snapshot_delegated_credential(
    actor: ActorContext,
    *,
    snapshot_id: str,
    project_id: str,
    delegation: str,
    delegation_key: str,
) -> None:
    """接受目标绑定委托并把短期 SecretRef 绑定到单个快照。"""
    plugin = _get_plugin()
    if plugin is None:
        raise ValidationError('Secret 委托宿主能力不可用')
    try:
        accepted = plugin.host_accept_secret_delegation(
            delegation,
            expected_target_namespace=f'project-{project_id}',
            expected_target_key=delegation_key,
            expected_purpose='git-source-archive',
        )
    except Exception as exc:
        raise ValidationError('Git 版本凭据委托不可用') from exc

    if not isinstance(accepted, SecretDelegationAcceptance):
        raise ValidationError('Git 版本凭据委托返回类型非法')
    plugin_id = str(accepted.plugin_id or '')
    namespace = str(accepted.namespace or '')
    key = str(accepted.key or '')
    secret_ref = str(accepted.secret_ref or '')
    revoked = bool(accepted.revoked)
    expected_namespace = f'project-{project_id}'
    expected_prefix = f'plugin-secret://training-core/{expected_namespace}/'
    if (
        plugin_id != 'training-core'
        or namespace != expected_namespace
        or key != delegation_key
        or secret_ref != f'{expected_prefix}{key}'
        or revoked
    ):
        raise ValidationError('Git 版本凭据委托目标不符合约束')
    metadata = dict(accepted.metadata or {})
    if metadata.get('secret_delegation_purpose') != 'git-source-archive':
        raise ValidationError('Git 版本凭据委托用途不符合约束')
    if metadata.get('secret_delegation_issuer') != 'training-workspace' or metadata.get('secret_delegation_retain_source') is not True or not accepted.claim_token or not accepted.claim_id or accepted.claim_generation < 1:
        raise ValidationError('Git 版本凭据委托缺少受权认领')
    expires_at = accepted.expires_at
    if not isinstance(expires_at, datetime):
        raise ValidationError('Git 版本凭据委托缺少过期时间')
    expires_at = ensure_aware_datetime(expires_at)
    now = datetime.now(dt_timezone.utc)
    if (
        expires_at.timestamp() <= now.timestamp()
        or expires_at.timestamp() > now.timestamp() + 600
    ):
        raise ValidationError('Git 版本凭据委托过期时间不符合约束')
    expires_at = expires_at.astimezone(dt_timezone.utc)

    try:
        changed = _repository().attach_delegated_credential(
            snapshot_id=snapshot_id, project_id=project_id, key=key,
            secret_ref=secret_ref,
            masked_value=str(accepted.masked_value or '***ENCRYPTED***')[:120],
            expires_at=expires_at, actor_user_id=actor.user_id,
            claim_token=accepted.claim_token, claim_id=accepted.claim_id, claim_generation=accepted.claim_generation,
        )
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    if changed:
        _enqueue_snapshot_materialization(snapshot_id)


@actor_required(allow_observer=False)
def api_get_code_snapshot(
    actor: ActorContext,
    *,
    snapshot_id: str,
) -> dict[str, object]:
    """按 UUID 读取单个代码镜像的元数据。

    Args:
        actor: 调用身份，须通过项目成员与工作区续期校验。
        snapshot_id: 镜像公开 UUID。

    Returns:
        镜像响应字典。

    Raises:
        ValidationError: snapshot_id 不是规范 UUID。
        NotFound: 镜像不存在。
    """
    try:
        normalized_snapshot_id = str(uuid_mod.UUID(str(snapshot_id)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError('snapshot_id 必须是 UUID') from exc
    if normalized_snapshot_id != snapshot_id:
        raise ValidationError('snapshot_id 必须是规范 UUID')
    snapshot = _repository().snapshot(normalized_snapshot_id)
    if snapshot is None:
        raise NotFound('代码镜像不存在')
    from .workspace_continuation import require_workspace_continuation
    require_workspace_continuation(actor, _C.to_uuid_str(snapshot.project_id), write=False)
    _require_member(actor, _C.to_uuid_str(snapshot.project_id))
    return _response_snapshot(snapshot)


def prepare_upload_package(
    actor: ActorContext,
    *,
    project_id: str,
    source_filename: str,
    size_bytes: int,
    content_hash: str = '',
    absolute_url: bool = False,
) -> dict[str, object]:
    """签发用户代码包的受限直传地址，哈希由 Worker 从对象存储计算。"""
    project_id = _normalized_project_id(project_id)
    _project_or_404(project_id)
    _require_member(actor, project_id)
    filename = str(source_filename or '').strip()
    if not filename or len(filename) > 255 or '/' in filename or '\\' in filename:
        raise ValidationError('source_filename 格式非法')
    archive_format = _archive_format(filename)
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or not 0 < size_bytes <= _MAX_UPLOAD_BYTES:
        raise ValidationError('size_bytes 必须在 1 到 4 GiB 之间')
    supplied_hash = str(content_hash or '').strip()
    digest = _validate_content_hash(supplied_hash) if supplied_hash else ''
    upload_id = str(uuid_mod.uuid4())
    object_key = f'code-uploads/{project_id}/{upload_id}/source.{archive_format.replace(".", "_")}'
    now = datetime.now(dt_timezone.utc)
    try:
        row = _repository().prepare_upload({
            'project_id': project_id, 'upload_id': upload_id, 'object_key': object_key,
            'content_hash': digest, 'size_bytes': size_bytes, 'source_filename': filename,
            'archive_format': archive_format, 'status': _UPLOAD_PENDING,
            'created_by_id': actor.user_id,
        }, inflight_statuses=_INFLIGHT_UPLOAD_STATUSES,
            user_limit=_MAX_INFLIGHT_UPLOADS_PER_USER,
            project_limit=_MAX_INFLIGHT_UPLOADS_PER_PROJECT,
            now=now,
            pending_upload_cutoff=now - timedelta(
                seconds=_UPLOAD_URL_TTL_SECONDS + _UPLOAD_EXPIRY_GRACE_SECONDS,
            ))
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    try:
        address_options = {'absolute': True} if absolute_url else {}
        result = _storage_plugin().host_storage_presigned_put(
            object_key,
            expires_seconds=_UPLOAD_URL_TTL_SECONDS,
            content_type='application/octet-stream',
            max_size_bytes=size_bytes,
            **address_options,
        )
        url = _presigned_put_url(result)
    except Exception as exc:
        _repository().update_upload(row, status='failed')
        raise ValidationError('代码包上传地址签发失败') from exc
    return {**_response_upload(row), 'presigned_put_url': url}


def cleanup_stale_code_uploads(payload: Mapping[str, object] | None = None) -> dict[str, int]:
    """删除过期或失败的直传对象，并在删除后释放在途预留。"""
    value = dict(payload or {})
    if set(value) - {'limit'}:
        raise ValidationError('代码上传清理任务参数非法')
    limit = value.get('limit', 100)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValidationError('代码上传清理任务 limit 必须在 1 到 500 之间')
    now = datetime.now(dt_timezone.utc)
    upload_cutoff = now - timedelta(
        seconds=_UPLOAD_URL_TTL_SECONDS + _UPLOAD_EXPIRY_GRACE_SECONDS,
    )
    abandoned_cleanup_cutoff = now - timedelta(minutes=10)
    candidates = _repository().cleanup_candidates(
        upload_cutoff=upload_cutoff, abandoned_cutoff=abandoned_cleanup_cutoff, limit=limit,
    )

    result = {'claimed': 0, 'deleted': 0, 'failed': 0}
    for candidate in candidates:
        row = _repository().claim_cleanup(
            candidate.id, upload_cutoff=upload_cutoff,
            abandoned_cutoff=abandoned_cleanup_cutoff,
        )
        if row is None:
            continue
        object_key = row.object_key
        result['claimed'] += 1
        try:
            _storage_plugin().host_storage_delete(object_key)
        except Exception as exc:
            _repository().finish_cleanup(row, status='cleanup_failed')
            result['failed'] += 1
            Log.warning(
                '[training-core/code-upload] 过期对象清理失败: '
                f'{type(exc).__name__}'
            )
            continue
        _repository().finish_cleanup(row, status='expired')
        result['deleted'] += 1
    return result


@actor_required(allow_observer=False)
def api_prepare_upload_package(
    actor: ActorContext,
    *,
    project_id: str,
    source_filename: str,
    size_bytes: int,
    content_hash: str = '',
) -> dict[str, object]:
    """签发代码包直传地址的 API 入口，强制返回绝对 URL。

    Args:
        actor: 调用身份，须通过工作区续期校验。
        project_id: 项目标识符。
        source_filename: 源文件名。
        size_bytes: 包大小（字节）。
        content_hash: 可选的 SHA-256 预声明值。

    Returns:
        含 ``presigned_put_url`` 的上传包响应字典。

    Raises:
        ValidationError: 参数非法或地址签发失败。
        Conflict: 在途上传超过用户或项目限额。
    """
    from .workspace_continuation import require_workspace_continuation
    require_workspace_continuation(actor, project_id, write=True)
    return prepare_upload_package(
        actor,
        project_id=project_id,
        source_filename=source_filename,
        size_bytes=size_bytes,
        content_hash=content_hash,
        absolute_url=True,
    )


def complete_upload_package(actor: ActorContext, *, upload_id: str) -> dict[str, object]:
    """确认上传完成并异步校验对象后固化为可提交快照。"""
    package = _repository().upload(upload_id)
    if package is None:
        raise NotFound('代码上传包不存在')
    project_id = _normalized_project_id(package.project_id)
    _require_member(actor, project_id)
    if package.status in {'failed', 'expired', 'cleanup_pending'}:
        raise Conflict('代码镜像校验失败，请重新上传', code='training.code_snapshot_failed')
    if package.status not in {_UPLOAD_READY, _UPLOAD_VERIFYING, _UPLOAD_PENDING}:
        raise Conflict('代码上传包当前不可完成')
    package, snapshot, created = _repository().complete_upload(
        upload_id, created_by_id=actor.user_id,
    )
    if package is None:
        raise NotFound('代码上传包不存在')
    if snapshot is None:
        raise Conflict('代码上传包当前不可完成')
    if created:
        _enqueue_snapshot_materialization(snapshot.id)
    try:
        package, snapshot = _repository().upload_completion_state(upload_id, snapshot.id)
    except PluginConflictError as exc:
        raise Conflict('代码上传状态正在更新，请重试', code='training.code_snapshot_state_updating') from exc
    if package is None or snapshot is None:
        raise Conflict('代码上传包与版本状态异常，请重新上传')
    if snapshot.project_id != project_id or package.project_id != project_id or (
        snapshot.upload_package_id != package.id or snapshot.source_kind != 'upload'
        or snapshot.repository_id is not None or snapshot.object_key != package.object_key
        or snapshot.size_bytes != package.size_bytes or snapshot.archive_format != package.archive_format
        or snapshot.content_hash != package.content_hash
    ):
        raise Conflict('代码上传包与版本状态异常，请重新上传')
    if package.status == 'failed' or snapshot.status == 'failed' or package.status == 'expired':
        raise Conflict('代码镜像校验失败，请重新上传', code='training.code_snapshot_failed')
    if not (
        package.status == _UPLOAD_VERIFYING and snapshot.status in {'pending', 'running'}
        or package.status == _UPLOAD_READY and snapshot.status == _SNAPSHOT_READY
        and _HASH_RE.fullmatch(snapshot.content_hash)
    ):
        raise Conflict('代码上传包与版本状态异常，请重新上传')
    return {
        **_response_upload(package),
        'snapshot': _response_snapshot(
            snapshot, upload_package_public_id=package.upload_id,
        ),
    }


@actor_required(allow_observer=False)
def api_complete_upload_package(
    actor: ActorContext,
    *,
    project_id: str,
    upload_id: str,
) -> dict[str, object]:
    """确认上传完成的 API 入口，校验上传包归属当前项目。

    Args:
        actor: 调用身份，须通过工作区续期校验。
        project_id: 项目标识符。
        upload_id: 上传包公开 ID。

    Returns:
        上传包与镜像的合并响应字典。

    Raises:
        NotFound: 上传包不存在。
        IDORError: 上传包不属于当前项目。
        Conflict: 上传包状态异常。
    """
    from .workspace_continuation import require_workspace_continuation
    require_workspace_continuation(actor, project_id, write=True)
    _project_or_404(project_id)
    _require_member(actor, project_id)
    package = _repository().upload(upload_id)
    if package is None:
        raise NotFound('代码上传包不存在')
    if package.project_id != project_id:
        raise IDORError('代码上传包不属于当前项目')
    return complete_upload_package(actor, upload_id=upload_id)


def list_snapshots(actor: ActorContext, *, project_id: str) -> list[dict[str, object]]:
    """读取项目内部代码副本。"""
    project_id = _normalized_project_id(project_id)
    _project_or_404(project_id)
    _require_member(actor, project_id)
    repository = _repository()
    rows = repository.snapshots(project_id)
    internal_ids = tuple(sorted({
        str(row.repository_id) for row in rows if row.repository_id not in (None, '')
    }))
    public_ids = repository.repository_public_ids(internal_ids)
    upload_public_ids = repository.upload_public_ids(project_id, tuple(sorted({
        str(row.upload_package_id) for row in rows if row.upload_package_id not in (None, '')
    })))
    return [
        _response_snapshot(
            row,
            repository_public_id=(
                public_ids.get(str(row.repository_id))
                if row.repository_id not in (None, '') else None
            ),
            upload_package_public_id=upload_public_ids.get(str(row.upload_package_id)),
        )
        for row in rows
    ]


def resolve_snapshot_for_submission(
    actor: ActorContext,
    *,
    project_id: str,
    snapshot_id: str,
    ) -> dict[str, str]:
    """校验任务提交选中的可用快照，并返回持久描述符。"""
    project_id = _normalized_project_id(project_id)
    _require_member(actor, project_id)
    snapshot = _repository().snapshot(snapshot_id)
    if snapshot is None:
        raise NotFound('代码镜像不存在')
    if snapshot.project_id != str(project_id):
        raise IDORError('代码镜像不属于当前项目')
    if snapshot.status != _SNAPSHOT_READY:
        raise Conflict('代码镜像尚未准备完成')
    if not _HASH_RE.fullmatch(str(snapshot.content_hash or '')) or not str(snapshot.object_key or ''):
        raise Conflict('代码镜像元数据不完整')
    return {
        'snapshot_id': _C.to_uuid_str(snapshot.id),
        'object_key': str(snapshot.object_key),
        'content_hash': str(snapshot.content_hash),
        'archive_format': str(snapshot.archive_format),
        'commit_sha': str(snapshot.commit_sha or ''),
    }


@caller_required('training-runner-docker')
def resolve_snapshot_for_runner(snapshot_id: str) -> dict[str, str]:
    """仅供 Runner 在派发后获取短期下载地址，避免队列等待导致 URL 过期。

    该入口自行构造 service actor 绕过项目成员校验，因此必须先由可信调用
    上下文限定调用方，否则任何获得该 API 权限的插件都能凭 snapshot_id
    取走任意项目的代码镜像归档。

    Args:
        snapshot_id: 镜像公开 UUID。

    Returns:
        镜像描述符与预签名 GET 地址。

    Raises:
        NotFound: 镜像不存在或尚未就绪。
        ValidationError: 下载地址签发失败或为空。
    """
    snapshot = _repository().snapshot(snapshot_id)
    if snapshot is None or snapshot.status != _SNAPSHOT_READY:
        raise NotFound('可用代码镜像不存在')
    descriptor = resolve_snapshot_for_submission(
        ActorContext(user_id=0, service_caller_plugin_id='training-runner-docker', _is_service=True),
        project_id=snapshot.project_id,
        snapshot_id=snapshot_id,
    )
    try:
        url = _storage_plugin().host_storage_presigned_get(
            descriptor['object_key'],
            expires_seconds=3600,
            absolute=True,
        )
    except Exception as exc:
        raise ValidationError('代码镜像下载地址签发失败') from exc
    if not isinstance(url, str) or not url:
        raise ValidationError('代码镜像下载地址为空')
    return {**descriptor, 'presigned_url': url}


__all__ = (
    'CODE_UPLOAD_CLEANUP_TASK_TYPE',
    'api_complete_upload_package',
    'api_create_git_snapshot',
    'api_get_code_snapshot',
    'api_prepare_upload_package',
    'complete_upload_package',
    'cleanup_stale_code_uploads',
    'create_git_snapshot',
    'register_managed_repository',
    'api_register_managed_repository',
    'list_repositories',
    'list_snapshots',
    'prepare_upload_package',
    'resolve_snapshot_for_runner',
    'resolve_snapshot_for_submission',
)
