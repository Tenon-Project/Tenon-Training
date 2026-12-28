"""项目代码仓库自动开通的服务层测试。

仓库是项目基础设施，跟随项目创建自动开通：这里验证幂等入队、已存在时跳过、
失败可被周期对账复活，以及事件载荷的严格校验。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.testing import FakeHost

from backend.model_definitions import DATABASE_MODELS_BY_NAME


OWNER_ID = 7
_MODELS = (
    'ProjectDeletionIntent',
    'Project', 'ProjectMember', 'ManagedCodeRepositoryOperation', 'CodeRepository', 'JobOutboxEvent',
)


def _declare(host: FakeHost) -> None:
    """按模型清单声明数据层授权，与真实插件加载时的声明保持一致。"""
    for name in _MODELS:
        model = DATABASE_MODELS_BY_NAME[name]
        access = model['access']
        host.declare_model(
            name,
            fields={key: value['type'] for key, value in model['fields'].items()},
            operations=tuple(access['operations']),
            readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']),
            filters={key: tuple(value) for key, value in access['filters'].items()},
            ordering=tuple(access['ordering']),
            version_field=access['concurrency']['version_field'],
            idempotency_field=access['concurrency']['idempotency_field'],
            defaults={
                key: {} if value['default'] == '{}' else value['default']
                for key, value in model['fields'].items() if 'default' in value
            },
            auto_now_fields=tuple(key for key, value in model['fields'].items() if value.get('auto_now')),
            auto_now_add_fields=tuple(
                key for key, value in model['fields'].items() if value.get('auto_now_add')
            ),
        )


class _Plugin:
    """最小插件替身：只提供自动开通路径需要的宿主能力。"""

    plugin_id = 'training-core'

    def __init__(self, host: FakeHost, *, capability_error: Exception | None = None) -> None:
        host.declare_cache_namespace(
            'managed_repository_backfill', operations=('get', 'set'),
            key_fields=(('name', 'str'),), default_ttl_seconds=86400,
            max_ttl_seconds=86400, max_value_bytes=64, recovery='resume_project_scan_from_start',
        )
        self.ctx = host.context()
        self.tasks: list[tuple[tuple, dict]] = []
        self.capability_error = capability_error

    def host_enqueue_task(self, *args, **kwargs):
        self.tasks.append((args, kwargs))


def _environment(name: str = 'Classifier', slug: str = 'classifier'):
    """构造 FakeHost + 一个项目，并返回 (host, plugin, 项目 id)。"""
    host = FakeHost(plugin_id='training-core')
    host.gateway.fixed_time = int(datetime.now(timezone.utc).timestamp())
    _declare(host)
    project = host.context().data.repository('Project').create(
        CreateRecord({
            'name': name, 'slug': slug, 'owner_user_id': OWNER_ID,
            'budget_source_user_id': OWNER_ID, 'created_by_id': OWNER_ID,
        }),
        idempotency_key='project',
    )
    return host, _Plugin(host), project.key.id


@pytest.fixture()
def patched_plugin(monkeypatch):
    """把 `_require_plugin()` 绑定到测试替身，避免依赖真实插件加载。"""
    def _install(plugin: _Plugin) -> _Plugin:
        monkeypatch.setattr('backend.services.auto_repository._require_plugin', lambda: plugin)
        return plugin

    return _install


class TestRepositoryNaming:
    """仓库名必须稳定且符合托管仓库契约。"""

    def test_uses_project_slug_when_valid(self, patched_plugin):
        from backend.services.auto_repository import _repository_name

        host, plugin, project_id = _environment(slug='classifier-v2')
        patched_plugin(plugin)
        assert _repository_name(project_id) == 'classifier-v2'

    def test_falls_back_for_non_ascii_project_name(self, patched_plugin):
        from backend.services.auto_repository import _repository_name

        host, plugin, project_id = _environment(name='图像分类器', slug='')
        patched_plugin(plugin)
        name = _repository_name(project_id)
        # 中文名不满足字符集，回退到稳定前缀 + 短标识
        assert name.startswith('code-')
        assert name == _repository_name(project_id)

    def test_ignores_invalid_slug_but_uses_valid_name(self, patched_plugin):
        from backend.services.auto_repository import _repository_name

        host, plugin, project_id = _environment(slug='-invalid')
        patched_plugin(plugin)
        # slug 非法时退回项目名（此处项目名合法）
        assert _repository_name(project_id) == 'Classifier'

    def test_falls_back_when_slug_and_name_are_both_invalid(self, patched_plugin):
        from backend.services.auto_repository import _repository_name

        host, plugin, project_id = _environment(name='图像分类器', slug='-invalid')
        patched_plugin(plugin)
        assert _repository_name(project_id).startswith('code-')


class TestEnsureProjectRepository:
    """开通入口的幂等、跳过与排队语义。"""

    def test_creates_operation_and_enqueues_once(self, patched_plugin):
        from backend.services.auto_repository import ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is True
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1
        assert rows[0]['state'] == 'queued'
        assert rows[0]['requested_by_user_id'] == OWNER_ID
        assert len(plugin.tasks) == 1
        assert plugin.tasks[0][0][1] == 'training_core.managed_repository'

    def test_is_idempotent_for_in_flight_operation(self, patched_plugin):
        from backend.services.auto_repository import ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is True
        # 第二次不应新建操作，也不应重复投递任务
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is False
        assert len(host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows) == 1
        assert len(plugin.tasks) == 1

    def test_skips_when_active_repository_exists(self, patched_plugin):
        from backend.services.auto_repository import ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        host.context().data.repository('CodeRepository').create(
            CreateRecord({
                'external_id': None, 'project_id': project_id,
                'url': 'ssh://git@git.example.test/team/classifier.git',
                'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
                'status': 'active', 'created_by_id': OWNER_ID,
            }),
            idempotency_key='existing-repository',
        )
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is False
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []
        assert plugin.tasks == []

    def test_skips_when_repository_was_archived_by_user(self, patched_plugin):
        from backend.services.auto_repository import ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        host.context().data.repository('CodeRepository').create(
            CreateRecord({
                'external_id': None, 'project_id': project_id,
                'url': 'ssh://git@git.example.test/team/legacy.git',
                'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
                'status': 'archived', 'created_by_id': OWNER_ID,
            }),
            idempotency_key='archived-repository',
        )
        # 归档是显式决定，不应被自动开通覆盖
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is False
        assert plugin.tasks == []

    def test_rejects_malformed_project_id(self, patched_plugin):
        from backend.services.auto_repository import ValidationError, ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        with pytest.raises(ValidationError):
            ensure_project_repository('not-a-uuid', owner_user_id=OWNER_ID)

    def test_rejects_malformed_owner(self, patched_plugin):
        from backend.services.auto_repository import ValidationError, ensure_project_repository

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        with pytest.raises(ValidationError):
            ensure_project_repository(project_id, owner_user_id=0)


class TestProjectCreatedEvent:
    """项目创建事件的消费必须安全、可忽略未知形状。"""

    def test_creates_repository_from_event_payload(self, patched_plugin):
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        # 真实链路只会收到宿主归一后的 PluginEvent（bind_event_handler 先做
        # PluginEvent.from_any），因此这里按真实形状构造。
        on_project_created(PluginEvent(
            name='training.project.created',
            data={'project_id': project_id, 'owner_user_id': OWNER_ID, 'name': 'Classifier'},
            source_plugin='training-core',
        ))
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1 and rows[0]['state'] == 'queued'

    def test_accepts_plugin_event_from_training_core(self, patched_plugin):
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        on_project_created(PluginEvent(
            name='training.project.created',
            data={'project_id': project_id, 'owner_user_id': OWNER_ID},
            source_plugin='training-core',
        ))
        assert len(host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows) == 1

    def test_rejects_event_from_other_plugin(self, patched_plugin):
        """别的插件不能借同名事件给任意项目伪造开通请求。"""
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        on_project_created(PluginEvent(
            name='training.project.created',
            data={'project_id': project_id, 'owner_user_id': OWNER_ID},
            source_plugin='training-scheduler',
        ))
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []

    def test_rejects_event_with_wrong_name(self, patched_plugin):
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        on_project_created(PluginEvent(
            name='training.project.deleted',
            data={'project_id': project_id, 'owner_user_id': OWNER_ID},
            source_plugin='training-core',
        ))
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []

    def test_ignores_payload_owner_and_uses_data_layer_owner(self, patched_plugin):
        """载荷里的 owner 不可信，必须用数据层负责人。"""
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        on_project_created(PluginEvent(
            name='training.project.created',
            data={'project_id': project_id, 'owner_user_id': 999999},
            source_plugin='training-core',
        ))
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1
        assert rows[0]['requested_by_user_id'] == OWNER_ID

    def test_skips_archived_project(self, patched_plugin):
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        host.gateway.declared_v3_models['Project'].rows[0]['archived'] = True
        on_project_created(PluginEvent(
            name='training.project.created',
            data={'project_id': project_id, 'owner_user_id': OWNER_ID},
            source_plugin='training-core',
        ))
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []

    @pytest.mark.parametrize('payload', [
        None, [], 'payload',
        {'project_id': 'not-a-uuid', 'owner_user_id': OWNER_ID},
        {'project_id': '123e4567-e89b-12d3-a456-426614174000', 'owner_user_id': '7'},
        {'owner_user_id': OWNER_ID},
    ])
    def test_ignores_invalid_payload_without_raising(self, patched_plugin, payload):
        from backend.services.auto_repository import on_project_created

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        # 事件已发布，处理失败不能抛出（否则 Outbox 会反复重投）
        on_project_created(payload)
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []


class TestReconcileReArmsTransientFailures:
    """平台不可用导致的失败必须能自动复活，否则项目永久没有仓库。"""

    @staticmethod
    def _fail_as_provider_unavailable(host, plugin, project_id):
        """把已建操作直接落到 provider_unavailable 失败态。"""
        from backend.repositories.managed_repositories import ManagedRepositoryRepository

        repository = ManagedRepositoryRepository(host.context().data)
        from backend.managed_repository_contracts import ManagedRepositoryCreate

        record, _ = repository.request(ManagedRepositoryCreate.parse(
            {'name': 'classifier', 'description': ''},
            project_id=project_id, user_id=OWNER_ID, idempotency_key=f'auto-repository:{project_id}',
        ))
        claimed = repository.claim(record.id, generation=1, now=datetime.now(timezone.utc))
        return repository.fail(claimed, code='provider_unavailable')

    def test_failed_operation_is_revived_and_enqueued(self, patched_plugin):
        from backend.services.managed_repositories import reconcile

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        failing = self._fail_as_provider_unavailable(host, plugin, project_id)
        assert failing.state == 'failed'
        # 把失败时间推到复活窗口之外
        host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        )
        result = reconcile(plugin, {})
        assert result['revived'] == 1
        assert result['scheduled'] == 1
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['state'] == 'queued'
        assert plugin.tasks

    def test_permission_failure_is_not_revived(self, patched_plugin):
        """permission_denied 必须永不自动复活——包括补建路径。

        关键：项目创建时间要推到补建宽限期之外，否则测试会因为补建被跳过而
        「碰巧通过」，把这条不变量误判成成立。
        """
        from backend.repositories.managed_repositories import ManagedRepositoryRepository
        from backend.services.managed_repositories import reconcile

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        repository = ManagedRepositoryRepository(host.context().data)
        from backend.managed_repository_contracts import ManagedRepositoryCreate

        record, _ = repository.request(ManagedRepositoryCreate.parse(
            {'name': 'classifier', 'description': ''},
            project_id=project_id, user_id=OWNER_ID, idempotency_key=f'auto-repository:{project_id}',
        ))
        claimed = repository.claim(record.id, generation=1, now=datetime.now(timezone.utc))
        repository.fail(claimed, code='permission_denied')
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        rows[0]['updated_at'] = datetime.now(timezone.utc) - timedelta(minutes=10)
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        result = reconcile(plugin, {})
        assert result['revived'] == 0
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1
        assert rows[0]['state'] == 'failed'
        assert rows[0]['error_code'] == 'permission_denied'
        assert rows[0]['generation'] == 1

    def test_retry_generation_cap_stops_endless_revival(self, patched_plugin):
        """代次到顶后既不能 rearm，也不能被补建路径复活。"""
        from backend.repositories.managed_repositories import ManagedRepositoryRepository
        from backend.services.managed_repositories import reconcile

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        self._fail_as_provider_unavailable(host, plugin, project_id)
        row = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]
        row['generation'] = 5
        row['updated_at'] = datetime.now(timezone.utc) - timedelta(minutes=10)
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        repository = ManagedRepositoryRepository(host.context().data)
        assert repository.rearm_candidates(now=datetime.now(timezone.utc)) == ()
        result = reconcile(plugin, {})
        assert result['revived'] == 0
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['generation'] == 5


class TestReconcileBackfillsMissingProjects:
    """事件只投递一次；漏掉的项目必须靠项目事实对账补建。"""

    def test_backfill_never_revives_existing_failed_operation(self, patched_plugin):
        """补建路径只处理从未有过记录的项目，绝不复活既有失败操作。

        这是 P0 回归防线：补建若调用 ensure 的 allow_retry 分支，就会绕过
        rearm 的错误码白名单/代次上限/冷却，把永久失败变成 60 秒热循环。
        """
        from backend.repositories.managed_repositories import ManagedRepositoryRepository
        from backend.services.managed_repositories import backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        repository = ManagedRepositoryRepository(host.context().data)
        from backend.managed_repository_contracts import ManagedRepositoryCreate

        record, _ = repository.request(ManagedRepositoryCreate.parse(
            {'name': 'classifier', 'description': ''},
            project_id=project_id, user_id=OWNER_ID, idempotency_key=f'auto-repository:{project_id}',
        ))
        claimed = repository.claim(record.id, generation=1, now=datetime.now(timezone.utc))
        repository.fail(claimed, code='storage_limit')
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        for _ in range(3):
            assert backfill(plugin, {})['backfilled'] == 0
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1
        assert rows[0]['state'] == 'failed'
        assert rows[0]['error_code'] == 'storage_limit'
        assert rows[0]['generation'] == 1

    def test_backfills_project_without_any_operation(self, patched_plugin):
        from backend.services.auto_repository import ensure_project_repository
        from backend.services.managed_repositories import backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []
        # 把项目创建时间推到宽限期之外，模拟「事件已丢失」的历史项目
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        result = backfill(plugin, {})
        assert result['backfilled'] == 1
        rows = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows
        assert len(rows) == 1 and rows[0]['state'] == 'queued'
        # 幂等：第二轮不应重复补建
        assert ensure_project_repository(project_id, owner_user_id=OWNER_ID) is False
        assert backfill(plugin, {})['backfilled'] == 0

    def test_backfill_covers_projects_beyond_first_page(self, patched_plugin):
        """超过单页 50 个的项目也必须补到（固定首屏会永久饿死尾部）。"""
        from backend.services.managed_repositories import BACKFILL_BATCH_SIZE, backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        data = host.context().data
        stale = datetime.now(timezone.utc) - timedelta(minutes=30)
        total = BACKFILL_BATCH_SIZE + 10
        for index in range(total - 1):
            created = data.repository('Project').create(CreateRecord({
                'name': f'Project-{index:03d}', 'slug': f'project-{index:03d}',
                'owner_user_id': OWNER_ID, 'budget_source_user_id': OWNER_ID,
                'created_by_id': OWNER_ID,
            }), idempotency_key=f'project-{index:03d}')
            host.gateway.declared_v3_models['Project'].rows[-1]['created_at'] = stale
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = stale
        assert backfill(plugin, {})['backfilled'] == BACKFILL_BATCH_SIZE
        assert backfill(plugin, {})['backfilled'] == total - BACKFILL_BATCH_SIZE
        host.clear_cache()
        assert backfill(plugin, {})['backfilled'] == 0
        assert len(host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows) == total

    def test_one_failing_project_does_not_block_others(self, patched_plugin):
        """单项目异常必须隔离，否则整轮对账失败、其余项目也补不到。"""
        from backend.services import managed_repositories as service

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        stale = datetime.now(timezone.utc) - timedelta(minutes=30)
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = stale
        calls = []

        def boom(pid, *, owner_user_id, allow_retry=False):
            calls.append(pid)
            raise RuntimeError('simulated failure')

        import sys
        auto = sys.modules['backend.services.auto_repository']
        previous = auto.ensure_project_repository
        auto.ensure_project_repository = boom
        try:
            result = service.backfill(plugin, {})
        finally:
            auto.ensure_project_repository = previous
        assert calls == [project_id]
        assert result['backfilled'] == 0

    def test_backfill_respects_grace_period(self, patched_plugin):
        """刚创建的项目在宽限期内，交给正常事件投递，不抢跑补建。"""
        from backend.services.managed_repositories import backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        assert backfill(plugin, {})['backfilled'] == 0
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []

    def test_backfill_skips_archived_projects(self, patched_plugin):
        from backend.services.managed_repositories import backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        host.gateway.declared_v3_models['Project'].rows[0]['archived'] = True
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        assert backfill(plugin, {})['backfilled'] == 0

    def test_backfill_skips_projects_that_already_have_repository(self, patched_plugin):
        from backend.services.managed_repositories import backfill

        host, plugin, project_id = _environment()
        patched_plugin(plugin)
        host.context().data.repository('CodeRepository').create(
            CreateRecord({
                'external_id': None, 'project_id': project_id,
                'url': 'ssh://git@git.example.test/team/classifier.git',
                'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
                'status': 'active', 'created_by_id': OWNER_ID,
            }),
            idempotency_key='existing-repository',
        )
        host.gateway.declared_v3_models['Project'].rows[0]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        )
        assert backfill(plugin, {})['backfilled'] == 0
        assert host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows == []
