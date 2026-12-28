"""代码仓库分支与提交的持久化投影。

训练平台把仓库侧的分支与提交落库，使提交页、代码页与训练任务在不依赖
SCM Provider 实时响应的前提下也能读出一致的引用视图；Provider 不可用时
降级读本地缓存并明确提示，绝不伪装成空列表。

本模块只负责投影与解析，不改变仓库内容，也不参与镜像物化。
"""

from __future__ import annotations

from src.plugin_sdk.optional_member import has_optional_member, read_optional_member
import hashlib
import re
from datetime import datetime, timezone
from typing import Optional

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    RecordKey,
    UpdateRecord,
)

from ..exceptions import NotFound, ValidationError
from . import code_delivery as delivery
from . import code_refs

_BRANCH_FIELDS = ('id', 'name', 'head_commit_sha', 'is_default', 'is_protected', 'version')
_COMMIT_FIELDS = (
    'id', 'commit_sha', 'subject', 'author_name', 'committed_at', 'branch_id', 'version',
)
_COMMIT_SHA = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
_PREFIX_RE = re.compile(r'[0-9a-f]{7,64}')
_MAX_SYNC_COMMITS_PER_BRANCH = 100
_MAX_PREFIX_SCAN = 500
SYNC_TASK_TYPE = 'training_core.code_commit_sync'


def _stable_key(prefix: str, *values: object) -> str:
    """构造稳定幂等键。

    Args:
        prefix: 键前缀。
        *values: 参与哈希的标识值。

    Returns:
        幂等键字符串。
    """
    digest = hashlib.sha256('\0'.join(str(value) for value in values).encode()).hexdigest()
    return f'{prefix}:{digest}'[:128]


def _now() -> datetime:
    """返回当前时区感知时间。"""
    return datetime.now(timezone.utc)


def _parse_committed_at(value: object) -> Optional[datetime]:
    """解析 Provider 返回的提交时间。

    Args:
        value: ISO 8601 字符串或已解析时间。

    Returns:
        时间；无法解析时返回 None。
    """
    if isinstance(value, datetime):
        return value
    text = str(value or '').strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None


def _branch_rows(repository_id: str, *, name: str | None = None):
    """读取本地分支投影。

    Args:
        repository_id: 仓库 ID。
        name: 可选分支名过滤。

    Returns:
        记录列表。
    """
    filters = [DataFilter('repository_id', 'eq', repository_id)]
    if name is not None:
        filters.append(DataFilter('name', 'eq', name))
    return delivery._repository().branch_store().list(DataQuery(
        filters=tuple(filters),
        page_size=1 if name is not None else 500,
        select=_BRANCH_FIELDS,
    )).records


def _branch_store():
    """返回分支模型的声明式仓储。

    Returns:
        支持 create / update 的仓储对象。
    """
    return delivery._repository().branch_store()


def _commit_store():
    """返回提交模型的声明式仓储。

    Returns:
        支持 create / update / list 的仓储对象。
    """
    return delivery._repository().commit_store()


def _branch_value(row) -> dict[str, object]:
    """读取记录行字段。

    Args:
        row: 记录对象。

    Returns:
        字段字典。
    """
    return read_optional_member(row, lambda member: member.fields, {}) or {}


def _record_id(row) -> str:
    """读取记录主键。

    主键在 ``RecordDTO.key.id``，不随 ``fields`` 返回，因此不能从字段字典取。

    Args:
        row: 记录对象。

    Returns:
        主键字符串；缺失时返回空串。
    """
    key = read_optional_member(row, lambda member: member.key, None)
    return str(read_optional_member(key, lambda member: member.id, '') or '')


def _branch_id(rows, name: str) -> str:
    """在分支记录中查找指定分支的 ID。

    Args:
        rows: 分支记录序列。
        name: 分支名。

    Returns:
        分支 ID；未找到时返回空串。
    """
    for row in rows:
        if str(_branch_value(row).get('name') or '') == name:
            return _record_id(row)
    return ''


