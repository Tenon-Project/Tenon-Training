"""导入 worker 各阶段的流程与恢复测试。

覆盖租约中止、单次导入与画像注册、大小写归一、等待与超时判定、
取消后不收尾、以及更新导入绑定精确目标。
"""

from __future__ import annotations

import base64
import pytest
import training_cvat_test_factories as F
from import_fakes import FakeCvatClient, FakeImportPlugin
from test_import_runs import _command, _connection


def test_abort_keeps_verified_receipt_when_template_is_unavailable(monkeypatch):
    """验证模板不可用导致中止时仍保留已核验的回执与条目摘要。"""
    from types import SimpleNamespace
    from backend.services import import_workers
    calls = []
    monkeypatch.setattr(import_workers, '_resolved_template', lambda _: (_ for _ in ()).throw(RuntimeError('disabled template')))
    monkeypatch.setattr(import_workers, 'call_import_core', lambda *_args: calls.append(_args))
    imported = SimpleNamespace(receipt='verified-receipt', entries=(SimpleNamespace(path='image.jpg',
        sha256='a' * 64, size_bytes=4, object_key='plugin/training-core/cas/aa/' + 'a' * 64),))
    import_workers._abort_core(object(), SimpleNamespace(), 'lease-1', ('a' * 64,), imported)
    assert len(calls) == 1
    payload = calls[0][-1]
    assert payload['receipt'] == imported.receipt
    assert payload['original_entries'][0]['sha256'] == 'a' * 64


def test_finished_cvat_request_imports_once_and_finalizes_core_profile():
    """验证导出完成后只导入一次并完成画像注册，重投递不重复调用。"""
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(81,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000081'
    connection = _connection(plugin, 81, project_id)
    run = create_import_run(F.actor(81), _command(project_id, connection.id), plugin_service=plugin)

    export_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: client,
    )
    client.finish()
    result = poll_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: client,
    )

    completed = get_import_run(F.actor(81), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert result['status'] == 'completed', completed.error_summary
    assert completed.status == 'completed'
    assert completed.dataset_version_id == '00000000-0000-0000-0000-000000000701'
    assert plugin.core_calls == [
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.finalize',
        'training.dataset.consumption.register',
    ]
    finalize_payload = plugin.core_payloads[1][1]
    assert 'content_hash' not in finalize_payload
    assert finalize_payload['total_size_bytes'] == (
        72
        - len(b'path: .\n')
        + len(b'\nval: train.txt\n')
        - len(b'data/images/')
        + len(b'./images/')
    )
    data_entry = next(item for item in finalize_payload['entries'] if item['path'] == 'data.yaml')
    assert data_entry['source_sha256'] == 'a' * 64
    assert data_entry['text_replacements'] == [{
        'old_text_base64': base64.b64encode(b'path: .\n').decode('ascii'),
        'new_text_base64': base64.b64encode(b'').decode('ascii'),
    }]
    assert base64.b64decode(data_entry['append_text_base64'], validate=True) == b'\nval: train.txt\n'
    train_entry = next(item for item in finalize_payload['entries'] if item['path'] == 'train.txt')
    assert train_entry['text_replacements'] == [{
        'old_text_base64': base64.b64encode(b'data/images/').decode('ascii'),
        'new_text_base64': base64.b64encode(b'./images/').decode('ascii'),
        'expected_count': 1,
    }]
    profile_payload = plugin.core_payloads[-1][1]
    assert profile_payload['args'] == [
        'detect',
        'train',
        f"data=${{SM_WORKSPACE_ROOT}}/datasets/{completed.dataset_version_id}/data.yaml",
    ]
    assert 'signature=transient' not in repr(completed)

    replay = poll_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: client,
    )
    assert replay['status'] == 'completed'
    assert len(plugin.core_calls) == 3


def test_capitalized_cvat_task_export_normalizes_train_file_and_yaml():
    """E149：CVAT 2.73 task 导出 Train.txt 与 `Train: Train.txt` 必须转为小写并补齐 val。"""
    from types import SimpleNamespace
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    class CapitalizedPlugin(FakeImportPlugin):
        """返回大写目录与文件名的归档导入替身。"""

        def host_import_external_archive(self, **kwargs):
            """构造含 Train.txt 与 images/Train 路径的归档清单。"""
            digest_a, digest_b, digest_c, digest_d = 'a' * 64, 'b' * 64, 'c' * 64, 'd' * 64
            entries = (
                SimpleNamespace(path='data.yaml', sha256=digest_a, size_bytes=20, object_key=f'plugin/training-core/cas/{digest_a[:2]}/{digest_a}'),
                SimpleNamespace(path='images/Train/a.jpg', sha256=digest_b, size_bytes=30, object_key=f'plugin/training-core/cas/{digest_b[:2]}/{digest_b}'),
                SimpleNamespace(path='labels/Train/a.txt', sha256=digest_c, size_bytes=10, object_key=f'plugin/training-core/cas/{digest_c[:2]}/{digest_c}'),
                SimpleNamespace(path='Train.txt', sha256=digest_d, size_bytes=12, object_key=f'plugin/training-core/cas/{digest_d[:2]}/{digest_d}'),
            )
            return SimpleNamespace(
                lease_id='lease-1',
                content_hash='d' * 64,
                total_size_bytes=72,
                entries=entries,
                created_blob_hashes=(digest_a, digest_b, digest_c, digest_d),
                receipt='signed-import-fixture-receipt',
            )

    plugin = CapitalizedPlugin(member_user_ids=(83,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000083'
    connection = _connection(plugin, 83, project_id)
    run = create_import_run(F.actor(83), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()
    result = poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    completed = get_import_run(F.actor(83), project_id=project_id, import_run_id=run.id, plugin_service=plugin)

    assert result['status'] == 'completed', completed.error_summary
    payload = plugin.core_payloads[1][1]
    assert payload['total_size_bytes'] == (
        72 - len(b'path: .\n') + len(b'\nval: train.txt\n') - len(b'data/images/') + len(b'./images/')
    )
    data_entry = next(item for item in payload['entries'] if item['path'] == 'data.yaml')
    assert data_entry['text_replacements'] == [
        {
            'old_text_base64': base64.b64encode(b'Train: Train.txt').decode('ascii'),
            'new_text_base64': base64.b64encode(b'train: train.txt').decode('ascii'),
        },
        {
            'old_text_base64': base64.b64encode(b'path: .\n').decode('ascii'),
            'new_text_base64': base64.b64encode(b'').decode('ascii'),
        },
    ]
    assert base64.b64decode(data_entry['append_text_base64'], validate=True) == b'\nval: train.txt\n'
    assert not any(item['path'] == 'Train.txt' for item in payload['entries'])
    train_entry = next(item for item in payload['entries'] if item['path'] == 'train.txt')
    assert train_entry['source_sha256'] == 'd' * 64
    assert train_entry['text_replacements'] == [{
        'old_text_base64': base64.b64encode(b'data/images/').decode('ascii'),
        'new_text_base64': base64.b64encode(b'./images/').decode('ascii'),
        'expected_count': 1,
    }]


def test_profile_registration_failure_resumes_without_refinalizing_dataset():
    """验证画像注册临时失败后从校验态续跑，不重复 finalize 数据集。"""
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, import_worker_handler, poll_worker_handler

    class FlakyProfilePlugin(FakeImportPlugin):
        """首次画像注册抛错、其后放行的插件替身。"""

        def __init__(self, **kwargs):
            """初始化父类状态并增加画像注册尝试计数。"""
            super().__init__(**kwargs)
            self.profile_attempts = 0

        def call_plugin_api(self, target_plugin_id, api_name, *args):
            """对画像注册 API 按尝试次数注入一次失败。"""
            if api_name == 'training.dataset.consumption.register':
                self.core_calls.append(api_name)
                self.profile_attempts += 1
                if self.profile_attempts == 1:
                    raise RuntimeError('temporary profile registry failure')
                return {'id': '00000000-0000-0000-0000-000000000703'}
            return super().call_plugin_api(target_plugin_id, api_name, *args)

    plugin = FlakyProfilePlugin(member_user_ids=(86,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000086'
    connection = _connection(plugin, 86, project_id)
    run = create_import_run(F.actor(86), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()

    first = poll_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: client,
    )

    pending = get_import_run(F.actor(86), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert first['status'] == 'validating', pending.error_summary
    assert pending.dataset_version_id == '00000000-0000-0000-0000-000000000701'
    assert plugin.core_calls == [
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.finalize',
        'training.dataset.consumption.register',
    ]
    assert plugin.enqueued[-1][1] == 'training_cvat.import'
    assert plugin.enqueued[-1][4] == {'delay_seconds': 5}

    completed = import_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: (_ for _ in ()).throw(AssertionError('must not call CVAT again')),
    )

    assert completed['status'] == 'completed'
    assert plugin.core_calls == [
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.finalize',
        'training.dataset.consumption.register',
        'training.dataset.consumption.register',
    ]
    secret_namespace, secret_key = next(iter(plugin.secrets))
    assert plugin.archive_imports == [(
        'signed-lease-token',
        'https://cvat.example/export.zip?signature=transient',
        f'plugin-secret://training-cvat/{secret_namespace}/{secret_key}',
        'Bearer',
    )]


def test_waiting_request_requeues_with_uuid_only_payload():
    """验证请求未完成时以仅含运行标识的载荷延迟重排队。"""
    from backend.services.import_runs import create_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(82,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000082'
    connection = _connection(plugin, 82, project_id)
    run = create_import_run(F.actor(82), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    result = poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    assert result['status'] == 'waiting_cvat'
    assert plugin.enqueued[-1][1] == 'training_cvat.poll'
    assert plugin.enqueued[-1][2] == {'import_run_id': run.id}
    assert set(plugin.enqueued[-1][2]) == {'import_run_id'}
    assert plugin.enqueued[-1][4] == {'delay_seconds': 5}


def test_waiting_progress_passes_through_cvat_request_progress():
    """CVAT 导出真实进度必须映射进等待区间，禁止大导出进度长期原地不动。"""
    from backend.dtos import CvatAsyncRequest
    from backend.services.import_runs import create_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(87,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000087'
    connection = _connection(plugin, 87, project_id)
    run = create_import_run(F.actor(87), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.request = CvatAsyncRequest(
        id='rq-1', status='started', progress=60, message='', result_url='', operation='export:dataset',
    )

    result = poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    assert result['status'] == 'waiting_cvat'
    assert result['progress'] == 28


def test_cancelled_run_cannot_finalize_after_worker_redelivery():
    """验证已取消的运行被重投递时不再调用宿主 API 或导入归档。"""
    from backend.services.import_runs import cancel_import_run, create_import_run
    from backend.services.import_workers import import_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(83,))
    project_id = '00000000-0000-0000-0000-000000000083'
    connection = _connection(plugin, 83, project_id)
    run = create_import_run(F.actor(83), _command(project_id, connection.id), plugin_service=plugin)
    cancel_import_run(F.actor(83), project_id=project_id, import_run_id=run.id, plugin_service=plugin)

    result = import_worker_handler({'import_run_id': run.id}, plugin_service=plugin)

    assert result['status'] == 'cancelled'
    assert plugin.core_calls == []
    assert plugin.archive_imports == []


def test_confirmed_stalled_progress_fails_run_even_with_low_poll_count():
    """回查上游确认进度停滞 30 分钟，与轮询次数无关。"""
    from datetime import datetime, timedelta, timezone

    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(89,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000089'
    connection = _connection(plugin, 89, project_id)
    run = create_import_run(F.actor(89), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    repository = CvatDataRepository()
    row = repository.get_import_run(run.id)
    assert row is not None
    stalled_at = datetime.now(timezone.utc) - timedelta(minutes=31)
    repository.update_import_run(row, {'progress': row.progress, 'progress_changed_at': stalled_at})

    from unittest.mock import patch
    with patch.object(client, 'get_request', wraps=client.get_request) as upstream:
        result = poll_worker_handler(
            {'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _: client,
        )
        upstream.assert_called_once_with('rq-1')
    assert plugin.archive_imports == []

    failed = get_import_run(F.actor(89), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert result['error_code'] == 'cvat_export_timeout'
    assert failed.status == 'failed'


def test_hard_poll_timeout_confirms_upstream_is_unfinished_before_failing():
    """验证轮询达硬上限时先回查上游确认未完成再判失败。"""
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(84,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000084'
    connection = _connection(plugin, 84, project_id)
    run = create_import_run(F.actor(84), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    repository = CvatDataRepository()
    row = repository.get_import_run(run.id)
    assert row is not None
    repository.update_import_run(row, {'poll_count': 360})

    from unittest.mock import patch
    with patch.object(client, 'get_request', wraps=client.get_request) as upstream:
        result = poll_worker_handler(
            {'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _: client,
        )
        upstream.assert_called_once_with('rq-1')
    assert plugin.archive_imports == []

    failed = get_import_run(F.actor(84), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert result['error_code'] == 'cvat_export_timeout'
    assert failed.status == 'failed'


@pytest.mark.parametrize(
    ('hard_expired', 'upstream_finished', 'expected_status', 'expected_code', 'archive_count'),
    [
        (False, False, 'waiting_cvat', None, 0),
        (False, True, 'completed', None, 1),
        (True, True, 'failed', 'cvat_export_completed_after_wait', 0),
    ],
)
def test_delayed_poll_checks_real_upstream_state_before_timeout(
    hard_expired, upstream_finished, expected_status, expected_code, archive_count,
):
    """验证延迟轮询按上游真实状态决定继续等待、完成或判超时失败。"""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from backend.dtos import CvatAsyncRequest
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    plugin = FakeImportPlugin(member_user_ids=(90,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000090'
    connection = _connection(plugin, 90, project_id)
    run = create_import_run(F.actor(90), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _: client)
    repository = CvatDataRepository()
    row = repository.get_import_run(run.id)
    changes = {'progress_changed_at': datetime.now(timezone.utc) - timedelta(minutes=31)}
    if hard_expired:
        changes['poll_count'] = 360
    repository.update_import_run(row, changes)
    if upstream_finished:
        client.finish()
    else:
        client.request = CvatAsyncRequest(
            id='rq-1', status='started', progress=60, message='', result_url='', operation='export:dataset',
        )

    with patch.object(client, 'get_request', wraps=client.get_request) as upstream:
        result = poll_worker_handler(
            {'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _: client,
        )
        upstream.assert_called_once_with('rq-1')
    assert result['status'] == expected_status
    assert result.get('error_code') == expected_code
    assert len(plugin.archive_imports) == archive_count
    stored = get_import_run(F.actor(90), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert stored.status == expected_status
    if expected_status == 'waiting_cvat':
        assert stored.progress == 28 and stored.progress > row.progress
        assert result['retry_after_seconds'] == 5
    if expected_code:
        assert stored.error_code == expected_code


def test_profile_registration_timeout_fails_run_instead_of_rescheduling_forever():
    """validating-resume 重试路径也必须受等待上限约束，否则主程序对失败导入永远干等。"""
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run, get_import_run
    from backend.services.import_workers import export_worker_handler, import_worker_handler, poll_worker_handler

    class BrokenProfilePlugin(FakeImportPlugin):
        """画像注册始终抛错的插件替身。"""

        def call_plugin_api(self, target_plugin_id, api_name, *args):
            """对画像注册 API 始终注入永久性失败。"""
            if api_name == 'training.dataset.consumption.register':
                self.core_calls.append(api_name)
                raise RuntimeError('permanent profile registry failure')
            return super().call_plugin_api(target_plugin_id, api_name, *args)

    plugin = BrokenProfilePlugin(member_user_ids=(88,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000088'
    connection = _connection(plugin, 88, project_id)
    run = create_import_run(F.actor(88), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()
    poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    repository = CvatDataRepository()
    row = repository.get_import_run(run.id)
    assert row is not None
    assert row.status == 'validating'
    repository.update_import_run(row, {'poll_count': 360})

    result = import_worker_handler(
        {'import_run_id': run.id},
        plugin_service=plugin,
        client_factory=lambda _config: (_ for _ in ()).throw(AssertionError('must not call CVAT')),
    )

    failed = get_import_run(F.actor(88), project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    assert result['error_code'] == 'import_stage_timeout'
    assert failed.status == 'failed'
    assert 'permanent profile registry failure' in failed.error_summary
    assert [task for _queue, task, *_rest in plugin.enqueued if task == 'training_cvat.import'] == ['training_cvat.import']


def test_template_validation_failure_aborts_core_lease():
    """验证模板校验失败时中止宿主租约，不调用 finalize。"""
    from types import SimpleNamespace
    from backend.services.import_runs import create_import_run
    from backend.services.import_workers import export_worker_handler, poll_worker_handler

    class InvalidArchivePlugin(FakeImportPlugin):
        """返回不含 data.yaml 的非法归档清单的插件替身。"""

        def host_import_external_archive(self, *, lease_token, download_url, **kwargs):
            """构造仅含单张图片的归档条目以触发校验失败。"""
            digest = 'a' * 64
            return SimpleNamespace(
                lease_id='lease-1',
                content_hash='b' * 64,
                total_size_bytes=10,
                entries=(SimpleNamespace(
                    path='images/train/a.jpg',
                    sha256=digest,
                    size_bytes=10,
                    object_key=f'plugin/training-core/cas/{digest[:2]}/{digest}',
                ),),
                created_blob_hashes=(digest,),
                receipt='signed-invalid-archive-receipt',
            )

    plugin = InvalidArchivePlugin(member_user_ids=(85,))
    client = FakeCvatClient()
    project_id = '00000000-0000-0000-0000-000000000085'
    connection = _connection(plugin, 85, project_id)
    run = create_import_run(F.actor(85), _command(project_id, connection.id), plugin_service=plugin)
    export_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)
    client.finish()

    result = poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin, client_factory=lambda _config: client)

    assert result['status'] == 'failed'
    assert plugin.core_calls == [
        'training.dataset.external_tree_import.start',
        'training.dataset.external_tree_import.abort',
    ]


@pytest.mark.parametrize("branchless", [False, True])
def test_update_worker_starts_a_fresh_export_and_binds_exact_target(branchless):
    """验证更新导入重新发起导出并绑定精确的数据集与分支目标。"""
    from backend.repositories import CvatDataRepository
    from backend.services import import_runs, import_workers

    did = '00000000-0000-0000-0000-000000008011'
    vid = '00000000-0000-0000-0000-000000008012'
    import uuid
    bid = (str(uuid.uuid5(uuid.NAMESPACE_URL, f'training-core:dataset-main:{did}'))
           if branchless else '00000000-0000-0000-0000-000000008013')

    class UpdatePlugin(FakeImportPlugin):
        """补齐来源查询响应并把 finalize 结果绑到指定数据集的插件替身。"""

        def call_plugin_api(self, target, api, *args):
            """拦截来源查询与 finalize，其余调用透传父类实现。"""
            if api == 'training.dataset.external_tree_import.source':
                return {'dataset_name': 'road-signs', 'dataset_id': did, 'version_id': vid,
                        'version': 'v1', 'archived': False, 'content_hash': 'a' * 64}
            response = super().call_plugin_api(target, api, *args)
            if api == 'training.dataset.external_tree_import.finalize':
                response.update(dataset_id=did, branch_id=bid)
            return response

    class FreshClient(FakeCvatClient):
        """强制要求新导出并复现父类启动流程的客户端替身。"""

        def start_export(self, *args, require_new=False):
            """断言必须请求新导出，避免复用旧请求标识。"""
            assert require_new is True
            return super().start_export(*args)

    plugin = UpdatePlugin(member_user_ids=(81,))
    project = '00000000-0000-0000-0000-000000000081'
    actor = F.actor(81)
    connection = _connection(plugin, 81, project)
    old = import_runs.create_import_run(actor, _command(project, connection.id), plugin_service=plugin)
    repo = CvatDataRepository()
    repo.update_import_run(repo.get_import_run(old.id), {'status': 'completed',
        'dataset_id': did, 'dataset_version_id': vid, 'content_hash': 'a' * 64,
        'cvat_request_id': 'old-export-id'})
    run = import_runs.update_dataset_import(actor, _command(project, connection.id, version='v2'),
        dataset_id=did, version_id=vid, branch_id="" if branchless else bid, plugin_service=plugin)
    client = FreshClient()
    import_workers.export_worker_handler({'import_run_id': run.id}, plugin_service=plugin,
                                         client_factory=lambda _: client)
    assert client.started and repo.get_import_run(run.id).cvat_request_id != 'old-export-id'
    client.finish()
    result = import_workers.poll_worker_handler({'import_run_id': run.id}, plugin_service=plugin,
                                      client_factory=lambda _: client)
    assert result['status'] == 'completed'
    start = next(payload for api, payload in plugin.core_payloads if api.endswith('.start'))
    assert start['target_dataset_id'] == did and start['target_branch_id'] == bid and start['source_version_id'] == vid
    assert start['bootstrap_main'] is branchless
    new = repo.get_import_run(run.id)
    assert new.dataset_id == did and new.dataset_version_id != vid
    assert repo.get_import_run(old.id).dataset_version_id == vid
