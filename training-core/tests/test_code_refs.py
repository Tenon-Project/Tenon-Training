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
    """构造非超管测试操作者上下文。"""
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


class TestParameterValidation:
    """所有外部输入必须在进入服务前拒绝。"""

    def test_page_number_defaults_and_bounds(self):
        """页码缺省为 1，越界与非整数被拒绝。"""
        assert code_refs.page_number(None) == 1
        assert code_refs.page_number('') == 1
        assert code_refs.page_number('3') == 3
        for invalid in (0, -1, 'x', True, 10001):
            with pytest.raises(ValidationError):
                code_refs.page_number(invalid)

    def test_page_size_caps_at_50(self):
        """每页条数缺省 30、上限 50，非法值被拒绝。"""
        assert code_refs.page_size(None) == 30
        assert code_refs.page_size(10) == 10
        assert code_refs.page_size(50) == 50
        for invalid in (0, 51, 'x', False):
            with pytest.raises(ValidationError):
                code_refs.page_size(invalid)

    def test_commit_requires_full_sha(self):
        """提交号必须为完整 40 位 SHA（大小写归一）。"""
        assert code_refs.commit_sha(COMMIT.upper()) == COMMIT
        for invalid in ('abc123', '', None, 'z' * 40):
            with pytest.raises(ValidationError):
                code_refs.commit_sha(invalid)

    def test_ref_rejects_traversal(self):
        """分支名缺省回落 default，含回溯/锁文件/前导连字符的名称被拒绝。"""
        assert code_refs.ref_name('feature/x', default='main') == 'feature/x'
        assert code_refs.ref_name('', default='main') == 'main'
        for invalid in ('../x', 'a..b', 'x.lock', '-bad'):
            with pytest.raises(ValidationError):
                code_refs.ref_name(invalid, default='main')

    def test_path_rejects_absolute_and_traversal(self):
        """归档路径拒绝绝对路径、回溯、空段与反斜杠。"""
        assert code_refs.archive_path('src/a.py') == 'src/a.py'
        assert code_refs.archive_path('') == ''
        for invalid in ('/etc/passwd', '../x', 'a/../b', 'a//b', 'a\\b'):
            with pytest.raises(ValidationError):
                code_refs.archive_path(invalid)

    def test_invalid_uuid_is_rejected(self):
        """非法 UUID 的项目 id 在进入查询前被拒绝。"""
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
        """有 external_id 的托管仓库返回其外部标识。"""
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
        """分支条目名含回溯片段时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_branches({'list': [{'name': '../evil'}]}, default_branch='main')

    def test_branch_response_requires_list(self):
        """分支响应缺少 list 数组时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_branches({'list': 'nope'}, default_branch='main')

    def test_commit_response_rejects_bad_sha(self):
        """提交条目 SHA 非 40 位十六进制时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_commits({'list': [{'sha': 'bad'}]}, 'main')

    def test_tree_response_rejects_traversal_path(self):
        """树条目路径含回溯时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_tree(
                {'entries': [{'name': 'x', 'path': '../etc', 'kind': 'file', 'size_bytes': 1}]},
                COMMIT,
                '',
            )

    def test_tree_response_rejects_negative_size(self):
        """树条目大小为负数时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_tree(
                {'entries': [{'name': 'x', 'path': 'x', 'kind': 'file', 'size_bytes': -1}]},
                COMMIT,
                '',
            )

    def test_file_response_requires_base64(self):
        """文件内容编码非 base64 时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_file(
                {'path': 'a.py', 'encoding': 'utf-8', 'content': 'abc', 'size_bytes': 3},
                COMMIT,
                'a.py',
            )

    def test_file_response_rejects_path_mismatch(self):
        """响应路径与请求路径不一致时抛 UpstreamUnavailable。"""
        with pytest.raises(UpstreamUnavailable):
            code_refs._parse_file(
                {'path': 'b.py', 'encoding': 'base64', 'content': 'YWJj', 'size_bytes': 3},
                COMMIT,
                'a.py',
            )

    def test_valid_branch_response_is_normalized(self):
        """合法分支响应归一化：default_branch 取响应值而非入参默认。"""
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
        """合法提交响应补充 short_sha 并透出 ref。"""
        result = code_refs._parse_commits(
            {'list': [{'sha': COMMIT, 'subject': 'init', 'message': 'init', 'author_name': 'A', 'committed_at': '2026-01-01T00:00:00Z'}],
             'page': 1, 'limit': 30, 'has_more': False},
            'main',
        )
        assert result['list'][0]['short_sha'] == COMMIT[:7]
        assert result['ref'] == 'main'