def sync_repository(actor, *, repository_id: str, limit: int = _MAX_SYNC_COMMITS_PER_BRANCH) -> dict[str, object]:
    """把仓库的分支与提交同步到本地投影。

    Args:
        actor: 已通过项目成员校验的调用身份。
        repository_id: 代码仓库公开 ID。
        limit: 每个分支拉取的提交条数上限。

    Returns:
        含分支数、提交数与默认分支的摘要。

    Raises:
        NotFound: 仓库不存在或不属于当前项目。
    """
    repository = delivery._repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    project_id = str(repository.project_id)
    delivery._require_member(actor, project_id)
    branch_page = code_refs.list_branches(
        actor, project_id=project_id, repository_id=repository_id,
    )
    default_branch = str(
        branch_page.get('default_branch') or repository.default_branch or 'main'
    )
    names = tuple(
        str(item.get('name') or '')
        for item in (branch_page.get('list') or ())
        if str(item.get('name') or '')
    )
    synced_branches = 0
    synced_commits = 0
    for name in names:
        commit_page = code_refs.list_commits(
            actor,
            project_id=project_id,
            repository_id=repository_id,
            ref=name,
            limit=limit,
        )
        commits = tuple(commit_page.get('list') or ())
        head_sha = str(commits[0].get('sha') or '') if commits else ''
        branch_id = _upsert_branch(
            project_id=project_id,
            repository_id=repository_id,
            name=name,
            head_sha=head_sha,
            is_default=(name == default_branch),
        )
        synced_branches += 1
        for commit in commits:
            if not _COMMIT_SHA.fullmatch(str(commit.get('sha') or '')):
                continue
            _upsert_commit(
                project_id=project_id,
                repository_id=repository_id,
                branch_id=branch_id,
                commit=commit,
            )
            synced_commits += 1
    return {
        'repository_id': repository_id,
        'branches': synced_branches,
        'commits': synced_commits,
        'default_branch': default_branch,
    }


def _upsert_branch(
    *,
    project_id: str,
    repository_id: str,
    name: str,
    head_sha: str,
    is_default: bool,
) -> str:
    """写入或更新单个分支投影。

    Args:
        project_id: 项目 ID。
        repository_id: 仓库 ID。
        name: 分支名。
        head_sha: 分支最新提交 SHA，可为空。
        is_default: 是否为默认分支。

    Returns:
        分支记录 ID。
    """
    store = _branch_store()
    rows = _branch_rows(repository_id, name=name)
    now = _now()
    if rows:
        row = rows[0]
        fields = _branch_value(row)
        update: dict[str, object] = {'synced_at': now}
        if head_sha and str(fields.get('head_commit_sha') or '') != head_sha:
            update['head_commit_sha'] = head_sha
        if bool(fields.get('is_default')) != is_default:
            update['is_default'] = is_default
        identifier = _record_id(row)
        if len(update) > 1:
            store.update(
                RecordKey(identifier),
                UpdateRecord(update),
                expected_version=read_optional_member(row, lambda member: member.version, None),
                select=_BRANCH_FIELDS,
            )
        return identifier
    created = store.create(CreateRecord({
        'project_id': project_id,
        'repository_id': repository_id,
        'name': name,
        'head_commit_sha': head_sha,
        'is_default': is_default,
        'is_protected': is_default,
        'synced_at': now,
    }), idempotency_key=_stable_key('code-branch', repository_id, name), select=_BRANCH_FIELDS)
    return _record_id(created)


def _upsert_commit(
    *,
    project_id: str,
    repository_id: str,
    branch_id: str,
    commit: dict[str, object],
) -> None:
    """写入或更新单个提交投影。

    Args:
        project_id: 项目 ID。
        repository_id: 仓库 ID。
        branch_id: 关联分支 ID，可为空。
        commit: Provider 归一后的提交条目。
    """
    store = _commit_store()
    sha = str(commit.get('sha') or '')
    payload = {
        'subject': str(commit.get('subject') or '')[:1000],
        'author_name': str(commit.get('author_name') or '')[:255],
        'committed_at': _parse_committed_at(commit.get('committed_at')),
        'synced_at': _now(),
    }
    rows = store.list(DataQuery(
        filters=(
            DataFilter('repository_id', 'eq', repository_id),
            DataFilter('commit_sha', 'eq', sha),
        ),
        page_size=1,
        select=_COMMIT_FIELDS,
    )).records
    if rows:
        row = rows[0]
        fields = _branch_value(row)
        update: dict[str, object] = {'synced_at': payload['synced_at']}
        if str(fields.get('subject') or '') != payload['subject']:
            update['subject'] = payload['subject']
        if str(fields.get('author_name') or '') != payload['author_name']:
            update['author_name'] = payload['author_name']
        if branch_id and str(fields.get('branch_id') or '') != branch_id:
            update['branch_id'] = branch_id
        store.update(
            RecordKey(_record_id(row)),
            UpdateRecord(update),
            expected_version=read_optional_member(row, lambda member: member.version, None),
            select=_COMMIT_FIELDS,
        )
        return
    store.create(CreateRecord({
        'project_id': project_id,
        'repository_id': repository_id,
        'branch_id': branch_id or None,
        'commit_sha': sha,
        'parent_shas_json': [],
        'tree_sha': '',
        **payload,
    }), idempotency_key=_stable_key('code-commit', repository_id, sha), select=_COMMIT_FIELDS)


def list_commits(
    actor,
    *,
    project_id: str,
    repository_id: str,
    branch: str = '',
    limit: int = 50,
) -> dict[str, object]:
    """读取本地提交投影。

    本地尚未同步时回源一次以确认引用存在，但不会把 Provider 结果直接当作
    已落库事实返回，避免同一份数据在不同请求里给出不同来源。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        repository_id: 仓库 ID。
        branch: 分支名；为空时使用仓库默认分支。
        limit: 返回条数上限。

    Returns:
        含 list / branch / source 的字典。

    Raises:
        NotFound: 仓库不存在或不属于当前项目。
    """
    repository = delivery._repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    if str(repository.project_id) != project_id:
        raise NotFound('代码仓库不属于当前项目')
    delivery._require_member(actor, project_id)
    selected_branch = branch or str(repository.default_branch or 'main')
    branch_id = _branch_id(_branch_rows(repository_id), selected_branch)
    filters = [DataFilter('repository_id', 'eq', repository_id)]
    if branch_id:
        filters.append(DataFilter('branch_id', 'eq', branch_id))
    rows = _commit_store().list(DataQuery(
        filters=tuple(filters),
        ordering=(DataSort('committed_at', 'desc'), DataSort('id', 'desc')),
        page_size=max(1, min(int(limit), 200)),
        select=_COMMIT_FIELDS,
    )).records
    if not rows:
        # 本地投影尚未建立时回源一次并把结果落库，否则首个打开页面的用户
        # 拿到的永远是空列表。回源失败再退回 Provider 直读结果。
        try:
            sync_repository(actor, repository_id=repository_id, limit=limit)
        except Exception:  # noqa: BLE001 - Provider 不可用时降级直读
            page = code_refs.list_commits(
                actor, project_id=project_id, repository_id=repository_id,
                ref=selected_branch, limit=limit,
            )
            provider_items = [
                {
                    'sha': str(item.get('sha') or ''),
                    'short_sha': str(item.get('sha') or '')[:7],
                    'subject': str(item.get('subject') or ''),
                    'author_name': str(item.get('author_name') or ''),
                    'committed_at': str(item.get('committed_at') or ''),
                }
                for item in (page.get('list') or ())
                if str(item.get('sha') or '')
            ]
            return {'list': provider_items, 'branch': selected_branch, 'source': 'provider'}
        rows = _commit_store().list(DataQuery(
            filters=tuple(filters),
            ordering=(DataSort('committed_at', 'desc'), DataSort('id', 'desc')),
            page_size=max(1, min(int(limit), 200)),
            select=_COMMIT_FIELDS,
        )).records
    return {
        'list': [_commit_payload(_branch_value(row)) for row in rows],
        'branch': selected_branch,
        'source': 'local' if rows else 'provider',
    }


def _commit_payload(fields: dict[str, object]) -> dict[str, object]:
    """把提交行转换为前端可直接消费的字典。

    Args:
        fields: 提交行字段。

    Returns:
        含 sha / subject / author 的字典。
    """
    sha = str(fields.get('commit_sha') or '')
    committed_at = fields.get('committed_at')
    return {
        'sha': sha,
        'short_sha': sha[:7],
        'subject': str(fields.get('subject') or ''),
        'author_name': str(fields.get('author_name') or ''),
        'committed_at': (
            committed_at.isoformat()
            if has_optional_member(committed_at, lambda member: member.isoformat)
            else str(committed_at or '')
        ),
    }


def resolve_ref(actor, *, project_id: str, repository_id: str, ref: str) -> dict[str, object]:
    """把分支、标签或 SHA 前缀解析为完整提交 SHA。

    解析顺序与 HuggingFace 的 revision 语义一致：完整 SHA → 唯一 SHA 前缀 →
    分支头。前缀命中多条时拒绝而不是任选其一。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        repository_id: 仓库 ID。
        ref: 待解析引用。

    Returns:
        含 sha / kind / ref 的字典。

    Raises:
        ValidationError: 引用为空或前缀歧义。
        NotFound: 无法解析。
    """
    value = str(ref or '').strip()
    if not value:
        raise ValidationError('ref 不能为空')
    repository = delivery._repository().repository(repository_id)
    if repository is None or repository.status != 'active':
        raise NotFound('代码仓库不存在或已停用')
    if str(repository.project_id) != project_id:
        raise NotFound('代码仓库不属于当前项目')
    delivery._require_member(actor, project_id)
    lowered = value.lower()
    if _COMMIT_SHA.fullmatch(lowered):
        return {'sha': lowered, 'kind': 'commit', 'ref': value}
    if _PREFIX_RE.fullmatch(lowered):
        rows = _commit_store().list(DataQuery(
            filters=(DataFilter('repository_id', 'eq', repository_id),),
            page_size=_MAX_PREFIX_SCAN,
            select=('commit_sha',),
        )).records
        matches = sorted({
            str(_branch_value(row).get('commit_sha') or '')
            for row in rows
            if str(_branch_value(row).get('commit_sha') or '').startswith(lowered)
        })
        if len(matches) == 1:
            return {'sha': matches[0], 'kind': 'commit_prefix', 'ref': value}
        if len(matches) > 1:
            raise ValidationError('ref 前缀存在歧义，请提供更长的 SHA')
    rows = _branch_rows(repository_id, name=value)
    if rows:
        head = str(_branch_value(rows[0]).get('head_commit_sha') or '')
        if _COMMIT_SHA.fullmatch(head):
            return {'sha': head, 'kind': 'branch', 'ref': value}
        raise NotFound('分支尚无可用提交')
    page = code_refs.list_branches(
        actor, project_id=project_id, repository_id=repository_id,
    )
    for branch in page.get('list') or ():
        if str(branch.get('name') or '') == value:
            return {'sha': '', 'kind': 'branch', 'ref': value}
    raise NotFound('无法解析该引用')


def bind_snapshot_commit(
    *,
    snapshot_id: str,
    project_id: str,
    repository_id: str,
    commit_sha: str,
    branch: str,
    commit_subject: str = '',
    commit_author: str = '',
    committed_at: str = '',
) -> None:
    """把已就绪镜像绑定到提交投影，并回写分支头。

    镜像与提交是两层事实：镜像由 ``content_hash`` 锚定不可变字节，提交投影
    只是浏览索引。绑定失败不应影响镜像可用性，因此本函数不做业务异常转换，
    由调用方决定是否吞掉。

    Args:
        snapshot_id: 镜像 ID。
        project_id: 项目 ID。
        repository_id: 仓库内部 ID。
        commit_sha: 完整提交 SHA。
        branch: 取源时使用的分支名，可为空。
        commit_subject: 提交说明。
        commit_author: 提交作者。
        committed_at: 提交时间（ISO 8601）。
    """
    if not commit_sha or not _COMMIT_SHA.fullmatch(commit_sha):
        return
    commit_store = _commit_store()
    rows = commit_store.list(DataQuery(
        filters=(
            DataFilter('repository_id', 'eq', repository_id),
            DataFilter('commit_sha', 'eq', commit_sha),
        ),
        page_size=1,
        select=_COMMIT_FIELDS,
    )).records
    commit_id = _record_id(rows[0]) if rows else ''
    if not commit_id:
        created = commit_store.create(CreateRecord({
            'project_id': project_id,
            'repository_id': repository_id,
            'branch_id': None,
            'commit_sha': commit_sha,
            'subject': str(commit_subject or '')[:1000],
            'author_name': str(commit_author or '')[:255],
            'author_email': '',
            'parent_shas_json': [],
            'tree_sha': '',
            'committed_at': _parse_committed_at(committed_at),
            'synced_at': _now(),
        }), idempotency_key=_stable_key('code-commit', repository_id, commit_sha),
            select=_COMMIT_FIELDS)
        commit_id = _record_id(created)
    if commit_id:
        delivery._repository().snapshot_store().update(
            RecordKey(snapshot_id),
            UpdateRecord({'commit_id': commit_id, 'branch_name': str(branch or '')[:255]}),
            select=('id',),
        )
    if not branch:
        return
    branch_rows = _branch_rows(repository_id, name=branch)
    if not branch_rows:
        return
    row = branch_rows[0]
    fields = _branch_value(row)
    if str(fields.get('head_commit_sha') or '') == commit_sha:
        return
    _branch_store().update(
        RecordKey(_record_id(row)),
        UpdateRecord({'head_commit_sha': commit_sha, 'synced_at': _now()}),
        expected_version=read_optional_member(row, lambda member: member.version, None),
        select=_BRANCH_FIELDS,
    )


def sync_repository_task(payload: dict[str, object]) -> dict[str, object]:
    """Worker 入口：按仓储级任务同步分支与提交。

    Args:
        payload: 含 repository_id 与 project_id 的任务载荷。

    Returns:
        同步摘要。

    Raises:
        ValidationError: 载荷非法。
    """
    repository_id = str(payload.get('repository_id') or '').strip()
    if not repository_id:
        raise ValidationError('repository_id 不能为空')
    repository = delivery._repository().repository(repository_id)
    if repository is None:
        raise NotFound('代码仓库不存在')
    actor = _project_actor(str(repository.project_id))
    return sync_repository(actor, repository_id=repository_id)


def _project_actor(project_id: str):
    """构造仅用于本地同步的读身份。

    同步只读取 Provider 与本地投影，不写业务事实，因此使用服务身份即可；
    ``sync_repository`` 仍会校验项目成员，这里显式声明为服务调用。

    Args:
        project_id: 项目 ID。

    Returns:
        服务身份 ActorContext。
    """
    from ..dtos import ActorContext

    return ActorContext(user_id=0, service_caller_plugin_id='training-core', _is_service=True)


__all__ = (
    'SYNC_TASK_TYPE',
    'bind_snapshot_commit',
    'list_commits',
    'resolve_ref',
    'sync_repository',
    'sync_repository_task',
)
