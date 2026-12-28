"""外部数据集源适配器：HuggingFace Hub 与 ModelScope。

两个平台的文件清单接口、下载地址与认证方式各不相同，但训练插件只关心
「有哪些文件、每个文件从哪下载、revision 的稳定标识是什么」。本模块把差异
收在适配器内，上层导入流程只依赖 :class:`RemoteDatasetSource` 协议。

实现只负责「问清单」，不做下载：批量并行下载、断点续传与重试由宿主传输端口
完成，插件侧不持有socket 或线程。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import re
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

from ..exceptions import NotFound, UpstreamUnavailable, ValidationError

_HF_TREE_PATH = '/api/datasets/{repo_id}/tree/{revision}'
_HF_RESOLVE_PATH = '/datasets/{repo_id}/resolve/{revision}/{path}'
_MS_TREE_PATH = '/api/v1/datasets/{repo_id}/repo/tree'
_MS_FILE_PATH = '/api/v1/datasets/{repo_id}/repo'
_REPO_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,95}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,95})?$')
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_HF_HOSTS = ('huggingface.co', 'www.huggingface.co')
_MS_HOSTS = ('modelscope.cn', 'www.modelscope.cn')
_MAX_FILES = 20_000
_MAX_PATH_CHARS = 500


@dataclass(frozen=True, slots=True)
class RemoteFile:
    """远端数据集中的一个文件。

    Attributes:
        path: 仓库内相对路径。
        size_bytes: 字节数；未知时为 0。
        sha256: 期望内容摘要；未知时为空。
        etag: 远端 ETag，用于断点续传一致性校验。
    """

    path: str
    size_bytes: int = 0
    sha256: str = ''
    etag: str = ''


@dataclass(frozen=True, slots=True)
class RemoteTree:
    """远端数据集的文件清单与稳定修订标识。

    Attributes:
        files: 文件列表。
        resolved_revision: 稳定提交标识，用于后续可复现引用。
        default_branch: 默认分支名。
    """

    files: tuple[RemoteFile, ...]
    resolved_revision: str
    default_branch: str


class RemoteDatasetSource(Protocol):
    """外部数据集源协议。"""

    provider: str

    def list_files(self, repo_id: str, revision: str) -> RemoteTree:
        """列出指定修订下的文件。

        Args:
            repo_id: 仓库标识，如 ``org/name``。
            revision: 分支、标签或提交。

        Returns:
            文件清单与解析后的稳定修订。

        Raises:
            NotFound: 仓库或修订不存在。
            UpstreamUnavailable: 远端不可用。
        """
        ...

    def file_url(self, repo_id: str, revision: str, path: str) -> str:
        """构造单个文件的下载地址。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。
            path: 仓库内相对路径。

        Returns:
            下载地址。
        """
        ...

    def list_revisions(self, repo_id: str) -> tuple[dict[str, str], ...]:
        """列出仓库可用的修订。

        上游不提供该能力时返回空元组，调用方据此退化为手填输入。

        Args:
            repo_id: 仓库标识。

        Returns:
            每项含 ``name``、``commit`` 与 ``kind``。
        """
        ...

    def list_commits(self, repo_id: str, revision: str) -> tuple[dict[str, str], ...]:
        """列出某个分支或标签下的提交历史。

        上游不提供该能力时返回空元组，调用方退化为手填 SHA。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            每项含 ``commit`` 与 ``title``。
        """
        ...


def validate_repo_id(value: object) -> str:
    """校验仓库标识。

    Args:
        value: 原始值。

    Returns:
        规范化后的仓库标识。

    Raises:
        ValidationError: 格式非法。
    """
    text = str(value or '').strip()
    if not _REPO_ID_RE.fullmatch(text):
        raise ValidationError('repo_id 必须是 org/name 形式')
    return text


def validate_remote_path(value: object) -> str:
    """校验仓库内相对路径。

    Args:
        value: 原始路径。

    Returns:
        规范化后的路径。

    Raises:
        ValidationError: 路径非法。
    """
    text = str(value or '').strip()
    if (
        not text
        or len(text) > _MAX_PATH_CHARS
        or text.startswith('/')
        or '\\' in text
        or any(part in {'', '.', '..'} for part in text.split('/'))
    ):
        raise ValidationError('数据集文件路径非法')
    return text


def _normalize_revision(value: object, *, default: str = 'main') -> str:
    """规范化修订标识。

    Args:
        value: 原始修订。
        default: 为空时的默认值。

    Returns:
        规范化后的修订。
    """
    text = str(value or '').strip() or default
    if len(text) > 200 or any(char in text for char in '\r\n\t '):
        raise ValidationError('revision 非法')
    return text


class HuggingFaceSource:
    """HuggingFace Hub 数据集源。

    Attributes:
        provider: 固定为 ``hf``。
        base_url: 站点基址，测试可替换。
        http: 出站请求函数，签名与宿主 ``host_authenticated_http_request`` 一致。
    """

    provider = 'hf'

    def __init__(self, *, http, base_url: str = '') -> None:
        """初始化适配器。

        Args:
            http: 出站请求函数。
            base_url: 站点基址，默认使用 HuggingFace 官方站。
        """
        self._http = http
        self._base_url = (base_url or 'https://huggingface.co').rstrip('/')
        self._default_branch = 'main'

    def list_files(self, repo_id: str, revision: str) -> RemoteTree:
        """列出 HuggingFace 数据集在指定修订下的文件。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            文件清单与稳定修订。

        Raises:
            UpstreamUnavailable: 远端返回异常。
        """
        repo = validate_repo_id(repo_id)
        rev = _normalize_revision(revision)
        payload = self._get(
            _HF_TREE_PATH.format(
                repo_id=repo, revision=quote(rev, safe=''),
            ),
            params=(('recursive', 'true'),),
        )
        entries = payload if isinstance(payload, list) else payload.get('entries')
        if not isinstance(entries, list):
            raise UpstreamUnavailable('HuggingFace 返回的文件清单无效')
        files: list[RemoteFile] = []
        for item in entries:
            if not isinstance(item, dict) or item.get('type') not in (None, 'file'):
                continue
            path = item.get('path')
            try:
                normalized = validate_remote_path(path)
            except ValidationError:
                continue
            lfs = item.get('lfs')
            digest = ''
            if isinstance(lfs, dict):
                candidate = str(lfs.get('oid') or '').strip().lower()
                if re.fullmatch(r'[0-9a-f]{64}', candidate):
                    digest = candidate
            files.append(RemoteFile(
                path=normalized,
                size_bytes=int(item.get('size') or 0),
                sha256=digest,
                etag=str(item.get('oid') or '').strip()[:128],
            ))
            if len(files) > _MAX_FILES:
                raise UpstreamUnavailable('数据集文件数量超出上限')
        return RemoteTree(
            files=tuple(files),
            resolved_revision=self._resolve_commit(repo, rev),
            default_branch=self._default_branch,
        )

    def _resolve_commit(self, repo_id: str, revision: str) -> str:
        """把分支或标签解析成完整提交 SHA。

        导入版本要能长期复现，必须把可变的分支名固化为提交 SHA；解析失败
        时返回空串，由调用方退化为记录分支名，而不是伪造稳定标识。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            完整提交 SHA；无法解析时返回空串。
        """
        if _COMMIT_RE.fullmatch(revision):
            return revision
        try:
            payload = self._get(
                f'/api/datasets/{quote(repo_id, safe="/")}/revision/'
                f'{quote(revision, safe="")}',
            )
        except Exception:  # noqa: BLE001 - 解析失败不阻断导入
            return ''
        if not isinstance(payload, dict):
            return ''
        sha = str(payload.get('sha') or '').strip().lower()
        return sha if _COMMIT_RE.fullmatch(sha) else ''

    def file_url(self, repo_id: str, revision: str, path: str) -> str:
        """构造 HuggingFace 单文件下载地址。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。
            path: 仓库内相对路径。

        Returns:
            下载地址。
        """
        repo = validate_repo_id(repo_id)
        rev = _normalize_revision(revision)
        normalized = validate_remote_path(path)
        return self._base_url + _HF_RESOLVE_PATH.format(
            repo_id=repo,
            revision=quote(rev, safe=''),
            path=quote(normalized, safe='/'),
        )

    def list_revisions(self, repo_id: str) -> tuple[dict[str, str], ...]:
        """列出 HuggingFace 仓库的分支与标签。

        Args:
            repo_id: 仓库标识。

        Returns:
            每项含 ``name``、``commit`` 与 ``kind``（branch / tag）。
        """
        repo = validate_repo_id(repo_id)
        try:
            payload = self._get(f'/api/datasets/{quote(repo, safe="/")}/refs')
        except Exception:  # noqa: BLE001 - 上游不支持时退化为手填
            return ()
        if not isinstance(payload, dict):
            return ()
        revisions: list[dict[str, str]] = []
        for kind, key in (('branch', 'branches'), ('tag', 'tags')):
            entries = payload.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get('name') or '').strip()
                commit = str(entry.get('targetCommit') or '').strip().lower()
                if not name or not _COMMIT_RE.fullmatch(commit):
                    continue
                revisions.append({'name': name, 'commit': commit, 'kind': kind})
        return tuple(revisions)

    def list_commits(self, repo_id: str, revision: str) -> tuple[dict[str, str], ...]:
        """列出 HuggingFace 某个分支或标签下的提交历史。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            每项含 ``commit`` 与 ``title``。
        """
        repo = validate_repo_id(repo_id)
        rev = _normalize_revision(revision)
        try:
            payload = self._get(
                f'/api/datasets/{quote(repo, safe="/")}/commits/{quote(rev, safe="")}',
            )
        except Exception:  # noqa: BLE001 - 上游不支持时退化为手填
            return ()
        if not isinstance(payload, list):
            return ()
        commits: list[dict[str, str]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            commit = str(entry.get('id') or '').strip().lower()
            if not _COMMIT_RE.fullmatch(commit):
                continue
            title = str(entry.get('title') or '').strip()[:160]
            commits.append({'commit': commit, 'title': title})
        return tuple(commits)

    def _get(self, path: str, *, params: tuple[tuple[str, str], ...] = ()) -> object:
        """发起一次只读请求。

        Args:
            path: 站点内路径。
            params: 查询参数。

        Returns:
            解析后的 JSON。

        Raises:
            NotFound: 远端返回 404。
            UpstreamUnavailable: 其它失败。
        """
        try:
            response = self._http(
                egress='huggingface_hub',
                method='GET',
                url=self._base_url + path,
                params=params,
            )
        except Exception as exc:
            raise UpstreamUnavailable(f'HuggingFace 请求失败: {exc}') from exc
        status = int(read_optional_member(response, lambda member: member.status_code, 0) or 0)
        if status == 404:
            raise NotFound('HuggingFace 数据集或修订不存在')
        if status < 200 or status >= 300:
            raise UpstreamUnavailable(f'HuggingFace 返回异常状态 {status}')
        body = read_optional_member(response, lambda member: member.text, '')
        try:
            import json

            return json.loads(body) if body else {}
        except ValueError as exc:
            raise UpstreamUnavailable('HuggingFace 返回内容无法解析') from exc


class ModelScopeSource:
    """ModelScope 数据集源。

    Attributes:
        provider: 固定为 ``modelscope``。
        base_url: 站点基址。
        http: 出站请求函数。
    """

    provider = 'modelscope'

    def __init__(self, *, http, base_url: str = 'https://www.modelscope.cn') -> None:
        """初始化适配器。

        Args:
            http: 出站请求函数。
            base_url: 站点基址。
        """
        self._http = http
        self._base_url = base_url
        self._default_branch = 'master'

    def list_files(self, repo_id: str, revision: str) -> RemoteTree:
        """列出 ModelScope 数据集在指定修订下的文件。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            文件清单与稳定修订。

        Raises:
            UpstreamUnavailable: 远端返回异常。
        """
        repo = validate_repo_id(repo_id)
        rev = _normalize_revision(revision, default=self._default_branch)
        payload = self._get(_MS_TREE_PATH.format(repo_id=repo), params=(
            ('Revision', rev), ('Recursive', 'true'),
        ))
        data = payload.get('Data') if isinstance(payload, dict) else None
        entries = data.get('Files') if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise UpstreamUnavailable('ModelScope 返回的文件清单无效')
        files: list[RemoteFile] = []
        # ModelScope 条目的 Revision 是该文件最后一次改动的提交，而不是仓库级
        # 修订：拿第一个文件的 Revision 去下载其它文件，若该文件在其它提交里
        # 尚未出现或已变更，会得到 404。仓库最新提交可从 Data.LatestCommitter
        # 的短 ID 与条目完整 Revision 前缀匹配得到；缺该字段时退回改动时间
        # 最新的条目 Revision。
        latest_short = ''
        if isinstance(data, dict) and isinstance(data.get('LatestCommitter'), dict):
            latest_short = str(data['LatestCommitter'].get('ShortId') or '').strip().lower()
        commit_hint = ''
        newest_revision = ''
        newest_committed = -1
        for item in entries:
            if not isinstance(item, dict):
                continue
            entry_type = str(item.get('Type') or '').lower()
            if entry_type in {'tree', 'dir', 'directory'}:
                continue
            try:
                normalized = validate_remote_path(item.get('Path'))
            except ValidationError:
                continue
            digest = str(item.get('Sha256') or item.get('Hash') or '').strip().lower()
            entry_revision = str(item.get('Revision') or '').strip()
            if _COMMIT_RE.fullmatch(entry_revision):
                if latest_short and entry_revision.lower().startswith(latest_short):
                    commit_hint = entry_revision
                    latest_short = ''
                else:
                    committed = item.get('CommittedDate')
                    if (
                        isinstance(committed, int)
                        and not isinstance(committed, bool)
                        and committed > newest_committed
                    ):
                        newest_committed = committed
                        newest_revision = entry_revision
            files.append(RemoteFile(
                path=normalized,
                size_bytes=int(item.get('Size') or 0),
                sha256=digest if re.fullmatch(r'[0-9a-f]{64}', digest) else '',
                etag=entry_revision[:128],
            ))
            if len(files) > _MAX_FILES:
                raise UpstreamUnavailable('数据集文件数量超出上限')
        if not commit_hint:
            commit_hint = newest_revision
        return RemoteTree(
            files=tuple(files),
            resolved_revision=(
                rev if _COMMIT_RE.fullmatch(rev) else commit_hint
            ),
            default_branch=self._default_branch,
        )

    def file_url(self, repo_id: str, revision: str, path: str) -> str:
        """构造 ModelScope 单文件下载地址。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。
            path: 仓库内相对路径。

        Returns:
            下载地址。
        """
        repo = validate_repo_id(repo_id)
        rev = _normalize_revision(revision, default=self._default_branch)
        normalized = validate_remote_path(path)
        query = f'Revision={quote(rev, safe="")}&FilePath={quote(normalized, safe="/")}'
        return f'{self._base_url}{_MS_FILE_PATH.format(repo_id=repo)}?{query}'

    def list_revisions(self, repo_id: str) -> tuple[dict[str, str], ...]:
        """ModelScope 未提供分支列表接口，返回空元组由前端退化手填。

        Args:
            repo_id: 仓库标识。

        Returns:
            恒为空元组。
        """
        _ = repo_id
        return ()

    def list_commits(self, repo_id: str, revision: str) -> tuple[dict[str, str], ...]:
        """ModelScope 未提供提交历史接口，返回空元组由前端退化手填。

        Args:
            repo_id: 仓库标识。
            revision: 分支、标签或提交。

        Returns:
            恒为空元组。
        """
        _ = (repo_id, revision)
        return ()

    def _get(self, path: str, *, params: tuple[tuple[str, str], ...] = ()) -> object:
        """发起一次只读请求。

        Args:
            path: 站点内路径。
            params: 查询参数。

        Returns:
            解析后的 JSON。

        Raises:
            NotFound: 远端返回 404。
            UpstreamUnavailable: 其它失败。
        """
        try:
            response = self._http(
                egress='modelscope_hub',
                method='GET',
                url=self._base_url + path,
                params=params,
            )
        except Exception as exc:
            raise UpstreamUnavailable(f'ModelScope 请求失败: {exc}') from exc
        status = int(read_optional_member(response, lambda member: member.status_code, 0) or 0)
        if status == 404:
            raise NotFound('ModelScope 数据集或修订不存在')
        if status < 200 or status >= 300:
            raise UpstreamUnavailable(f'ModelScope 返回异常状态 {status}')
        body = read_optional_member(response, lambda member: member.text, '')
        try:
            import json

            return json.loads(body) if body else {}
        except ValueError as exc:
            raise UpstreamUnavailable('ModelScope 返回内容无法解析') from exc


_PROVIDERS = {
    'hf': HuggingFaceSource,
    'modelscope': ModelScopeSource,
}


def build_source(provider: str, *, http) -> RemoteDatasetSource:
    """按标识构造数据源适配器。

    Args:
        provider: ``hf`` 或 ``modelscope``。
        http: 出站请求函数。

    Returns:
        适配器实例。

    Raises:
        ValidationError: 不支持的提供方。
    """
    key = str(provider or '').strip().lower()
    factory = _PROVIDERS.get(key)
    if factory is None:
        raise ValidationError('provider 必须是 hf 或 modelscope')
    if key == 'hf':
        from .. import _get_plugin
        plugin = _get_plugin()
        endpoint = plugin.get_setting('hf_endpoint_base', '') if plugin is not None else ''
        if endpoint not in ('', 'https://huggingface.co', 'https://hf-mirror.com'):
            raise ValidationError('HuggingFace 站点无效')
        return factory(http=http, base_url=endpoint)
    return factory(http=http)


__all__ = (
    'HuggingFaceSource',
    'ModelScopeSource',
    'RemoteDatasetSource',
    'RemoteFile',
    'RemoteTree',
    'build_source',
    'validate_remote_path',
    'validate_repo_id',
)
