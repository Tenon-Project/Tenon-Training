"""训练项目代码只读浏览服务的参数校验、权限与跨项目隔离测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.dtos import ActorContext
from backend.exceptions import IDORError, NotFound, UpstreamUnavailable, ValidationError
from backend.services import code_refs


COMMIT = 'a' * 40
PROJECT_ID = '123e4567-e89b-12d3-a456-426614174000'
OTHER_PROJECT_ID = '223e4567-e89b-12d3-a456-426614174000'
REPOSITORY_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'


def _actor(user_id: int = 7) -> ActorContext:
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


class TestParameterValidation:
    """所有外部输入必须在进入服务前拒绝。"""

    def test_page_number_defaults_and_bounds(self):
        assert code_refs.page_number(None) == 1
        assert code_refs.page_number('') == 1
        assert code_refs.page_number('3') == 3
        for invalid in (0, -1, 'x', True, 10001):
            with pytest.raises(ValidationError):
                code_refs.page_number(invalid)

    def test_page_size_caps_at_50(self):
        assert code_refs.page_size(None) == 30
        assert code_refs.page_size(10) == 10
        assert code_refs.page_size(50) == 50
        for invalid in (0, 51, 'x', False):
            with pytest.raises(ValidationError):
                code_refs.page_size(invalid)

    def test_commit_requires_full_sha(self):
        assert code_refs.commit_sha(COMMIT.upper()) == COMMIT
        for invalid in ('abc123', '', None, 'z' * 40):
            with pytest.raises(ValidationError):
                code_refs.commit_sha(invalid)

    def test_ref_rejects_traversal(self):
        assert code_refs.ref_name('feature/x', default='main') == 'feature/x'
        assert code_refs.ref_name('', default='main') == 'main'
        for invalid in ('../x', 'a..b', 'x.lock', '-bad'):
            with pytest.raises(ValidationError):
                code_refs.ref_name(invalid, default='main')

    def test_path_rejects_absolute_and_traversal(self):
        assert code_refs.archive_path('src/a.py') == 'src/a.py'
        assert code_refs.archive_path('') == ''
        for invalid in ('/etc/passwd', '../x', 'a/../b', 'a//b', 'a\\b'):
            with pytest.raises(ValidationError):
                code_refs.archive_path(invalid)

    def test_invalid_uuid_is_rejected(self):
        with pytest.raises(ValidationError):
            code_refs.list_branches(_actor(), project_id='not-a-uuid', repository_id=REPOSITORY_ID)


class TestCacheAndTransport:
    """缓存与上游调用必须可失败降级，不得抛裸异常。"""

    def test_unmanaged_repository_cannot_be_browsed(self):
        """没有 external_id 的仓库（外部绑定）不支持在线浏览。"""
        row = SimpleNamespace(external_id='')
        with pytest.raises(ValidationError):
            code_refs._remote_repository_id(row)

    def test_managed_repository_returns_external_id(self):
        row = SimpleNamespace(external_id=REPOSITORY_ID)
        assert code_refs._remote_repository_id(row) == REPOSITORY_ID

    def test_cache_loss_refetches_branch_commit_and_tree_from_scm_provider(self, monkeypatch):
        """缓存丢失后必须能重新从 SCM Provider 取回分支/提交列表。

        这是 manifest 为 ``code_refs`` 命名空间声明的恢复策略
        （refetch_branch_commit_and_tree_list_from_scm_provider）：缓存只是
        加速层，读不到时必须回源，不能把空结果当事实返回。这里让缓存读始终
        未命中（模拟 Redis 丢数据或 TTL 过期），并记录 Provider 调用序列。
        """
        calls: list[tuple[str, dict[str, object]]] = []

        class _CacheNamespace:
            def get(self, *, key, default=None):
                """缓存全部丢失：读永远未命中。"""
                return default

            def set(self, *, key, value, ttl_seconds):
                """写入被忽略。"""

        plugin = SimpleNamespace(
            ctx=SimpleNamespace(cache=SimpleNamespace(namespace=lambda name: _CacheNamespace())),
            host_call_scm_provider=lambda operation, payload: (
                calls.append((operation, payload))
                or {'list': [], 'default_branch': 'main', 'ref': 'main'}
            ),
        )
        monkeypatch.setattr(code_refs, '_get_plugin', lambda: plugin)
        monkeypatch.setattr(code_refs.delivery, '_project_or_404', lambda project_id: None)
        monkeypatch.setattr(code_refs.delivery, '_require_member', lambda actor, project_id: None)
        monkeypatch.setattr(
            code_refs,
            '_repository_row',
            lambda project_id, repository_id: SimpleNamespace(
                external_id=REPOSITORY_ID, default_branch='main',
            ),
        )

        branches = code_refs.list_branches(_actor(), project_id=PROJECT_ID, repository_id=REPOSITORY_ID)
        commits = code_refs.list_commits(_actor(), project_id=PROJECT_ID, repository_id=REPOSITORY_ID)

        assert branches['default_branch'] == 'main'
        assert commits['ref'] == 'main'
        assert [operation for operation, _payload in calls] == ['repository.branches', 'repository.commits']


class TestResponseValidation:
    """上游响应即使通过传输层也必须逐字段校验。"""

    def test_branch_response_rejects_malformed_items(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_branches({'list': [{'name': '../evil'}]}, default_branch='main')

    def test_branch_response_requires_list(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_branches({'list': 'nope'}, default_branch='main')

    def test_commit_response_rejects_bad_sha(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_commits({'list': [{'sha': 'bad'}]}, 'main')

    def test_tree_response_rejects_traversal_path(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_tree(
                {'entries': [{'name': 'x', 'path': '../etc', 'kind': 'file', 'size_bytes': 1}]},
                COMMIT,
                '',
            )

    def test_tree_response_rejects_negative_size(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_tree(
                {'entries': [{'name': 'x', 'path': 'x', 'kind': 'file', 'size_bytes': -1}]},
                COMMIT,
                '',
            )

    def test_file_response_requires_base64(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_file(
                {'path': 'a.py', 'encoding': 'utf-8', 'content': 'abc', 'size_bytes': 3},
                COMMIT,
                'a.py',
            )

    def test_file_response_rejects_path_mismatch(self):
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_file(
                {'path': 'b.py', 'encoding': 'base64', 'content': 'YWJj', 'size_bytes': 3},
                COMMIT,
                'a.py',
            )

    def test_valid_branch_response_is_normalized(self):
        result = code_refs._parse_branches(
            {'list': [{'name': 'main'}], 'page': 1, 'limit': 30, 'has_more': False, 'default_branch': 'main'},
            default_branch='develop',
        )
        assert result == {
            'list': [{'name': 'main'}],
            'page': 1,
            'limit': 30,
            'has_more': False,
            'default_branch': 'main',
        }

    def test_valid_commit_response_adds_short_sha(self):
        result = code_refs._parse_commits(
            {'list': [{'sha': COMMIT, 'subject': 'init', 'message': 'init', 'author_name': 'A', 'committed_at': '2026-01-01T00:00:00Z'}],
             'page': 1, 'limit': 30, 'has_more': False},
            'main',
        )
        assert result['list'][0]['short_sha'] == COMMIT[:7]
        assert result['ref'] == 'main'
