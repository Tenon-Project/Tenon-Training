"""仓库就绪后自动准备首个代码镜像。

代码仓库随项目自动开通；若还要用户先去代码页手动「发布为代码镜像」才能
提交训练，"自动无感"就是假的。本模块是这条链路的最后一环。
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, DataQuery, UpdateRecord
from src.plugin_sdk.testing import FakeHost

from backend.model_definitions import DATABASE_MODELS_BY_NAME


OWNER_ID = 7
_MODELS = ('ProjectDeletionIntent', 'Project', 'CodeRepository', 'CodeSnapshot', 'CodeUploadPackage')


def _model_defaults(model) -> dict:
    """构造 FakeHost 的默认值表。

    真实数据层会把未显式写入的 nullable 列填 NULL，而 FakeHost 不会；这里
    为 nullable 且无 default 的列显式补 None，否则读取侧 from_dto 会 KeyError。
    """
    defaults = {
        key: {} if value['default'] == '{}' else value['default']
        for key, value in model['fields'].items() if 'default' in value
    }
    for key, value in model['fields'].items():
        if value.get('null') and key not in defaults and not value.get('auto_now') and not value.get('auto_now_add'):
            defaults[key] = None
    return defaults


@pytest.fixture()
def source(monkeypatch):
    from backend.services import code_snapshot_bootstrap

    host = FakeHost(plugin_id='training-core')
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
            defaults=_model_defaults(model),
            auto_now_fields=tuple(key for key, value in model['fields'].items() if value.get('auto_now')),
            auto_now_add_fields=tuple(
                key for key, value in model['fields'].items() if value.get('auto_now_add')
            ),
        )
    data = host.context().data
    plugin = SimpleNamespace(
        plugin_id='training-core',
        ctx=SimpleNamespace(data=data),
        tasks=[],
        host_enqueue_task=lambda *args, **kwargs: plugin.tasks.append((args, kwargs)),
    )
    # create_git_snapshot 通过 code_delivery 的插件访问器取存储能力。
    monkeypatch.setattr('backend.services.code_delivery._get_plugin', lambda: plugin)
    return code_snapshot_bootstrap, plugin, data


def _project(data):
    return data.repository('Project').create(CreateRecord({
        'name': 'Demo', 'slug': 'demo', 'owner_user_id': OWNER_ID,
        'budget_source_user_id': OWNER_ID, 'created_by_id': OWNER_ID,
    }), idempotency_key='project')


def _repository(data, project_id, *, status='active', external_id=None):
    return data.repository('CodeRepository').create(CreateRecord({
        'external_id': external_id or str(uuid4()),
        'project_id': project_id,
        'url': 'ssh://git@git.example.test/team/demo.git',
        'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
        'status': status, 'created_by_id': OWNER_ID,
    }), idempotency_key=f'repository-{status}')


class TestEnsureFirstSnapshot:
    """默认分支快照的自动创建与跳过条件。"""

    def test_creates_snapshot_for_new_repository(self, source):
        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)
        created = module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        )
        assert created is True
        rows = data.repository('CodeSnapshot').list(DataQuery()).records
        assert len(rows) == 1
        assert rows[0].fields['ref'] == 'main'
        assert plugin.tasks, '物化任务必须入队'

    def test_skips_when_ready_snapshot_exists(self, source):
        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        ) is True
        # 第二次（例如事件重复投递）不应再建
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        ) is False

    def test_initial_enqueue_failure_keeps_a_single_pending_snapshot(self, source, monkeypatch):
        """首次入队失败时保留快照供恢复任务重投。"""
        from src.plugin_sdk.errors import PluginUnavailableError

        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)

        def unavailable(*args, **kwargs):
            raise PluginUnavailableError()

        monkeypatch.setattr(plugin, 'host_enqueue_task', unavailable)
        arguments = {'project_id': project.key.id, 'repository_id': external_id, 'actor_user_id': OWNER_ID}
        assert module.ensure_first_snapshot(plugin, **arguments) is True
        assert module.ensure_first_snapshot(plugin, **arguments) is False
        rows = data.repository('CodeSnapshot').list(DataQuery()).records
        assert len(rows) == 1
        assert rows[0].fields['status'] == 'pending'

    def test_skips_inactive_repository(self, source):
        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, status='archived', external_id=external_id)
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        ) is False

    def test_rejects_repository_from_another_project(self, source):
        module, plugin, data = source
        project = _project(data)
        other_project = data.repository('Project').create(CreateRecord({
            'name': 'Other', 'slug': 'other', 'owner_user_id': 8,
            'budget_source_user_id': 8, 'created_by_id': 8,
        }), idempotency_key='other-project')
        external_id = str(uuid4())
        _repository(data, other_project.key.id, external_id=external_id)
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        ) is False

    def test_unknown_repository_is_skipped(self, source):
        module, plugin, data = source
        project = _project(data)
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=str(uuid4()), actor_user_id=OWNER_ID,
        ) is False


class TestEventEntry:
    """事件入口必须容忍畸形载荷，且不能抛出（仓库本身已可用）。"""

    @pytest.mark.parametrize('payload', [
        None, [], 'payload', {},
        {'project_id': 1, 'repository_id': 'x', 'actor_user_id': 7},
        {'project_id': str(uuid4()), 'repository_id': 'x', 'actor_user_id': '7'},
    ])
    def test_malformed_payload_is_ignored(self, source, payload):
        module, plugin, data = source
        module.enqueue_first_snapshot(plugin, SimpleNamespace(payload=payload))
        assert plugin.tasks == []

    def test_valid_payload_triggers_snapshot(self, source):
        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)
        module.enqueue_first_snapshot(plugin, SimpleNamespace(payload={
            'project_id': project.key.id,
            'repository_id': external_id,
            'actor_user_id': OWNER_ID,
        }))
        rows = data.repository('CodeSnapshot').list(DataQuery()).records
        assert len(rows) == 1


class TestRunnerSeesTheCode:
    """自动建出的快照必须真的能被调度解析成 runner 的代码引用。

    这是「训练能否取到代码」的判据：不是仓库存在，而是调度时
    `code_repo_ref.snapshot_id` 能解析到一个 ready 快照。
    """

    def test_ready_snapshot_is_resolvable_for_dispatch(self, source):
        from backend.repositories.code_snapshot_reads import CodeSnapshotReadRepository

        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)
        assert module.ensure_first_snapshot(
            plugin, project_id=project.key.id, repository_id=external_id, actor_user_id=OWNER_ID,
        ) is True
        created = data.repository('CodeSnapshot').list(DataQuery()).records[0]
        snapshot_id = str(created.key.id)
        # 物化 worker 会把状态推进到 ready；这里模拟其时序结果。
        data.repository('CodeSnapshot').update(
            created.key, UpdateRecord({'status': 'ready'}), expected_version=created.version,
        )
        resolved = CodeSnapshotReadRepository(data).get_ready_for_project(project.key.id, snapshot_id)
        assert resolved is not None
        assert resolved.id == snapshot_id


class TestReadOnlyPayloadMapping:
    """Outbox 真实投递的 payload 是 mappingproxy，不是 dict。

    之前只测 dict，导致「载荷缺失」分支在真实链路静默命中，仓库就绪后
    永远不建快照。
    """

    def test_mapping_proxy_payload_triggers_snapshot(self, source):
        from types import MappingProxyType

        module, plugin, data = source
        project = _project(data)
        external_id = str(uuid4())
        _repository(data, project.key.id, external_id=external_id)
        module.enqueue_first_snapshot(plugin, SimpleNamespace(payload=MappingProxyType({
            'project_id': project.key.id,
            'repository_id': external_id,
            'actor_user_id': OWNER_ID,
        })))
        rows = data.repository('CodeSnapshot').list(DataQuery()).records
        assert len(rows) == 1
