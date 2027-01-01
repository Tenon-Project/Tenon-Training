"""项目代码仓库的只读引用浏览服务。

代码页展示「仓库 → 分支/提交 → 文件树」，全部读数经宿主中性 SCM Provider
转发到 Gitea 后端；面板不暴露 Gitea 原生界面，也不在前端拼装远端 URL。
"""
from __future__ import annotations

import hashlib
import re
import uuid

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.runtime import get_actor_user_id

from .. import _get_plugin
from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, UpstreamUnavailable, ValidationError
from . import code_delivery as delivery

# 分支/提交列表变化不频繁；60 秒缓存可挡掉代码页在 Tab 间来回切换造成的重复远端调用。
REFS_CACHE_TTL_SECONDS = 60
REFS_CACHE_NAMESPACE = 'code_refs'

# Gitea egress 单响应上限 1 MiB，页大小必须显式限定。
DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 50
MAX_PAGE = 10_000
MAX_PATH_LENGTH = 512
INDEX_MAX_PAGE = 100
INDEX_BATCH_PAGES = 4
INDEX_PAGE_SIZE = 300

_COMMIT_SHA = re.compile(r'^[0-9a-f]{40}(?:[0-9a-f]{24})?$')
_REF = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/\-]{0,254}$')


def _canonical_uuid(value: object, field: str) -> str:
    """把路径或载荷中的 UUID 归一为规范形式。"""
    try:
        return str(uuid.UUID(str(value)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError(f'{field} 必须是 UUID') from exc


def _positive_int(value: object, field: str, *, maximum: int, default: int) -> int:
    """解析正整数参数并施加上限。"""
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        raise ValidationError(f'{field} 必须是整数')
    try:
        parsed = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValidationError(f'{field} 必须是整数') from exc
    if not 1 <= parsed <= maximum:
        raise ValidationError(f'{field} 超出允许范围')
    return parsed


def page_number(value: object) -> int:
    """归一化页码，缺省第 1 页。"""
    return _positive_int(value, 'page', maximum=MAX_PAGE, default=1)


def page_size(value: object) -> int:
    """归一化页大小，缺省 30，上限 50。"""
    return _positive_int(value, 'limit', maximum=MAX_PAGE_SIZE, default=DEFAULT_PAGE_SIZE)


def commit_sha(value: object) -> str:
    """校验完整 commit SHA。"""
    text = str(value or '').strip().lower()
    if not _COMMIT_SHA.fullmatch(text):
        raise ValidationError('commit 必须是完整的提交 SHA')
    return text


def ref_name(value: object, *, default: str) -> str:
    """校验分支或 tag 名。"""
    text = str(value or '').strip() or str(default or '').strip()
    if not _REF.fullmatch(text) or '..' in text or text.endswith('.lock'):
        raise ValidationError('ref 格式非法')
    return text


def archive_path(value: object) -> str:
    """校验仓库内相对路径。"""
    text = str(value or '').strip()
    if not text:
        return ''
    if len(text) > MAX_PATH_LENGTH or text.startswith('/') or '\\' in text:
        raise ValidationError('path 格式非法')
    if any(part in {'', '.', '..'} for part in text.split('/')):
        raise ValidationError('path 格式非法')
    return text


def _repository_row(project_id: str, repository_id: str) -> object:
    """读取本项目内的仓库绑定，拒绝跨项目与已归档。"""
    row = delivery._repository().repository(repository_id)
    if row is None:
        raise NotFound('代码仓库不存在')
    if row.project_id != project_id:
        raise IDORError('代码仓库不属于当前项目')
    if row.status != 'active':
        raise ValidationError('代码仓库尚未就绪')
    return row


def _remote_repository_id(row) -> str:
    """返回 Gitea 侧稳定的仓库标识（托管仓库的 external_id）。"""
    external = str(row.external_id or '')
    if not external:
        raise ValidationError('该仓库不支持在线浏览')
    return external


def _call_provider(operation: str, payload: dict) -> object:
    """经宿主中性 SCM Provider 调用只读仓库引用操作。"""
    try:
        plugin = _get_plugin()
        return plugin.host_call_scm_provider(operation, payload)
    except Exception as exc:
        raise UpstreamUnavailable('代码平台暂时不可用，请稍后重试') from exc


def _cache_key(repository_id: str, suffix: str) -> CacheKey:
    """构造内容寻址缓存键。"""
    digest = hashlib.sha256(f'{repository_id}:{suffix}'.encode('utf-8')).hexdigest()
    return CacheKey({'fingerprint': digest})


def _cached(plugin, repository_id: str, suffix: str) -> object:
    """读取缓存；未命中返回 None。"""
    try:
        return plugin.ctx.cache.namespace(REFS_CACHE_NAMESPACE).get(
            key=_cache_key(repository_id, suffix), default=None,
        )
    except Exception:
        return None


def _store_cache(plugin, repository_id: str, suffix: str, value: object, *, ttl_seconds: int | None = None) -> None:
    """写入缓存；缓存故障不影响主流程。"""
    try:
        plugin.ctx.cache.namespace(REFS_CACHE_NAMESPACE).set(
            key=_cache_key(repository_id, suffix),
            value=value,
            ttl_seconds=int(ttl_seconds or REFS_CACHE_TTL_SECONDS),
        )
    except Exception:
        return


_IMMUTABLE_COMMIT_CACHE_TTL_SECONDS = 600
_MUTABLE_REF_CACHE_TTL_SECONDS = 30


def list_branches(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    page: object = None,
    limit: object = None,
) -> dict[str, object]:
    """列出仓库分支（短 TTL 缓存挡掉 Tab 来回切换的重复远端调用）。"""
    project_id = _canonical_uuid(project_id, 'project_id')
    repository_id = _canonical_uuid(repository_id, 'repository_id')
    delivery._project_or_404(project_id)
    delivery._require_member(actor, project_id)
    row = _repository_row(project_id, repository_id)
    external_id = _remote_repository_id(row)
    normalized_page, normalized_limit = page_number(page), page_size(limit)
    plugin = _get_plugin()
    suffix = f'branches:{normalized_page}:{normalized_limit}'
    cached = _cached(plugin, repository_id, suffix)
    if isinstance(cached, dict):
        return cached
    result = _call_provider('repository.branches', {
        'actor': {'user_id': get_actor_user_id(default=0)},
        'project_id': project_id,
        'code_repository_id': external_id,
        'page': normalized_page,
        'limit': normalized_limit,
    })
    response = _parse_branches(result, default_branch=str(row.default_branch or 'main'))
    _store_cache(plugin, repository_id, suffix, response, ttl_seconds=_MUTABLE_REF_CACHE_TTL_SECONDS)
    return response


def list_commits(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    ref: object = None,
    page: object = None,
    limit: object = None,
) -> dict[str, object]:
    """列出指定引用上的提交历史（短 TTL 缓存，按 project_id 隔离作者信息）。"""
    project_id = _canonical_uuid(project_id, 'project_id')
    repository_id = _canonical_uuid(repository_id, 'repository_id')
    delivery._project_or_404(project_id)
    delivery._require_member(actor, project_id)
    row = _repository_row(project_id, repository_id)
    external_id = _remote_repository_id(row)
    selected_ref = ref_name(ref, default=str(row.default_branch or 'main'))
    normalized_page, normalized_limit = page_number(page), page_size(limit)
    plugin = _get_plugin()
    suffix = f'commits:{project_id}:{selected_ref}:{normalized_page}:{normalized_limit}'
    cached = _cached(plugin, repository_id, suffix)
    if isinstance(cached, dict):
        return cached
    result = _call_provider('repository.commits', {
        'actor': {'user_id': get_actor_user_id(default=0)},
        'project_id': project_id,
        'code_repository_id': external_id,
        'ref': selected_ref,
        'page': normalized_page,
        'limit': normalized_limit,
    })
    response = _parse_commits(result, selected_ref, project_id=project_id, plugin=plugin)
    _store_cache(plugin, repository_id, suffix, response, ttl_seconds=_MUTABLE_REF_CACHE_TTL_SECONDS)
    return response


def browse_tree(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    commit: object,
    path: object = None,
) -> dict[str, object]:
    """列出某个提交下指定目录的内容。"""
    project_id = _canonical_uuid(project_id, 'project_id')
    repository_id = _canonical_uuid(repository_id, 'repository_id')
    delivery._project_or_404(project_id)
    delivery._require_member(actor, project_id)
    row = _repository_row(project_id, repository_id)
    external_id = _remote_repository_id(row)
    sha = commit_sha(commit)
    normalized_path = archive_path(path)
    plugin = _get_plugin()
    suffix = f'tree:{sha}:{normalized_path}'
    cached = _cached(plugin, repository_id, suffix)
    if isinstance(cached, dict):
        return cached
    result = _call_provider('repository.tree', {
        'actor': {'user_id': get_actor_user_id(default=0)},
        'project_id': project_id,
        'code_repository_id': external_id,
        'commit': sha,
        'path': normalized_path,
    })
    response = _parse_tree(result, sha, normalized_path)
    _store_cache(plugin, repository_id, suffix, response, ttl_seconds=_IMMUTABLE_COMMIT_CACHE_TTL_SECONDS)
    return response


def search_tree(actor: ActorContext, *, project_id: str, repository_id: str, commit: object, query: object, page: object = None) -> dict[str, object]:
    """Search bounded recursive tree pages for the authorized immutable commit."""
    project_id = _canonical_uuid(project_id, 'project_id')
    repository_id = _canonical_uuid(repository_id, 'repository_id')
    delivery._project_or_404(project_id)
    delivery._require_member(actor, project_id)
    row = _repository_row(project_id, repository_id)
    external_id = _remote_repository_id(row)
    sha = commit_sha(commit)
    text = str(query or '').strip()
    if not 1 <= len(text) <= 128 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValidationError('搜索词格式非法')
    start = _positive_int(page, 'page', maximum=INDEX_MAX_PAGE, default=1)
    plugin = _get_plugin()
    matches = []
    seen = set()
    truncated = False
    current_page = start
    for current_page in range(start, min(start + INDEX_BATCH_PAGES, INDEX_MAX_PAGE + 1)):
        suffix = f'index:{sha}:{current_page}'
        result = _cached(plugin, repository_id, suffix)
        if not isinstance(result, dict):
            result = _call_provider('repository.tree', {
                'actor': {'user_id': get_actor_user_id(default=0)},
                'project_id': project_id, 'code_repository_id': external_id,
                'commit': sha, 'path': '', 'index_page': current_page,
            })
        if not isinstance(result, dict) or result.get('commit') != sha or result.get('path') != '' or result.get('page') != current_page or type(result.get('truncated')) is not bool or not isinstance(result.get('entries'), list) or len(result['entries']) > INDEX_PAGE_SIZE:
            raise UpstreamUnavailable('代码平台返回的搜索索引无效')
        entries = _parse_tree(result, sha, '')['entries']
        for entry in entries:
            if archive_path(entry['path']) != entry['path'] or entry['name'] != entry['path'].rsplit('/', 1)[-1]:
                raise UpstreamUnavailable('代码平台返回的搜索路径无效')
            if text.casefold() in entry['path'].casefold() and entry['path'] not in seen:
                matches.append(entry)
                seen.add(entry['path'])
        truncated = result['truncated']
        _store_cache(plugin, repository_id, suffix, {**result, 'entries': entries})
        if not truncated:
            break
    return {'commit': sha, 'path': '', 'entries': matches, 'query': text, 'page': start,
            'truncated': truncated, 'next_page': current_page + 1 if truncated and current_page < INDEX_MAX_PAGE else None}


def read_file(
    actor: ActorContext,
    *,
    project_id: str,
    repository_id: str,
    commit: object,
    path: object,
) -> dict[str, object]:
    """读取单个文件的只读内容。"""
    project_id = _canonical_uuid(project_id, 'project_id')
    repository_id = _canonical_uuid(repository_id, 'repository_id')
    delivery._project_or_404(project_id)
    delivery._require_member(actor, project_id)
    row = _repository_row(project_id, repository_id)
    external_id = _remote_repository_id(row)
    sha = commit_sha(commit)
    normalized_path = archive_path(path)
    if not normalized_path:
        raise ValidationError('path 不能为空')
    plugin = _get_plugin()
    suffix = f'file:{sha}:{normalized_path}'
    cached = _cached(plugin, repository_id, suffix)
    if isinstance(cached, dict):
        return cached
    result = _call_provider('repository.file', {
        'actor': {'user_id': get_actor_user_id(default=0)},
        'project_id': project_id,
        'code_repository_id': external_id,
        'commit': sha,
        'path': normalized_path,
    })
    response = _parse_file(result, sha, normalized_path)
    _store_cache(plugin, repository_id, suffix, response, ttl_seconds=_IMMUTABLE_COMMIT_CACHE_TTL_SECONDS)
    return response


def _parse_branches(result: object, *, default_branch: str) -> dict[str, object]:
    """校验并归一分支列表响应。"""
    if not isinstance(result, dict):
        raise UpstreamUnavailable('代码平台返回的分支列表无效')
    items = result.get('list')
    if not isinstance(items, list):
        raise UpstreamUnavailable('代码平台返回的分支列表无效')
    branches = []
    for item in items:
        if not isinstance(item, dict):
            raise UpstreamUnavailable('代码平台返回的分支条目无效')
        name = str(item.get('name') or '')
        if not name or not _REF.fullmatch(name):
            raise UpstreamUnavailable('代码平台返回的分支名无效')
        branches.append({'name': name})
    return {
        'list': branches,
        'page': page_number(result.get('page')),
        'limit': page_size(result.get('limit')),
        'has_more': bool(result.get('has_more')),
        'default_branch': str(result.get('default_branch') or default_branch),
    }


def _parse_commits(result: object, ref: str, *, project_id: str | None = None, plugin=None) -> dict[str, object]:
    """校验并归一提交列表响应。"""
    if not isinstance(result, dict) or not isinstance(result.get('list'), list):
        raise UpstreamUnavailable('代码平台返回的提交列表无效')
    commits = []
    identities: dict[int, dict] = {}
    if project_id is not None and plugin is not None:
        from ..repositories.project_access import ProjectAccessRepository
        from .identity import commit_author_summary_map
        candidate_ids = {
            item['author_user_id'] for item in result['list']
            if isinstance(item, dict) and type(item.get('author_user_id')) is int
            and 0 < item['author_user_id'] <= 2**31 - 1
            and item.get('author_name') == f"sm-u-{item['author_user_id']}"
        }
        if candidate_ids:
            access = ProjectAccessRepository(plugin.ctx.data)
            batch_fn = getattr(access, 'member_ids', None)
            if callable(batch_fn):
                allowed_ids = sorted(batch_fn(project_id, tuple(sorted(candidate_ids))))
            else:
                allowed_ids = [uid for uid in candidate_ids if access.is_member(project_id, user_id=uid)]
            identities = commit_author_summary_map(allowed_ids)
    for item in result['list']:
        if not isinstance(item, dict):
            raise UpstreamUnavailable('代码平台返回的提交条目无效')
        sha = str(item.get('sha') or '').lower()
        if not _COMMIT_SHA.fullmatch(sha):
            raise UpstreamUnavailable('代码平台返回的提交 SHA 无效')
        raw_author = str(item.get('author_name') or '')[:255]
        entry = {
            'sha': sha,
            'short_sha': sha[:7],
            'subject': str(item.get('subject') or '')[:1000],
            'message': str(item.get('message') or '')[:4000],
            'author_name': raw_author,
            'committed_at': str(item.get('committed_at') or '')[:64],
        }
        uid = item.get('author_user_id')
        identity = identities.get(uid, {}) if type(uid) is int and raw_author == f'sm-u-{uid}' else {}
        username = str(identity.get('username') or '').strip()
        if username:
            entry.update(author_name=username[:255], author_kind='user',
                         author_avatar=str(identity.get('avatar') or '')[:500])
        elif item.get('author_kind') == 'system' and raw_author == 'sm-scm-service':
            entry['author_kind'] = 'system'
        commits.append(entry)
    return {
        'list': commits,
        'ref': ref,
        'page': page_number(result.get('page')),
        'limit': page_size(result.get('limit')),
        'has_more': bool(result.get('has_more')),
    }


def _parse_tree(result: object, commit: str, path: str) -> dict[str, object]:
    """校验并归一目录列表响应。"""
    if not isinstance(result, dict) or not isinstance(result.get('entries'), list):
        raise UpstreamUnavailable('代码平台返回的目录内容无效')
    entries = []
    for item in result['entries']:
        if not isinstance(item, dict):
            raise UpstreamUnavailable('代码平台返回的目录条目无效')
        entry_path = str(item.get('path') or '')
        name = str(item.get('name') or '')
        kind = str(item.get('kind') or '')
        if not entry_path or not name or kind not in {'file', 'directory'}:
            raise UpstreamUnavailable('代码平台返回的目录条目无效')
        if entry_path.split('/')[0] in {'', '.', '..'} or '\\' in entry_path:
            raise UpstreamUnavailable('代码平台返回的目录路径无效')
        size = item.get('size_bytes', 0)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise UpstreamUnavailable('代码平台返回的文件大小无效')
        entries.append({
            'name': name[:255],
            'path': entry_path[:MAX_PATH_LENGTH],
            'kind': kind,
            'size_bytes': size,
        })
    return {'commit': commit, 'path': path, 'entries': entries}


def _parse_file(result: object, commit: str, path: str) -> dict[str, object]:
    """校验并归一单文件响应。"""
    if not isinstance(result, dict):
        raise UpstreamUnavailable('代码平台返回的文件内容无效')
    returned_path = str(result.get('path') or '')
    if returned_path != path:
        raise UpstreamUnavailable('代码平台返回的文件路径不一致')
    encoding = str(result.get('encoding') or '')
    if encoding != 'base64':
        raise UpstreamUnavailable('代码平台返回的文件编码不受支持')
    content = str(result.get('content') or '')
    if not re.fullmatch(r'[A-Za-z0-9+/\r\n]*={0,2}', content):
        raise UpstreamUnavailable('代码平台返回的文件内容不是合法 Base64')
    size = result.get('size_bytes', 0)
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise UpstreamUnavailable('代码平台返回的文件大小无效')
    if not content and size != 0:
        raise UpstreamUnavailable('代码平台返回的文件内容不完整')
    return {
        'commit': commit,
        'path': path,
        'size_bytes': size,
        'encoding': 'base64',
        'content': content,
        'kind': 'file',
        'mode': result.get('mode') if result.get('mode') in {'100644', '100755'} else '',
        'editable': result.get('editable') is True and result.get('mode') in {'100644', '100755'} and size <= 512 * 1024,
    }


__all__ = (
    'DEFAULT_PAGE_SIZE',
    'MAX_PAGE_SIZE',
    'REFS_CACHE_NAMESPACE',
    'REFS_CACHE_TTL_SECONDS',
    'archive_path',
    'browse_tree',
    'commit_sha',
    'list_branches',
    'list_commits',
    'page_number',
    'page_size',
    'read_file',
    'ref_name',
)
