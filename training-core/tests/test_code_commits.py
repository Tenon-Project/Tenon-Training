"""代码分支与提交投影的同步、解析与隔离测试。"""
from __future__ import annotations

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import IDORError, NotFound, ValidationError
from backend.services import code_commits

REPOSITORY_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
COMMIT_A = 'a' * 40
COMMIT_B = 'b' * 40

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定声明式插件运行时，使数据层与权限可用。

    ``code_delivery`` 以 ``from .. import _get_plugin`` 取值拷贝，直接改
    ``backend._get_plugin`` 不会影响它，因此在此一并替换该模块的引用。

    Args:
        monkeypatch: pytest 补丁助手。

    Returns:
        已绑定的测试插件。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(code_commits.delivery, '_get_plugin', lambda: plugin)
    return plugin


@pytest.fixture
def project():
    """创建含成员的真实项目。

    Returns:
        项目记录。
    """
    return F.make_project(owner_user_id=7)


@pytest.fixture
def repository(project):
    """创建仓库绑定。

    Args:
        project: 项目记录。

    Returns:
        仓库公开 ID 与项目 ID 的二元组。
    """
    F.get_model('CodeRepository').objects.create(
        project_id=project.id,
        external_id=REPOSITORY_ID,
        url=f'ssh://git@example.test:443/{REPOSITORY_ID}.git',
        web_url=f'https://example.test/{REPOSITORY_ID}',
        default_branch='main',
        status='active',
        created_by_id=7,
    )
    return str(REPOSITORY_ID), str(project.id)


def _actor(user_id: int = 7) -> ActorContext:
    """构造普通成员身份。

    Args:
        user_id: 用户 ID。

    Returns:
        非超管用户身份。
    """
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


def _bind_provider(monkeypatch, *, branches, commits_by_ref):
    """替换 SCM Provider 只读调用。

    Args:
        monkeypatch: pytest 补丁助手。
        branches: 分支名列表。
        commits_by_ref: 引用到提交列表的映射。
    """
    def _list_branches(actor, *, project_id, repository_id, page=None, limit=None):
        """桩：返回固定分支列表与默认分支。"""
        return {
            'list': [{'name': name} for name in branches],
            'page': 1,
            'limit': 50,
            'has_more': False,
            'default_branch': branches[0] if branches else 'main',
        }

    def _list_commits(actor, *, project_id, repository_id, ref=None, page=None, limit=None):
        """桩：按引用返回预置提交列表。"""
        return {
            'list': list(commits_by_ref.get(str(ref), ())),
            'ref': str(ref),
            'page': 1,
            'limit': 50,
            'has_more': False,
        }

    monkeypatch.setattr(code_commits.code_refs, 'list_branches', _list_branches)
    monkeypatch.setattr(code_commits.code_refs, 'list_commits', _list_commits)


def _commit(sha: str, subject: str, *, committed_at: str) -> dict[str, object]:
    """构造 Provider 归一后的提交条目。

    Args:
        sha: 完整提交 SHA。
        subject: 提交说明。
        committed_at: 提交时间。

    Returns:
        提交字典。
    """
    return {
        'sha': sha,
        'short_sha': sha[:7],
        'subject': subject,
        'message': subject,
        'author_name': 'alice',
        'committed_at': committed_at,
    }


def test_sync_repository_persists_branches_and_commits(monkeypatch, repository):
    """同步必须写入分支投影与提交投影。"""
    repository_id, _ = repository
    _bind_provider(
        monkeypatch,
        branches=['main', 'dev'],
        commits_by_ref={
            'main': [_commit(COMMIT_A, 'first', committed_at='2026-11-20T10:00:00Z')],
            'dev': [_commit(COMMIT_B, 'second', committed_at='2026-11-21T10:00:00Z')],
        },
    )

    summary = code_commits.sync_repository(_actor(), repository_id=repository_id)

    assert summary['branches'] == 2
    assert summary['commits'] == 2
    assert summary['default_branch'] == 'main'
    commits = F.get_model('CodeCommit').objects.all()
    assert {row.commit_sha for row in commits} == {COMMIT_A, COMMIT_B}
    branches = F.get_model('CodeBranch').objects.all()
    assert {row.name for row in branches} == {'main', 'dev'}
    default_branch = next(row for row in branches if row.name == 'main')
    assert default_branch.is_default is True
    assert default_branch.is_protected is True


