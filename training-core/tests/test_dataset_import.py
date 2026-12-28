"""外部数据集导入：清单到落库全链路（使用替身传输端口）。"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import NotFound, UpstreamUnavailable, ValidationError
from backend.services import dataset as dataset_service
from backend.services import dataset_import
from backend.services.dataset_file_edit import edit_dataset_file

pytestmark = pytest.mark.django_db(transaction=True)


class _HttpResponse:
    """模拟出站 HTTP 响应。"""

    def __init__(self, payload, status_code: int = 200) -> None:
        """序列化载荷并设置状态码。"""
        self.status_code = status_code
        self.text = json.dumps(payload)


class _StubObjectStorage:
    """记录写入的内存对象存储。

    CAS 落盘路径会用到 ``head``/``sha256``/``read_range``/``compose``，
    桩必须涵盖这些契约方法，否则「导入写入 CAS」这段在测试里根本走不到。
    """

    def __init__(self, sink: dict[str, bytes]) -> None:
        """绑定存储写入目标字典。"""
        self._sink = sink

    def write(self, key, data, *, content_type='application/octet-stream'):
        """保存对象并返回元数据。"""
        self._sink[str(key)] = bytes(data)
        return SimpleNamespace(key=str(key), size_bytes=len(data))

    def head(self, key):
        """返回对象元数据；不存在时返回 None。"""
        payload = self._sink.get(str(key))
        if payload is None:
            return None
        return SimpleNamespace(key=str(key), size_bytes=len(payload))

    def read_range(self, key, *, offset: int, length: int):
        """按区间读取对象内容。"""
        return self._sink[str(key)][offset:offset + length]

    def sha256(self, key):
        """返回对象内容摘要。"""
        return hashlib.sha256(self._sink[str(key)]).hexdigest()

    def compose(self, destination_key, sources, *, content_type='application/octet-stream'):
        """按顺序拼接源对象。"""
        _ = content_type
        payload = b''.join(self._sink[str(source['key'])] for source in sources)
        self._sink[str(destination_key)] = payload
        return True

    def delete(self, key):
        """删除对象。"""
        self._sink.pop(str(key), None)
        return True


class _StubContext:
    """仅暴露 object_storage 的插件上下文替身。"""

    def __init__(self, sink: dict[str, bytes]) -> None:
        """构造内存对象存储句柄。"""
        self.object_storage = _StubObjectStorage(sink)


class _ImportPlugin:
    """提供出站请求与并行传输替身的插件对象。"""

    def __init__(self, *, files: list[dict[str, object]], tree_payload) -> None:
        """预置远端文件与清单载荷。"""
        self._files = files
        self._tree_payload = tree_payload
        # 供测试存储记录写入对象；键为真实对象键。
        self.objects: dict[str, bytes] = {}
        self.ctx = _StubContext(self.objects)
        self.transfer_calls: list[dict[str, object]] = []
        self.enqueued: list[dict[str, object]] = []

    def host_authenticated_http_request(self, **kwargs):
        """返回远端清单。"""
        return _HttpResponse(self._tree_payload)

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None, *, delay_seconds=0):
        """记录入队任务，供测试手动驱动 Worker。"""
        self.enqueued.append({
            'queue': queue,
            'task_type': task_type,
            'payload': payload,
            'idempotency_key': idempotency_key,
        })
        return {'id': f'task-{len(self.enqueued)}', 'task_type': task_type}

    def host_transfer_download(self, *, egress, sources, concurrency, segment_bytes,
                               max_retries, resume, deadline_seconds):
        """模拟宿主并行下载并回填摘要。"""
        self.transfer_calls.append({
            'egress': egress,
            'sources': sources,
            'concurrency': concurrency,
            'segment_bytes': segment_bytes,
            'max_retries': max_retries,
            'resume': resume,
            'deadline_seconds': deadline_seconds,
        })
        outcomes = []
        for spec in sources:
            payload = next(
                item for item in self._files if item['path'] in spec['destination_key']
            )
            digest = hashlib.sha256(payload['content']).hexdigest()
            # 真实传输会把内容写到目标对象键；桩必须照做，否则后续的
            # CAS 落盘读到的是不存在的对象。
            self.objects[str(spec['destination_key'])] = bytes(payload['content'])
            outcomes.append({
                'destination_key': spec['destination_key'],
                'state': 'completed',
                'size_bytes': len(payload['content']),
                'sha256': digest,
                'attempts': 1,
                'error': '',
            })
        return {
            'outcomes': outcomes,
            'bytes_written': sum(len(item['content']) for item in self._files),
            'failed_count': 0,
        }


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定声明式插件运行时。

    Args:
        monkeypatch: pytest 补丁助手。

    Returns:
        已绑定的测试插件。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(plugin, 'get_setting', lambda key, default=None: default, raising=False)
    monkeypatch.setattr(dataset_service, '_get_plugin', lambda: plugin, raising=False)
    return plugin


@pytest.fixture
def project():
    """创建含成员的真实项目。

    Returns:
        项目记录。
    """
    return F.make_project(owner_user_id=7)


def _actor(user_id: int = 7) -> ActorContext:
    """构造普通成员身份。

    Args:
        user_id: 用户 ID。

    Returns:
        非超管用户身份。
    """
    return ActorContext(user_id=user_id, username='tester', is_superuser=False)


def _wire_plugin(monkeypatch, *, files, provider='hf'):
    """把替身插件注入服务。

    Args:
        monkeypatch: pytest 补丁助手。
        files: 远端文件内容列表。
        provider: 提供方标识。

    Returns:
        替身插件。
    """
    if provider == 'hf':
        tree_payload = [
            {'type': 'file', 'path': item['path'], 'size': len(item['content'])}
            for item in files
        ]
    else:
        tree_payload = {'Data': [
            {'Path': item['path'], 'Size': len(item['content']), 'Type': 'blob'}
            for item in files
        ]}
    from backend import _get_plugin  # noqa: F401 - 确保插件上下文已绑定

    stub = _ImportPlugin(files=files, tree_payload=tree_payload)
    monkeypatch.setattr(dataset_import, '_plugin', lambda: stub)
    return stub


def _start_and_run(stub, *, project_id, provider='hf', repo_id, revision='main',
                   dataset_name, version_label=''):
    """建作业后立即驱动一次 Worker，等价于线上「入队 + 立刻出队执行」。

    HTTP 侧只入队，下载在 Worker 内执行；测试需要完整结果时两者连起来跑。

    Args:
        stub: 替身插件。
        project_id: 项目 ID。
        provider: 提供方标识。
        repo_id: 远端仓库标识。
        revision: 远端修订。
        dataset_name: 数据集名称。
        version_label: 版本显示标签。

    Returns:
        Worker 执行结果。
    """
    dataset_import.start_import(
        _actor(), project_id=str(project_id), provider=provider,
        repo_id=repo_id, revision=revision, dataset_name=dataset_name,
        version_label=version_label,
    )
    task = stub.enqueued[-1]['payload']
    return dataset_import.run_import_job(stub, task)


def test_import_creates_dataset_and_version(monkeypatch, project):
    """导入必须创建数据集与首个版本，并写回文件清单。"""
    files = [
        {'path': 'data/train.csv', 'content': b'x,y\n1,2\n'},
        {'path': 'README.md', 'content': b'# demo\n'},
    ]
    stub = _wire_plugin(monkeypatch, files=files)

    result = _start_and_run(
        stub, project_id=project.id, repo_id='org/demo', dataset_name='imported',
    )

    assert result['files'] == 2
    assert result['dataset_id']
    assert result['version_id']
    assert stub.transfer_calls[0]['concurrency'] == 8
    assert stub.transfer_calls[0]['resume'] is True
    assert stub.transfer_calls[0]['egress'] == 'huggingface_hub'
    job = result['job']
    assert job['state'] == 'completed'
    assert job['processed_files'] == 2

    # 训练下发按 CAS 摘要取对象，因此每个导入文件都必须在 cas/<前两位>/<摘要>
    # 下真实存在且内容一致；只写清单不落 CAS 会让数据集能列出却拉不到文件。
    for item in files:
        digest = hashlib.sha256(item['content']).hexdigest()
        cas_key = f'cas/{digest[:2]}/{digest}'
        assert cas_key in stub.objects, f'缺少 CAS 对象: {cas_key}'
        assert stub.objects[cas_key] == item['content']

    # 中转对象必须清理：内容已进 CAS，留着会让每个导入数据集长期多占一份体积。
    leftovers = [key for key in stub.objects if key.startswith('imports/')]
    assert leftovers == [], f'导入中转对象未清理: {leftovers}'

def test_start_import_returns_queued_without_downloading(monkeypatch, project):
    """HTTP 侧只建作业并入队，不在请求内下载。

    真实数据集下载要数十秒到数分钟，同步执行必然撞插件调用超时并把作业
    留在 running，因此 HTTP 必须立即返回 queued。
    """
    files = [{'path': 'a.csv', 'content': b'1,2\n'}]
    stub = _wire_plugin(monkeypatch, files=files)

    result = dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='main', dataset_name='queued-only',
    )

    assert result['queued'] is True
    assert result['state'] == 'queued'
    assert stub.transfer_calls == [], 'HTTP 侧不得发起下载'
    assert stub.enqueued and stub.enqueued[0]['payload']['dataset_name'] == 'queued-only'


def test_enqueue_failure_is_visible_and_the_job_can_be_retried(monkeypatch, project):
    """验证入队失败可见为 failed 状态，恢复后可重试同一作业。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    enqueue = stub.host_enqueue_task

    def unavailable(*args, **kwargs):
        """注入队列不可用。"""
        raise RuntimeError('queue unavailable')

    request = dict(project_id=str(project.id), provider='hf', repo_id='org/demo', dataset_name='retry-enqueue')
    stub.host_enqueue_task = unavailable
    with pytest.raises(UpstreamUnavailable, match='投递失败'):
        dataset_import.start_import(_actor(), **request)
    failed = dataset_import.list_imports(_actor(), project_id=str(project.id))['list'][0]
    assert failed['state'] == 'failed'
    stub.host_enqueue_task = enqueue
    retried = dataset_import.start_import(_actor(), **request)
    assert retried['job']['id'] == failed['id']
    assert retried['state'] == 'queued'


def test_worker_preflight_failure_is_terminal_and_an_old_delivery_cannot_retry(monkeypatch, project):
    """验证 worker 预检失败为终态，旧载荷重试被跳过且新载荷正常执行。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    request = dict(project_id=str(project.id), provider='hf', repo_id='org/demo', dataset_name='retry-preflight')
    queued = dataset_import.start_import(_actor(), **request)
    first = stub.enqueued[-1]['payload']

    def unavailable(**kwargs):
        """注入远端清单不可用。"""
        raise UpstreamUnavailable('remote listing unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(stub, 'host_authenticated_http_request', unavailable)
        with pytest.raises(UpstreamUnavailable):
            dataset_import.run_import_job(stub, first)
    assert dataset_import._job(queued['job']['id'])['state'] == 'failed'
    dataset_import.start_import(_actor(), **request)
    second = stub.enqueued[-1]['payload']
    assert dataset_import.run_import_job(stub, first)['state'] == 'skipped'
    assert stub.transfer_calls == []
    assert dataset_import.run_import_job(stub, second)['job']['state'] == 'completed'
    assert dataset_import.run_import_job(stub, second)['state'] == 'skipped'


def test_cancel_during_manifest_write_prevents_version_commit(monkeypatch, project):
    """验证清单写入期间到达的取消阻止版本提交且不残留空容器。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    from src.apps.plugin.core.database import PluginModelRegistry

    service = dataset_import.dataset_service
    write_manifest = service._write_directory_manifest
    queued = dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf', repo_id='org/demo', dataset_name='cancel-before-commit',
    )
    job_id = queued['job']['id']

    def write_and_cancel(*args, **kwargs):
        """写完清单后注入取消再返回。"""
        manifest = write_manifest(*args, **kwargs)
        dataset_import.cancel_import(_actor(), project_id=str(project.id), job_id=job_id)
        return manifest

    monkeypatch.setattr(service, '_write_directory_manifest', write_and_cancel)
    with pytest.raises(dataset_import.ImportCancelled):
        dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert dataset_import._job(job_id)['state'] == 'cancelled'
    assert PluginModelRegistry.get('training-core', 'DatasetVersion').objects.count() == 0
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 0

def test_import_passes_size_and_digest_hints(monkeypatch, project):
    """传给宿主传输端口的来源必须带大小提示，便于调度与校验。"""
    files = [{'path': 'a.csv', 'content': b'1,2\n'}]
    stub = _wire_plugin(monkeypatch, files=files)

    _start_and_run(
        stub, project_id=project.id, repo_id='org/demo', dataset_name='hinted',
    )

    source = stub.transfer_calls[0]['sources'][0]
    assert source['size_bytes'] == len(files[0]['content'])
    assert source['destination_key'].startswith('imports/')


def test_import_modelscope_uses_modelscope_egress(monkeypatch, project):
    """ModelScope 导入必须使用对应出口。"""
    files = [{'path': 'a.csv', 'content': b'1\n'}]
    stub = _wire_plugin(monkeypatch, files=files, provider='modelscope')

    _start_and_run(
        stub, project_id=project.id, provider='modelscope',
        repo_id='org/demo', revision='master', dataset_name='ms-demo',
    )

    assert stub.transfer_calls[0]['egress'] == 'modelscope_hub'


def test_import_rejects_non_member(monkeypatch, project):
    """非项目成员不得导入。"""
    _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    with pytest.raises(Exception):
        dataset_import.start_import(
            _actor(user_id=99), project_id=str(project.id), provider='hf',
            repo_id='org/demo', revision='main', dataset_name='nope',
        )


def test_import_rejects_unknown_provider(monkeypatch, project):
    """未知提供方必须拒绝。"""
    _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    with pytest.raises(ValidationError):
        dataset_import.start_import(
            _actor(), project_id=str(project.id), provider='kaggle',
            repo_id='org/demo', revision='main', dataset_name='nope',
        )


def test_import_rejects_duplicate_dataset_name(monkeypatch, project):
    """同名数据集必须拒绝，避免覆盖既有内容。

    同名同源重试属于幂等路径（复用作业行）；不同修订仍撞名则说明是两个
    不同来源抢同一数据集名，必须拒绝。
    """
    files = [{'path': 'a.csv', 'content': b'1'}]
    stub = _wire_plugin(monkeypatch, files=files)
    _start_and_run(
        stub, project_id=project.id, repo_id='org/demo', dataset_name='dup',
    )
    with pytest.raises(ValidationError):
        _start_and_run(
            stub, project_id=project.id, repo_id='org/other',
            revision='v2', dataset_name='dup',
        )


def test_import_marks_job_failed_when_download_fails(monkeypatch, project):
    """下载失败必须把作业标记为失败并保留原因。"""
    files = [{'path': 'a.csv', 'content': b'1'}]
    stub = _wire_plugin(monkeypatch, files=files)
    stub.host_transfer_download = lambda **kwargs: {
        'outcomes': [{
            'destination_key': kwargs['sources'][0]['destination_key'],
            'state': 'failed', 'size_bytes': 0, 'sha256': '',
            'attempts': 3, 'error': 'transfer_http_error',
        }],
        'bytes_written': 0,
        'failed_count': 1,
    }

    with pytest.raises(Exception):
        _start_and_run(
            stub, project_id=project.id, repo_id='org/demo', dataset_name='failing',
        )

    from src.apps.plugin.core.database import PluginModelRegistry

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.state == 'failed'
    assert job.error_message
    # 失败导入不得在列表里留下没有版本的空数据集。
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 0


def test_import_records_resolved_commit(monkeypatch, project):
    """作业必须记录解析出的提交 SHA，便于按提交复现。"""
    files = [{'path': 'a.csv', 'content': b'1'}]
    commit = 'e' * 40

    def _route(**kwargs):
        """按 URL 路由：修订解析返回提交 SHA，其余返回文件清单。"""
        if '/revision/' in str(kwargs.get('url')):
            return _HttpResponse({'sha': commit})
        return _HttpResponse([
            {'type': 'file', 'path': 'a.csv', 'size': len(files[0]['content'])},
        ])

    stub = _ImportPlugin(files=files, tree_payload=None)
    stub.host_authenticated_http_request = _route
    monkeypatch.setattr(dataset_import, '_plugin', lambda: stub)

    _start_and_run(
        stub, project_id=project.id, repo_id='org/demo', dataset_name='committed',
    )

    from src.apps.plugin.core.database import PluginModelRegistry

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.resolved_revision == commit


def test_list_imports_returns_jobs(monkeypatch, project):
    """导入作业列表必须返回该项目的作业。"""
    files = [{'path': 'a.csv', 'content': b'1'}]
    _wire_plugin(monkeypatch, files=files)
    dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='main', dataset_name='listed',
    )

    listed = dataset_import.list_imports(_actor(), project_id=str(project.id))

    assert len(listed['list']) == 1
    assert listed['list'][0]['provider'] == 'hf'


def test_reimport_same_source_reuses_job_row(monkeypatch, project):
    """验证同源重复导入复用同一作业行，不产生重复记录。"""
    files = [{'path': 'a.csv', 'content': b'1'}]
    _wire_plugin(monkeypatch, files=files)
    from src.apps.plugin.core.database import PluginModelRegistry

    for _ in range(2):
        dataset_import.start_import(
            _actor(), project_id=str(project.id), provider='hf',
            repo_id='org/demo', revision='main', dataset_name='retry',
        )

    assert PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.count() == 1


def test_same_source_different_names_create_independent_jobs(monkeypatch, project):
    """验证同源不同数据集名创建独立作业并各自入队。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    first = dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='main', dataset_name='first',
    )
    second = dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='main', dataset_name='second', version_label='validated',
    )
    assert first['job']['id'] != second['job']['id']
    assert [task['payload']['dataset_name'] for task in stub.enqueued] == ['first', 'second']
    result = dataset_import.run_import_job(stub, stub.enqueued[1]['payload'])
    assert result['version'] == 'validated'


def test_same_dataset_accepts_new_revision_from_its_source(monkeypatch, project):
    """验证同数据集新修订创建新作业并生成新版本。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    initial = _start_and_run(
        stub, project_id=project.id, repo_id='org/demo', revision='main', dataset_name='versions',
    )
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'2'}])
    next_job = dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='v2', dataset_name='versions', version_label='reviewed',
    )
    latest = dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert latest['dataset_id'] == initial['dataset_id']
    assert latest['version'] == 'reviewed'
    assert next_job['job']['id'] != initial['job']['id']


def test_import_rejects_when_storage_quota_exceeded(monkeypatch, project):
    """导入必须与上传路径一样校验存储配额。

    没有配额校验时用户可以绕过项目/用户可用空间限制导入任意体积，
    与手工上传的准入规则不一致。
    """
    from backend.exceptions import ValidationError

    files = [{'path': 'big.bin', 'content': b'x' * 2048}]
    _wire_plugin(monkeypatch, files=files)
    monkeypatch.setattr(
        dataset_import.dataset_service, '_assert_storage_quota',
        lambda *a, **kw: (_ for _ in ()).throw(ValidationError('超出项目可用空间')),
    )

    with pytest.raises(ValidationError):
        dataset_import.start_import(
            _actor(), project_id=str(project.id), provider='hf',
            repo_id='org/big', revision='main', dataset_name='quota-big',
        )


def test_import_reports_progress_before_completion(monkeypatch, project):
    """下载过程中必须写回真实进度，而不是结束时一次性从 0 跳到 N。"""
    files = [
        {'path': f'f{index}.bin', 'content': f'data-{index}'.encode() * 8}
        for index in range(12)
    ]
    stub = _wire_plugin(monkeypatch, files=files)
    seen: list[int] = []
    original = dataset_import._update_job

    def _spy(job_id, version, values, **kwargs):
        """记录 processed_files 写入轨迹并透传原实现。"""
        if 'processed_files' in values:
            seen.append(int(values['processed_files'] or 0))
        return original(job_id, version, values, **kwargs)

    monkeypatch.setattr(dataset_import, '_update_job', _spy)
    _start_and_run(stub, project_id=project.id, repo_id='org/progress', dataset_name='progress')

    intermediate = [value for value in seen if 0 < value < len(files)]
    assert intermediate, f'没有中间进度，只看到 {seen}'


def test_import_failure_lists_each_failed_file(monkeypatch, project):
    """失败时必须列出具体文件名与原因，而不只是总数。

    这里按异常消息断言而非异常类型：插件沙箱会重载 ``backend.exceptions``，
    同一异常类在测试与实现里的类对象可能不同一，按类型匹配会假失败。
    """
    files = [{'path': 'ok.csv', 'content': b'1'}, {'path': 'bad.csv', 'content': b'2'}]
    stub = _wire_plugin(monkeypatch, files=files)

    def _fail(**kwargs):
        """模拟部分文件下载失败并返回逐文件结果。"""
        outcomes = [
            {'destination_key': spec['destination_key'], 'state': 'completed',
             'size_bytes': 1, 'sha256': 'a' * 64, 'attempts': 1, 'error': ''}
            if spec['destination_key'].endswith('ok.csv')
            else {'destination_key': spec['destination_key'], 'state': 'failed',
                  'size_bytes': 0, 'sha256': '', 'attempts': 3, 'error': 'HTTP 404'}
            for spec in kwargs['sources']
        ]
        for spec in kwargs['sources']:
            stub.objects[str(spec['destination_key'])] = b''
        return {'outcomes': outcomes, 'failed_count': 1}

    stub.host_transfer_download = _fail

    with pytest.raises(Exception) as excinfo:
        _start_and_run(stub, project_id=project.id, repo_id='org/fail', dataset_name='fail-detail')

    message = str(excinfo.value)
    assert 'bad.csv' in message, message
    assert 'HTTP 404' in message, message


def test_import_modelscope_blank_revision_uses_provider_default(monkeypatch, project):
    """ModelScope 空修订必须按 provider 默认分支 master 归一，不得硬编码回退 main。"""
    files = [{'path': 'a.csv', 'content': b'1\n'}]
    stub = _wire_plugin(monkeypatch, files=files, provider='modelscope')

    dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='modelscope',
        repo_id='org/demo', revision='', dataset_name='ms-blank',
    )

    from src.apps.plugin.core.database import PluginModelRegistry

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.revision == 'master'
    # Worker 载荷必须携带归一后的修订：worker 按它重新取清单，回退 main 会在
    # ModelScope 上 404，作业永远失败。
    assert stub.enqueued[-1]['payload']['revision'] == 'master'


def test_import_hf_blank_revision_uses_provider_default(monkeypatch, project):
    """HuggingFace 空修订按 provider 默认分支 main 归一（与既有行为一致）。"""
    files = [{'path': 'a.csv', 'content': b'1\n'}]
    stub = _wire_plugin(monkeypatch, files=files)

    dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='', dataset_name='hf-blank',
    )

    from src.apps.plugin.core.database import PluginModelRegistry

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.revision == 'main'
    assert stub.enqueued[-1]['payload']['revision'] == 'main'


def test_worker_skips_cancelled_job_before_starting(monkeypatch, project):
    """排队期间被取消的作业，worker 出队后不得做任何工作。

    取消在入队后、出队前到达时，若 worker 仍发起远端清单请求、建容器、
    下载，用户取消后系统还会继续占用带宽与存储。正确行为是立即按已取消
    收敛，不产生任何副作用。
    """
    files = [{'path': 'a.csv', 'content': b'1'}]
    stub = _wire_plugin(monkeypatch, files=files)
    dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf',
        repo_id='org/demo', revision='main', dataset_name='pre-cancelled',
    )
    task = stub.enqueued[-1]['payload']
    dataset_import.cancel_import(
        _actor(), project_id=str(project.id), job_id=str(task['job_id']),
    )

    with pytest.raises(Exception):
        dataset_import.run_import_job(stub, task)

    from src.apps.plugin.core.database import PluginModelRegistry

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.state == 'cancelled'
    # 没有任何传输调用、没有容器残留。
    assert stub.transfer_calls == []
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 0


def test_worker_marks_job_running_when_starting(monkeypatch, project):
    """worker 出队执行必须把作业标为 running，列表才能显示「下载中」。

    不标 running 时卡片在整个下载期间恒为「排队中 · 0/N 个文件 · 0%」，
    用户无法区分排队与执行，也会误判取消入口不可用。
    """
    files = [{'path': 'a.csv', 'content': b'1'}]
    stub = _wire_plugin(monkeypatch, files=files)
    from src.apps.plugin.core.database import PluginModelRegistry

    states: list[str] = []
    default_transfer = stub.host_transfer_download

    def _record_state(**kwargs):
        """记录下载开始前的作业状态后透传原传输。"""
        job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
        states.append(str(job.state))
        return default_transfer(**kwargs)

    stub.host_transfer_download = _record_state

    _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='running-mark')

    # 下载开始那一刻作业必须已是 running。
    assert states == ['running']
    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.state == 'completed'


def test_cancel_during_download_keeps_cancelled_terminal(monkeypatch, project):
    """批下载期间到达的取消：随后该批失败，终态仍必须是 cancelled。

    取消后下载失败若把作业覆盖为 failed，任务列表会从「已取消」翻回
    「失败」，用户会认为取消没生效；失败明细已在 worker 日志，作业终态
    应尊重用户意图。同时本次新建的空容器必须清理。
    """
    files = [
        {'path': 'a.csv', 'content': b'1'},
        {'path': 'b.csv', 'content': b'2'},
    ]
    stub = _wire_plugin(monkeypatch, files=files)
    from src.apps.plugin.core.database import PluginModelRegistry

    def _cancel_then_fail(**kwargs):
        """先注入取消再让本批传输失败。"""
        job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
        dataset_import.cancel_import(
            _actor(), project_id=str(project.id), job_id=str(job.id),
        )
        return {
            'outcomes': [{
                'destination_key': kwargs['sources'][0]['destination_key'],
                'state': 'failed', 'size_bytes': 0, 'sha256': '',
                'attempts': 3, 'error': 'transfer_http_error',
            }],
            'bytes_written': 0,
            'failed_count': 1,
        }

    stub.host_transfer_download = _cancel_then_fail

    with pytest.raises(Exception):
        _start_and_run(stub, project_id=project.id, repo_id='org/demo',
                       dataset_name='cancelled-during')

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.state == 'cancelled'
    assert job.error_message == '已取消'
    # 空容器已清理。
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 0


def test_cancel_after_successful_download_does_not_commit(monkeypatch, project):
    """最后一批下载期间到达的取消：即使下载成功也不得提交版本。

    批间检查只发生在批次开始前，取消落在批次执行窗口内时，下载全部
    成功后若继续落 CAS / 提交版本，用户已取消的导入仍会生成数据集。
    正确行为是丢弃中转对象、删除空容器，终态记为 cancelled。
    """
    files = [{'path': 'a.csv', 'content': b'1'}]
    stub = _wire_plugin(monkeypatch, files=files)
    from src.apps.plugin.core.database import PluginModelRegistry

    default_transfer = stub.host_transfer_download

    def _cancel_after_download(**kwargs):
        """注入取消后仍让本批传输成功。"""
        job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
        dataset_import.cancel_import(
            _actor(), project_id=str(project.id), job_id=str(job.id),
        )
        return default_transfer(**kwargs)

    stub.host_transfer_download = _cancel_after_download

    with pytest.raises(Exception):
        _start_and_run(stub, project_id=project.id, repo_id='org/demo',
                       dataset_name='cancelled-late')

    job = PluginModelRegistry.get('training-core', 'DatasetImportJob').objects.first()
    assert job.state == 'cancelled'
    # 版本未提交、容器已删、中转对象已清理。
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 0
    assert PluginModelRegistry.get('training-core', 'DatasetVersion').objects.count() == 0
    assert stub.objects == {}


def test_import_target_persists_across_reload_and_resubmit(monkeypatch, project):
    """验证数据集名与版本标签跨取消和重提持久保留。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    dataset_import.start_import(
        _actor(), project_id=str(project.id), provider='hf', repo_id='org/remote',
        revision='main', dataset_name='local-target', version_label='v-custom',
    )
    job = dataset_import.list_imports(_actor(), project_id=str(project.id))['list'][0]
    assert (job['dataset_name'], job['version_label']) == ('local-target', 'v-custom')
    dataset_import.cancel_import(_actor(), project_id=str(project.id), job_id=job['id'])
    dataset_import.resubmit_import(_actor(), project_id=str(project.id), job_id=job['id'])
    assert stub.enqueued[-1]['payload']['dataset_name'] == 'local-target'
    assert stub.enqueued[-1]['payload']['version_label'] == 'v-custom'


def test_cancel_before_dismiss_and_preserve_failed_result(monkeypatch, project):
    """验证运行中作业不可关闭；取消后可关闭且保留失败信息与可重提。"""
    Conflict = dataset_import.Conflict
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    dataset_import.start_import(_actor(), project_id=str(project.id), provider='hf',
                                repo_id='org/demo', dataset_name='close-test', version_label='v2')
    job = dataset_import.list_imports(_actor(), project_id=str(project.id))['list'][0]
    with pytest.raises(Conflict):
        dataset_import.dismiss_import(_actor(), project_id=str(project.id), job_id=job['id'])
    with pytest.raises(Conflict):
        dataset_import.assert_import_modifiable(_actor(), project_id=str(project.id), job_id=job['id'])
    cancelled = dataset_import.cancel_import(_actor(), project_id=str(project.id), job_id=job['id'])
    assert cancelled['state'] == 'cancelled'
    dataset_import.assert_import_modifiable(_actor(), project_id=str(project.id), job_id=job['id'])
    dismissed = dataset_import.dismiss_import(_actor(), project_id=str(project.id), job_id=job['id'])
    assert dismissed['dismissed'] and dismissed['dataset_name'] == 'close-test' and dismissed['version_label'] == 'v2'
    again = dataset_import.resubmit_import(_actor(), project_id=str(project.id), job_id=job['id'])
    assert again['state'] == 'queued' and not again['dismissed']
    from src.apps.plugin.core.database import PluginModelRegistry
    model = PluginModelRegistry.get('training-core', 'DatasetImportJob')
    model.objects.filter(id=job['id']).update(state='failed', error_message='original failure')
    with pytest.raises(Conflict):
        dataset_import.dismiss_import(_actor(), project_id=str(project.id), job_id=job['id'])
    closed = dataset_import.cancel_import(_actor(), project_id=str(project.id), job_id=job['id'])
    assert closed['state'] == 'failed' and closed['card_cancelled'] and closed['error_message'] == 'original failure'
    assert dataset_import.dismiss_import(_actor(), project_id=str(project.id), job_id=job['id'])['dismissed']


def test_modify_import_keeps_original_until_new_job_is_accepted(monkeypatch, project):
    """验证修改导入先创建替代作业并标记原作业被替代，重复修改幂等。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'1'}])
    actor = _actor()
    pid = str(project.id)
    dataset_import.start_import(actor, project_id=pid, provider='hf', repo_id='org/demo', dataset_name='old', version_label='v1')
    original = dataset_import.list_imports(actor, project_id=pid)['list'][0]
    dataset_import.cancel_import(actor, project_id=pid, job_id=original['id'])
    with pytest.raises(dataset_import.ValidationError):
        dataset_import.modify_import(actor, project_id=pid, job_id=original['id'], provider='modelscope', repo_id='org/demo', dataset_name='new', version_label='v2')
    assert not dataset_import.list_imports(actor, project_id=pid)['list'][0]['superseded_by_id']
    result = dataset_import.modify_import(actor, project_id=pid, job_id=original['id'], provider='hf', repo_id='org/demo', dataset_name='new', version_label='v2')
    new_id = result['job']['id']
    rows = {row['id']: row for row in dataset_import.list_imports(actor, project_id=pid)['list']}
    assert rows[original['id']]['superseded_by_id'] == new_id
    assert rows[original['id']]['state'] == 'cancelled' and not rows[original['id']]['dismissed']
    assert rows[new_id]['dataset_name'] == 'new'
    result2 = dataset_import.modify_import(actor, project_id=pid, job_id=original['id'], provider='hf', repo_id='org/demo', dataset_name='new', version_label='v2')
    assert (result2.get('job') or result2)['id'] == new_id


def test_verified_source_update_adds_version_to_target_branch(monkeypatch, project):
    """验证已验证来源的更新在目标分支追加版本且无关仓库被拒绝。"""
    from src.apps.plugin.core.database import PluginModelRegistry

    actor = _actor()
    pid = str(project.id)
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'first'}])
    first = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='linked')
    dataset_id, version_id = first['dataset_id'], first['version_id']
    source = dataset_import.get_import_source(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id)
    assert source['provider'] == 'hf' and source['source_url'] == 'https://huggingface.co/datasets/org/demo'
    assert source['run_id'] == first['job']['id']
    assert first['job']['dataset_version_id'] == version_id
    branch = dataset_import.dataset_service.create_branch(actor, dataset_id, 'main', parent_version_id=version_id)

    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'changed'}])
    with pytest.raises(dataset_import.ValidationError):
        dataset_import.update_import(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id,
                                     branch_id=branch['id'], provider='hf', repo_id='org/unrelated')
    update = dataset_import.update_import(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id,
                                         branch_id=branch['id'], provider='hf', repo_id='org/demo',
                                         revision='main', version_label='updated')
    assert update['job']['target_dataset_id'] == dataset_id
    assert update['job']['target_branch_id'] == branch['id']
    latest = dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert latest['dataset_id'] == dataset_id and latest['version_id'] != version_id
    version_model = PluginModelRegistry.get('training-core', 'DatasetVersion')
    new_version = version_model.objects.get(pk=latest['version_id'])
    assert str(new_version.branch_id) == branch['id']
    assert str(new_version.parent_version_id) == version_id
    assert version_model.objects.filter(dataset_id=dataset_id).count() == 2
    assert PluginModelRegistry.get('training-core', 'Dataset').objects.count() == 1
    old_source = dataset_import.get_import_source(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id)
    assert old_source['run_id'] == first['job']['id']
    assert old_source['can_update'] is False

    unchanged = dataset_import.update_import(actor, project_id=pid, dataset_id=dataset_id, version_id=latest['version_id'],
                                            branch_id=branch['id'], provider='hf', repo_id='org/demo',
                                            version_label='different-label')
    repeated = dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert repeated['result_status'] == 'no_change'
    assert repeated['job']['dataset_version_id'] == ''
    assert version_model.objects.filter(dataset_id=dataset_id).count() == 2


def test_unrelated_manual_version_cannot_impersonate_import(monkeypatch, project):
    """验证无关手工版本不得冒充导入来源。"""
    from src.apps.plugin.core.database import PluginModelRegistry
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'first'}])
    first = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='linked')
    original = PluginModelRegistry.get('training-core', 'DatasetVersion').objects.get(pk=first['version_id'])
    manual = dataset_import.dataset_service.create_dataset_version(
        _actor(), dataset_id=first['dataset_id'], version='fake-origin',
        content_hash='8'*64, source_uri=original.source_uri,
    )
    assert dataset_import.get_import_source(_actor(), project_id=str(project.id), dataset_id=first['dataset_id'], version_id=str(manual.id)) is None


def test_legacy_origin_requires_manifest_session_and_completed_job(monkeypatch, project):
    """验证历史来源识别要求清单会话与已完成作业。"""
    from src.apps.plugin.core.database import PluginModelRegistry

    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'legacy'}])
    first = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='legacy')
    job_model = PluginModelRegistry.get('training-core', 'DatasetImportJob')
    job_model.objects.filter(pk=first['job']['id']).update(dataset_version_id=None, result_status='')
    monkeypatch.setattr(stub.ctx.object_storage, 'read', lambda key, max_bytes: stub.objects[key], raising=False)
    source = dataset_import.get_import_source(_actor(), project_id=str(project.id),
                                              dataset_id=first['dataset_id'], version_id=first['version_id'])
    assert source['run_id'] == first['job']['id']
    job_model.objects.filter(pk=first['job']['id']).update(state='failed')
    assert dataset_import.get_import_source(_actor(), project_id=str(project.id),
                                           dataset_id=first['dataset_id'], version_id=first['version_id']) is None


def test_modelscope_explicit_update_preserves_target(monkeypatch, project):
    """验证 ModelScope 显式更新保留目标数据集并在无变化时不建版本。"""
    pid = str(project.id)
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'old'}], provider='modelscope')
    first = _start_and_run(stub, project_id=project.id, provider='modelscope', repo_id='org/demo',
                           revision='master', dataset_name='modelscope-linked')
    source = dataset_import.get_import_source(_actor(), project_id=pid,
                                              dataset_id=first['dataset_id'], version_id=first['version_id'])
    assert source['source_url'] == 'https://www.modelscope.cn/datasets/org/demo'
    from src.apps.plugin.core.database import PluginModelRegistry
    branch_model = PluginModelRegistry.get('training-core', 'DatasetBranch')
    version_model = PluginModelRegistry.get('training-core', 'DatasetVersion')
    assert branch_model.objects.filter(dataset_id=first['dataset_id']).count() == 0
    dataset_import.update_import(_actor(), project_id=pid, dataset_id=first['dataset_id'],
                                 version_id=first['version_id'], branch_id='', provider='modelscope',
                                 repo_id='org/demo', revision='master', version_label='no-change')
    unchanged = dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert unchanged['result_status'] == 'no_change'
    assert branch_model.objects.filter(dataset_id=first['dataset_id']).count() == 0
    assert version_model.objects.filter(dataset_id=first['dataset_id']).count() == 1
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'new'}], provider='modelscope')
    dataset_import.update_import(_actor(), project_id=pid, dataset_id=first['dataset_id'],
                                 version_id=first['version_id'], branch_id='', provider='modelscope',
                                 repo_id='org/demo', revision='master', version_label='v2')
    updated = dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert updated['dataset_id'] == first['dataset_id']
    assert updated['version_id'] != first['version_id']
    assert updated['job']['dataset_version_id'] == updated['version_id']
    branch = PluginModelRegistry.get('training-core', 'DatasetBranch').objects.get(dataset_id=updated['dataset_id'])
    assert branch.name == 'main'
    assert str(branch.parent_version_id) == first['version_id'] and str(branch.head_version_id) == updated['version_id']
    assert updated['job']['target_branch_id'] == str(branch.id)
    assert dataset_import.get_import_source(_actor(), project_id=pid, dataset_id=updated['dataset_id'],
                                            version_id=updated['version_id'])['provider'] == 'modelscope'


def test_unresolved_tag_retains_requested_download_revision(monkeypatch, project):
    """验证未解析标签仍按请求修订下载并记录来源修订。"""
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'tagged'}])
    result = _start_and_run(stub, project_id=project.id, repo_id='org/demo',
                            revision='release-v2', dataset_name='tagged')
    assert '/resolve/release-v2/' in stub.transfer_calls[0]['sources'][0]['url']
    source = dataset_import.get_import_source(_actor(), project_id=str(project.id), dataset_id=result['dataset_id'],
                                              version_id=result['version_id'])
    assert source['revision'] == 'release-v2'
    assert source['resolved_revision'] == 'release-v2'


def test_update_fails_when_target_branch_head_advanced(monkeypatch, project):
    """验证目标分支头前进后排队与执行的更新均被 Conflict 拒绝。"""
    from src.apps.plugin.core.database import PluginModelRegistry

    actor = _actor()
    pid = str(project.id)
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'initial'}])
    first = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='head-test')
    dataset_id, version_id = first['dataset_id'], first['version_id']
    branch = dataset_import.dataset_service.create_branch(actor, dataset_id, 'main', parent_version_id=version_id)
    stub = _wire_plugin(monkeypatch, files=[{'path': 'a.csv', 'content': b'update'}])
    queued = dataset_import.update_import(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id,
                                         branch_id=branch['id'], provider='hf', repo_id='org/demo',
                                         version_label='queued-update')
    advanced = dataset_import.dataset_service.create_dataset_version(
        actor, dataset_id=dataset_id, version='manual-advanced', content_hash='c'*64, branch_id=branch['id'],
    )
    with pytest.raises(dataset_import.Conflict):
        dataset_import.update_import(actor, project_id=pid, dataset_id=dataset_id, version_id=version_id,
                                     branch_id=branch['id'], provider='hf', repo_id='org/demo',
                                     version_label='another')
    with pytest.raises(dataset_import.Conflict):
        dataset_import.run_import_job(stub, stub.enqueued[-1]['payload'])
    assert dataset_import._job(queued['job']['id'])['state'] == 'failed'
    branch_model = PluginModelRegistry.get('training-core', 'DatasetBranch')
    assert str(branch_model.objects.get(pk=branch['id']).head_version_id) == str(advanced.id)
    version_model = PluginModelRegistry.get('training-core', 'DatasetVersion')
    assert version_model.objects.filter(dataset_id=dataset_id).count() == 2


def test_edit_dataset_file_appends_immutable_branch_version(monkeypatch, project):
    """验证编辑数据集文件追加不可变分支版本且各类非法输入全部拒绝。"""
    from src.apps.plugin.core.database import PluginModelRegistry

    original_files = [
        {'path': 'data.yaml', 'content': b'path: old\n'},
        {'path': 'images/frame.png', 'content': b'\x89PNG\x00binary'},
        {'path': 'README.md', 'content': b'keep this\n'},
    ]
    stub = _wire_plugin(monkeypatch, files=original_files)
    first = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='edit-safe')
    models = {name: PluginModelRegistry.get('training-core', name) for name in ('DatasetVersion', 'DatasetBranch', 'DatasetFile', 'DatasetBlobReference')}
    original = models['DatasetVersion'].objects.get(pk=first['version_id'])
    dataset_service._consume_pending_directory_index(first['version_id'], original.manifest_object_key)
    monkeypatch.setattr(dataset_service, '_resolve_storage_plugin', lambda: stub)
    monkeypatch.setattr(stub.ctx.object_storage, 'read', lambda key, max_bytes: stub.objects[key], raising=False)
    dataset_id, old_id = first['dataset_id'], first['version_id']
    original_hashes = dict(models['DatasetFile'].objects.filter(version_id=old_id).values_list('path','blob_hash'))
    assert len(original_hashes) == 3

    edited = edit_dataset_file(_actor(), dataset_id=dataset_id, version_id=old_id, branch_id='',
                               path='data.yaml', content='path: new\n', version='edited')
    assert edited.id != old_id and edited.dataset_id == dataset_id
    assert edited.parent_version_id == old_id
    branch = models['DatasetBranch'].objects.get(dataset_id=dataset_id)
    assert branch.name == 'main'
    assert str(branch.head_version_id) == str(edited.id)
    assert str(branch.parent_version_id) == old_id
    assert models['DatasetVersion'].objects.filter(dataset_id=dataset_id).count() == 2
    new_hashes = dict(models['DatasetFile'].objects.filter(version_id=edited.id).values_list('path','blob_hash'))
    assert set(new_hashes) == set(original_hashes)
    assert new_hashes['images/frame.png'] == original_hashes['images/frame.png']
    assert new_hashes['README.md'] == original_hashes['README.md']
    assert new_hashes['data.yaml'] != original_hashes['data.yaml']
    assert dict(models['DatasetFile'].objects.filter(version_id=old_id).values_list('path','blob_hash')) == original_hashes
    old_hash = original_hashes['data.yaml']
    new_hash = new_hashes['data.yaml']
    assert stub.objects[f'cas/{old_hash[:2]}/{old_hash}'] == b'path: old\n'
    assert stub.objects[f'cas/{new_hash[:2]}/{new_hash}'] == b'path: new\n'
    assert models['DatasetBlobReference'].objects.get(pk=new_hash).ref_count == 1
    assert models['DatasetBlobReference'].objects.get(pk=original_hashes['README.md']).ref_count == 1

    # 过期旧 HEAD、二进制目标、路径穿越、非法 UTF-8/NUL 内容、
    # 跨项目成员与锁定 HEAD 全部拒绝且不改动版本。
    with pytest.raises(dataset_import.Conflict):
        edit_dataset_file(_actor(), dataset_id=dataset_id, version_id=old_id, branch_id=str(branch.id),
                          path='data.yaml', content='stale', version='stale')
    for path, content in [('images/frame.png', 'binary edit'), ('../data.yaml','traversal'),
                          ('data.yaml', 'invalid\x00'), ('data.yaml', 'x' * (1024 * 1024 + 1))]:
        with pytest.raises(dataset_import.ValidationError):
            edit_dataset_file(_actor(), dataset_id=dataset_id, version_id=edited.id, branch_id=str(branch.id),
                              path=path, content=content, version='invalid')
    with pytest.raises(dataset_import.Conflict):
        edit_dataset_file(_actor(), dataset_id=dataset_id, version_id=edited.id, branch_id=str(branch.id),
                          path='data.yaml', content='path: new\n', version='unchanged')
    with pytest.raises(dataset_import.IDORError):
        edit_dataset_file(_actor(user_id=99), dataset_id=dataset_id, version_id=edited.id, branch_id=str(branch.id),
                          path='data.yaml', content='other', version='unauthorized')
    F.add_member(project.id, 98, role='viewer')
    with pytest.raises(dataset_import.IDORError):
        edit_dataset_file(_actor(user_id=98), dataset_id=dataset_id, version_id=edited.id, branch_id=str(branch.id),
                          path='data.yaml', content='viewer edit', version='viewer')
    models['DatasetBranch'].objects.filter(pk=branch.id).update(is_locked=True)
    with pytest.raises(dataset_import.Conflict):
        edit_dataset_file(_actor(), dataset_id=dataset_id, version_id=edited.id, branch_id=str(branch.id),
                          path='data.yaml', content='locked', version='locked')
    assert models['DatasetVersion'].objects.filter(dataset_id=dataset_id).count() == 2
    assert str(models['DatasetBranch'].objects.get(pk=branch.id).head_version_id) == str(edited.id)


def test_text_edit_external_manifest_preserves_other_cas_references(monkeypatch, project):
    """验证外部清单形态下文本编辑保留其他文件的 CAS 引用计数。"""
    from backend.services.external_tree_import import compute_tree_content_hash
    from backend.dtos import ExternalTreeImportEntry
    from src.apps.plugin.core.database import PluginModelRegistry

    stub = _wire_plugin(monkeypatch, files=[{'path':'data.yaml','content':b'a: 1\n'},
                                         {'path':'labels/frame.txt','content':b'label\n'}])
    initial = _start_and_run(stub, project_id=project.id, repo_id='org/demo', dataset_name='external-shape')
    version_model = PluginModelRegistry.get('training-core', 'DatasetVersion')
    original = version_model.objects.get(pk=initial['version_id'])
    dataset_service._consume_pending_directory_index(initial['version_id'], original.manifest_object_key)
    files_model = PluginModelRegistry.get('training-core', 'DatasetFile')
    entries = [ExternalTreeImportEntry(path=row.path, blob_hash=row.blob_hash, size_bytes=row.size_bytes,
                object_key=f'plugin/training-core/cas/{row.blob_hash[:2]}/{row.blob_hash}',
                mime_type=row.mime_type or 'text/plain') for row in files_model.objects.filter(version_id=original.id)]
    content_hash = compute_tree_content_hash(entries)
    manifest_key = f'manifests/external/{content_hash}.json'
    from dataclasses import asdict
    stub.objects[manifest_key] = json.dumps({'format':'tenon.training.external-tree.v1', 'content_hash':content_hash,
        'total_size_bytes':sum(item.size_bytes for item in entries), 'files':[asdict(item) for item in entries]}).encode()
    version_model.objects.filter(pk=original.id).update(content_hash=content_hash, manifest_object_key=manifest_key)
    reference_model = PluginModelRegistry.get('training-core', 'DatasetBlobReference')
    for entry in entries:
        reference_model.objects.create(blob_hash=entry.blob_hash, size_bytes=entry.size_bytes, ref_count=1)
    monkeypatch.setattr(dataset_service, '_resolve_storage_plugin', lambda: stub)
    monkeypatch.setattr(stub.ctx.object_storage, 'read', lambda key, max_bytes: stub.objects[key], raising=False)
    edited = edit_dataset_file(_actor(), dataset_id=initial['dataset_id'], version_id=initial['version_id'],
                               branch_id='', path='data.yaml', content='a: 2\n', version='edited')
    unchanged = next(item for item in entries if item.path == 'labels/frame.txt')
    assert files_model.objects.get(version_id=edited.id, path=unchanged.path).blob_hash == unchanged.blob_hash
    assert reference_model.objects.get(pk=unchanged.blob_hash).ref_count == 2
    assert files_model.objects.filter(version_id=initial['version_id']).count() == 2
    assert files_model.objects.filter(version_id=edited.id).count() == 2