def test_search_pages_are_bounded_and_cached_by_commit_not_query(monkeypatch):
    """验证搜索分页有界、结果按提交缓存（与查询词无关），越界页与超长查询被拒。"""
    calls = []
    cache = {}
    monkeypatch.setattr(code_refs, '_get_plugin', lambda: object())
    monkeypatch.setattr(code_refs.delivery, '_project_or_404', lambda _: None)
    monkeypatch.setattr(code_refs.delivery, '_require_member', lambda actor,project: None)
    monkeypatch.setattr(code_refs, '_repository_row', lambda *_: SimpleNamespace(external_id=REPOSITORY_ID))
    monkeypatch.setattr(code_refs, '_cached', lambda _, repo,suffix:cache.get((repo,suffix)))
    monkeypatch.setattr(code_refs, '_store_cache', lambda _,repo,suffix,value:cache.__setitem__((repo,suffix),value))
    def provider(operation,payload):
        """模拟 SCM Provider 的分页搜索：第 5 页才有命中条目。"""
        page=payload['index_page']
        calls.append((operation,page,payload['commit'],payload['project_id']))
        return {'commit':COMMIT,'path':'','page':page,'truncated':page<5,'entries':[
            {'name':'hidden.py','path':'src/deep/hidden.py','kind':'file','size_bytes':10}
        ] if page==5 else []}
    monkeypatch.setattr(code_refs,'_call_provider',provider)
    args = dict(project_id=PROJECT_ID,repository_id=REPOSITORY_ID,commit=COMMIT)
    first=code_refs.search_tree(_actor(),**args,query='hidden')
    assert first['entries']==[] and first['truncated'] is True and first['next_page']==5
    assert len(calls)==4
    cached=code_refs.search_tree(_actor(),**args,query='other')
    assert cached['next_page']==5 and len(calls)==4
    second=code_refs.search_tree(_actor(),**args,query='hidden',page=5)
    assert second['entries'][0]['path']=='src/deep/hidden.py' and not second['truncated'] and second['next_page'] is None
    assert len(calls)==5
    with pytest.raises(ValidationError):
        code_refs.search_tree(_actor(),**args,query='hidden',page=101)
    with pytest.raises(ValidationError):
        code_refs.search_tree(_actor(),**args,query='x'*129)
    assert len(calls)==5


def test_commit_author_only_projects_current_member_visible_summary(monkeypatch):
    """验证提交作者只投影当前项目成员可见的摘要，email 与 author_user_id 不出现在响应。"""
    from backend.repositories import project_access
    from backend.services import identity
    calls = []
    monkeypatch.setattr(project_access, "ProjectAccessRepository", lambda data: SimpleNamespace(is_member=lambda project_id, user_id: project_id == PROJECT_ID and user_id in {7, 8}))
    def summaries(ids):
        """返回成员 id 到用户名/头像的摘要映射。"""
        calls.extend(ids)
        return {7: {"username": "alice", "avatar": "/api/avatar/alice", "email": "private@example.invalid"}, 8: {"username": "", "avatar": "/api/avatar/hidden"}}
    monkeypatch.setattr(identity, "commit_author_summary_map", summaries)
    def entry(name, **kw):
        """构造单条提交记录。"""
        return {"sha": COMMIT, "author_name": name, **kw}
    payload = {"list": [entry("sm-u-7", author_user_id=7), entry("sm-u-8", author_user_id=8),
                        entry("sm-u-9", author_user_id=9), entry("forged", author_user_id=7),
                        entry("sm-scm-service", author_kind="system"), entry("other", author_kind="system"), entry("external")]}
    result = code_refs._parse_commits(payload, 'main', project_id=PROJECT_ID, plugin=SimpleNamespace(ctx=SimpleNamespace(data=object())))["list"]
    assert set(calls) == {7, 8}
    assert result[0]["author_name"] == "alice" and result[0]["author_avatar"] == "/api/avatar/alice" and result[0]["author_kind"] == "user"
    assert result[4]["author_kind"] == "system"
    for i in [1, 2, 3, 5, 6]:
        assert "author_kind" not in result[i] and "author_avatar" not in result[i]
    assert all("author_user_id" not in row and "email" not in row for row in result)


def test_commit_author_projection_uses_authorized_display_name_only(monkeypatch):
    """验证作者投影只使用已授权用户的 display_name，缺失或外部账号保留原 SCM 名。"""
    import backend
    from backend.repositories import project_access

    monkeypatch.setattr(project_access, 'ProjectAccessRepository', lambda data: SimpleNamespace(
        is_member=lambda project_id, user_id: project_id == PROJECT_ID and user_id in {2, 3, 4},
    ))
    requested = []
    def summaries(ids):
        """返回成员 display_name 映射（含缺失与外部账号场景）。"""
        requested.extend(ids)
        return {2: {'display_name': 'Admin'}, 3: {'email': 'hidden@example.invalid'}, 4: {'display_name': 'external@example.invalid'}}

    monkeypatch.setattr(backend, 'get_user_summaries', summaries)
    payload = {'list': [
        {'sha': COMMIT, 'author_name': 'sm-u-2', 'author_user_id': 2},
        {'sha': COMMIT, 'author_name': 'sm-u-3', 'author_user_id': 3},
        {'sha': COMMIT, 'author_name': 'sm-u-4', 'author_user_id': 4},
        {'sha': COMMIT, 'author_name': 'sm-u-5', 'author_user_id': 5},
        {'sha': COMMIT, 'author_name': 'sm-u-2'},
        {'sha': COMMIT, 'author_name': 'other name', 'author_user_id': 2},
    ]}
    result = code_refs._parse_commits(payload, 'main', project_id=PROJECT_ID, plugin=SimpleNamespace(ctx=SimpleNamespace(data=object())))['list']
    assert requested == [2, 3, 4]
    assert result[0]['author_name'] == 'Admin'
    assert result[0]['author_kind'] == 'user'
    assert result[0]['author_avatar'] == ''
    assert [row['author_name'] for row in result[1:]] == ['sm-u-3', 'sm-u-4', 'sm-u-5', 'sm-u-2', 'other name']
    assert all('author_kind' not in row for row in result[1:])
    assert all('author_user_id' not in row and 'email' not in row for row in result)