def test_sync_repository_is_idempotent(monkeypatch, repository):
    """重复同步不得产生重复行。"""
    repository_id, _ = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={
            'main': [_commit(COMMIT_A, 'first', committed_at='2026-11-20T10:00:00Z')],
        },
    )

    code_commits.sync_repository(_actor(), repository_id=repository_id)
    code_commits.sync_repository(_actor(), repository_id=repository_id)

    assert F.get_model('CodeCommit').objects.count() == 1
    assert F.get_model('CodeBranch').objects.count() == 1


def test_sync_repository_rejects_non_member(monkeypatch, repository):
    """非项目成员不得同步仓库。"""
    repository_id, _ = repository
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})

    with pytest.raises(IDORError):
        code_commits.sync_repository(_actor(user_id=99), repository_id=repository_id)


def test_sync_repository_rejects_unknown_repository(monkeypatch, project):
    """未知仓库必须返回 NotFound。"""
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})
    with pytest.raises(NotFound):
        code_commits.sync_repository(
            _actor(), repository_id='ffffffff-ffff-ffff-ffff-ffffffffffff',
        )


def test_list_commits_reads_local_projection(monkeypatch, repository):
    """已同步时提交列表必须来自本地投影。"""
    repository_id, project_id = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={
            'main': [
                _commit(COMMIT_A, 'older', committed_at='2026-11-20T10:00:00Z'),
                _commit(COMMIT_B, 'newer', committed_at='2026-11-21T10:00:00Z'),
            ],
        },
    )
    code_commits.sync_repository(_actor(), repository_id=repository_id)

    result = code_commits.list_commits(
        _actor(), project_id=project_id, repository_id=repository_id, limit=10,
    )

    assert result['source'] == 'local'
    assert [item['subject'] for item in result['list']] == ['newer', 'older']
    assert result['list'][0]['short_sha'] == COMMIT_B[:7]


def test_list_commits_rejects_cross_project(monkeypatch, repository, project):
    """跨项目读取提交必须拒绝。"""
    repository_id, _ = repository
    other = F.make_project(owner_user_id=7)
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})

    with pytest.raises(NotFound):
        code_commits.list_commits(
            _actor(), project_id=str(other.id), repository_id=repository_id,
        )


def test_resolve_ref_accepts_full_sha(monkeypatch, repository):
    """完整 SHA 必须原样解析为 commit。"""
    repository_id, project_id = repository
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})

    result = code_commits.resolve_ref(
        _actor(), project_id=project_id, repository_id=repository_id, ref=COMMIT_A,
    )

    assert result == {'sha': COMMIT_A, 'kind': 'commit', 'ref': COMMIT_A}


def test_resolve_ref_resolves_unique_prefix(monkeypatch, repository):
    """唯一前缀必须解析为完整 SHA。"""
    repository_id, project_id = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={'main': [_commit(COMMIT_A, 'only', committed_at='2026-11-20T10:00:00Z')]},
    )
    code_commits.sync_repository(_actor(), repository_id=repository_id)

    result = code_commits.resolve_ref(
        _actor(), project_id=project_id, repository_id=repository_id, ref=COMMIT_A[:7],
    )

    assert result['sha'] == COMMIT_A
    assert result['kind'] == 'commit_prefix'


def test_resolve_ref_rejects_ambiguous_prefix(monkeypatch, repository):
    """歧义前缀必须拒绝，不得任选其一。"""
    repository_id, project_id = repository
    first = 'a' * 39 + '1'
    second = 'a' * 39 + '2'
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={'main': [
            _commit(first, 'x', committed_at='2026-11-20T10:00:00Z'),
            _commit(second, 'y', committed_at='2026-11-21T10:00:00Z'),
        ]},
    )
    code_commits.sync_repository(_actor(), repository_id=repository_id)

    with pytest.raises(ValidationError):
        code_commits.resolve_ref(
            _actor(), project_id=project_id, repository_id=repository_id, ref='a' * 20,
        )


def test_resolve_ref_resolves_branch_head(monkeypatch, repository):
    """分支名必须解析为分支头提交。"""
    repository_id, project_id = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={'main': [_commit(COMMIT_A, 'head', committed_at='2026-11-20T10:00:00Z')]},
    )
    code_commits.sync_repository(_actor(), repository_id=repository_id)

    result = code_commits.resolve_ref(
        _actor(), project_id=project_id, repository_id=repository_id, ref='main',
    )

    assert result['sha'] == COMMIT_A
    assert result['kind'] == 'branch'


def test_resolve_ref_rejects_empty(monkeypatch, repository):
    """空引用必须拒绝。"""
    repository_id, project_id = repository
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})

    with pytest.raises(ValidationError):
        code_commits.resolve_ref(
            _actor(), project_id=project_id, repository_id=repository_id, ref='  ',
        )


def test_resolve_ref_reports_unknown_ref(monkeypatch, repository):
    """未知引用必须返回 NotFound。"""
    repository_id, project_id = repository
    _bind_provider(monkeypatch, branches=['main'], commits_by_ref={'main': []})

    with pytest.raises(NotFound):
        code_commits.resolve_ref(
            _actor(), project_id=project_id, repository_id=repository_id, ref='no-such-ref',
        )


def test_sync_binds_commits_to_real_branch_id(monkeypatch, repository):
    """提交必须挂到真实分支主键上。

    主键在 ``RecordDTO.key.id`` 而不在 ``fields`` 里；早期实现从字段字典取
    ``id`` 得到空串，提交因此挂不上分支，按分支查询会退化成全仓库混排。
    """
    repository_id, _ = repository
    _bind_provider(
        monkeypatch,
        branches=['main', 'dev'],
        commits_by_ref={
            'main': [_commit(COMMIT_A, 'main commit', committed_at='2026-01-02T00:00:00+00:00')],
            'dev': [_commit(COMMIT_B, 'dev commit', committed_at='2026-01-03T00:00:00+00:00')],
        },
    )

    code_commits.sync_repository(_actor(), repository_id=repository_id)

    dev_commits = code_commits.list_commits(
        _actor(), project_id=repository[1], repository_id=repository_id, branch='dev',
    )
    main_commits = code_commits.list_commits(
        _actor(), project_id=repository[1], repository_id=repository_id, branch='main',
    )

    assert [item['sha'] for item in dev_commits['list']] == [COMMIT_B]
    assert [item['sha'] for item in main_commits['list']] == [COMMIT_A]


def test_list_commits_bootstraps_projection_on_first_read(monkeypatch, repository):
    """本地无投影时首次读取必须回源并落库，而不是返回空列表。

    提交页与代码页直接读 ``list_commits``；若首次访问只回源不落库，用户
    会看到「该分支还没有提交」，而实际仓库有提交。
    """
    repository_id, project_id = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={
            'main': [_commit(COMMIT_A, 'first', committed_at='2026-01-02T00:00:00+00:00')],
        },
    )

    first = code_commits.list_commits(
        _actor(), project_id=project_id, repository_id=repository_id,
    )

    assert [item['sha'] for item in first['list']] == [COMMIT_A]
    assert first['source'] == 'local'
    second = code_commits.list_commits(
        _actor(), project_id=project_id, repository_id=repository_id,
    )
    assert [item['sha'] for item in second['list']] == [COMMIT_A]


def test_list_commits_falls_back_to_provider_when_sync_fails(monkeypatch, repository):
    """Provider 同步失败时仍要返回可读提交，并标注来源为 provider。"""
    repository_id, project_id = repository
    _bind_provider(
        monkeypatch,
        branches=['main'],
        commits_by_ref={
            'main': [_commit(COMMIT_A, 'fallback', committed_at='2026-01-02T00:00:00+00:00')],
        },
    )

    def _boom(*args, **kwargs):
        """注入投影写入失败。"""
        raise RuntimeError('projection write failed')

    monkeypatch.setattr(code_commits, 'sync_repository', _boom)

    result = code_commits.list_commits(
        _actor(), project_id=project_id, repository_id=repository_id,
    )

    assert result['source'] == 'provider'
    assert [item['sha'] for item in result['list']] == [COMMIT_A]
