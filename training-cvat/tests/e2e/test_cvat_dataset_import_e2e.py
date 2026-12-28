"""CVAT 数据集导入的真实端到端测试。

覆盖导入到首批训练的完整链路、取消不产出数据集版本、worker 中断后重放，
以及 S3 故障中止与重试恢复，全程校验对象存储无原始归档泄漏。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field

import pytest
import requests
from minio import Minio

from e2e.fixtures.cvat_seed import CvatSeedClient


pytestmark = [
    pytest.mark.e2e,
    # 与同目录其它 e2e 一致：未声明要跑独立 CVAT 验收栈时按环境门控跳过，
    # 而不是在 setup 阶段 error。声明后仍缺具体变量时由 _required_env 显式 fail。
    pytest.mark.skipif(
        not os.environ.get('CVAT_E2E_PANEL_URL', '').strip(),
        reason='需要独立 CVAT 验收栈（CVAT_E2E_* 环境变量，见本目录 acceptance_stack.py）',
    ),
]

_CONTAINER_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')


@dataclass(frozen=True)
class LiveStack:
    """一轮真实验收栈的访问入口：Panel、CVAT、S3 与作业载荷。"""

    panel_url: str
    panel_token: str = field(repr=False)
    panel_project_id: str
    cvat_url: str
    cvat_panel_url: str
    cvat_username: str
    cvat_password: str = field(repr=False)
    experiment_id: str
    job_payload: dict[str, object]
    s3: Minio
    s3_bucket: str

    def panel(self, method: str, path: str, **kwargs) -> dict[str, object]:
        """携带令牌调用 Panel API，非成功状态直接断言失败。"""
        __tracebackhide__ = True
        response = requests.request(
            method,
            f'{self.panel_url}{path}',
            headers={'Authorization': f'Bearer {self.panel_token}'},
            timeout=60,
            **kwargs,
        )
        if response.status_code >= 400:
            raise AssertionError(f'Panel {method} {path} -> {response.status_code}: {response.text[:500]}')
        payload = response.json()
        if isinstance(payload, dict) and payload.get('status') == 1:
            return payload.get('data') or {}
        if not isinstance(payload, dict):
            raise AssertionError('Panel API 响应不是对象')
        return payload


def _required_env(name: str) -> str:
    """读取必需的 E2E 环境变量，缺失时给出搭建指引并让测试失败。"""
    value = os.getenv(name, '').strip()
    if not value:
        pytest.fail(
            f'缺少真实 E2E 环境变量 {name}；测试不会静默跳过。\n'
            '搭建方式见同目录 docker-compose.yml 头部注释与 acceptance_stack.py：\n'
            '  1) git clone --depth 1 --branch v2.69.0 '
            'https://github.com/cvat-ai/cvat.git /private/tmp/cvat-e2e-v2.69.0\n'
            '  2) python -m training_cvat_acceptance_stack up（在 tests/e2e 下）\n'
            '  3) 按 acceptance_stack 输出的端口/密码导出 CVAT_E2E_* 环境变量'
        )
    return value


def _docker_container(action: str, env_name: str) -> str:
    """校验容器归属本轮验收栈后执行 start/stop 故障注入。"""
    __tracebackhide__ = True
    if action not in {'start', 'stop'}:
        raise AssertionError(f'不支持的容器操作: {action}')
    container = _required_env(env_name)
    if _CONTAINER_NAME_RE.fullmatch(container) is None:
        raise AssertionError(f'{env_name} 不是安全的容器名')
    owner = _required_env('CVAT_E2E_OWNER')
    if re.fullmatch(r'training-platform-[0-9a-f]{12}', owner) is None:
        raise AssertionError('故障注入只允许独立验收栈')
    inspected = subprocess.run(['docker', 'inspect', '--format',
        '{{index .Config.Labels "tenon.training.acceptance"}}', container],
        capture_output=True, text=True, timeout=10, check=True)
    if inspected.stdout.strip() != owner:
        raise AssertionError('拒绝操作不属于本轮验收的容器')
    result = subprocess.run(
        ['docker', action, container],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f'docker {action} {container} 失败: {result.stderr[:300]}')
    return container


def _wait_s3(stack: LiveStack, timeout_seconds: int = 120) -> None:
    """轮询等待 S3 bucket 恢复可用。"""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if stack.s3.bucket_exists(stack.s3_bucket):
                return
        except Exception:
            time.sleep(1)
    raise TimeoutError('S3存储 重启后未恢复')


def _assert_no_raw_archives(object_names: set[str]) -> None:
    """断言对象集合中不含原始归档文件。"""
    assert not any(name.lower().endswith(('.zip', '.tar', '.tar.gz')) for name in object_names)


@pytest.fixture(scope='session')
def live_stack() -> LiveStack:
    """从环境变量装配本轮真实验收栈，缺失变量时显式失败。"""
    s3_endpoint = _required_env('CVAT_E2E_S3_ENDPOINT')
    secure = os.getenv('CVAT_E2E_S3_SECURE', 'false').lower() == 'true'
    try:
        job_payload = json.loads(_required_env('CVAT_E2E_JOB_PAYLOAD_JSON'))
    except json.JSONDecodeError as exc:
        pytest.fail(f'CVAT_E2E_JOB_PAYLOAD_JSON 不是合法 JSON: {exc}')
    if not isinstance(job_payload, dict):
        pytest.fail('CVAT_E2E_JOB_PAYLOAD_JSON 必须是 JSON 对象')
    return LiveStack(
        panel_url=_required_env('CVAT_E2E_PANEL_URL').rstrip('/'),
        panel_token=_required_env('CVAT_E2E_PANEL_TOKEN'),
        panel_project_id=_required_env('CVAT_E2E_PANEL_PROJECT_ID'),
        cvat_url=_required_env('CVAT_E2E_URL').rstrip('/'),
        cvat_panel_url=_required_env('CVAT_E2E_PANEL_VISIBLE_URL').rstrip('/'),
        cvat_username=_required_env('CVAT_E2E_USERNAME'),
        cvat_password=_required_env('CVAT_E2E_PASSWORD'),
        experiment_id=_required_env('CVAT_E2E_EXPERIMENT_ID'),
        job_payload=job_payload,
        s3=Minio(
            s3_endpoint,
            access_key=_required_env('CVAT_E2E_S3_ACCESS_KEY'),
            secret_key=_required_env('CVAT_E2E_S3_SECRET_KEY'),
            secure=secure,
        ),
        s3_bucket=_required_env('CVAT_E2E_S3_BUCKET'),
    )


def _wait_import(stack: LiveStack, run_id: str, timeout_seconds: int = 900) -> dict[str, object]:
    """轮询导入运行直至进入终态。"""
    deadline = time.monotonic() + timeout_seconds
    path = f'/api/plugins/training-cvat/projects/{stack.panel_project_id}/cvat-imports/{run_id}'
    while time.monotonic() < deadline:
        run = stack.panel('GET', path)
        if run.get('status') in {'completed', 'failed', 'cancelled'}:
            return run
        time.sleep(5)
    raise TimeoutError(f'ImportRun {run_id} 未在 {timeout_seconds}s 内结束')


def _create_connection(stack: LiveStack, cvat_token: str) -> dict[str, object]:
    """在项目下创建指向本轮 CVAT 实例的连接。"""
    __tracebackhide__ = True
    return stack.panel(
        'POST',
        f'/api/plugins/training-cvat/projects/{stack.panel_project_id}/connections',
        json={
            'name': f'CVAT E2E {uuid.uuid4().hex[:8]}',
            'base_url': stack.cvat_panel_url,
            'token': cvat_token,
            'organization_slug': '',
            'enabled': True,
        },
    )


def _has_first_batch_evidence(logs: object) -> bool:
    """判断日志中是否出现首批训练证据（first batch 或首个 step 的 box_loss）。"""
    text = json.dumps(logs, ensure_ascii=False).lower()
    if 'first batch' in text:
        return True
    return 'box_loss' in text and re.search(r'(?<!\d)1/1(?!\d)', text) is not None


def _job_logs(stack: LiveStack, job_id: str) -> dict[str, object]:
    """同时读取普通输出与进度条 stderr，避免漏掉真实 batch 证据。"""
    base = f'/api/plugins/training-core/jobs/{job_id}/logs'
    return {
        stream: stack.panel('GET', f'{base}?stream={stream}')
        for stream in ('stdout', 'stderr')
    }


def test_cvat_yolo_snapshot_reaches_first_training_batch(live_stack: LiveStack):
    """验证 CVAT 导入的数据集快照可被真实训练消费并跑到首批。"""
    seeded = CvatSeedClient(
        live_stack.cvat_url,
        live_stack.cvat_username,
        live_stack.cvat_password,
    ).create_detection_task()
    connection = _create_connection(live_stack, seeded.token)
    before_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    created = live_stack.panel(
        'POST',
        f'/api/plugins/training-cvat/projects/{live_stack.panel_project_id}/cvat-imports',
        json={
            'connection_id': connection['id'],
            'source_kind': 'task',
            'source_id': seeded.task_id,
            'template_id': 'ultralytics-yolo-detect',
            'dataset_name': seeded.task_name,
            'version': 'v1',
        },
    )
    completed = _wait_import(live_stack, str(created['id']))
    assert completed['status'] == 'completed', completed
    assert completed['dataset_version_id']
    assert completed['consumption_profile_id']

    after_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    new_objects = after_objects - before_objects
    assert not any(name.lower().endswith(('.zip', '.tar', '.tar.gz')) for name in new_objects)
    tree = live_stack.panel(
        'GET',
        (
            f'/api/plugins/training-core/projects/{live_stack.panel_project_id}'
            f'/datasets/{completed["dataset_id"]}/versions/{completed["dataset_version_id"]}'
            '/tree?recursive=true'
        ),
    )
    blob_hashes = {
        str(item.get('blob_hash') or '')
        for item in tree.get('list', [])
        if item.get('type') == 'file' and item.get('blob_hash')
    }
    assert blob_hashes
    for blob_hash in blob_hashes:
        assert any(name.endswith(f'/cas/{blob_hash[:2]}/{blob_hash}') for name in after_objects)

    payload = dict(live_stack.job_payload)
    payload.setdefault('idempotency_key', f'cvat-e2e-{uuid.uuid4()}')
    payload['dataset_version_ids'] = [completed['dataset_version_id']]
    payload['dataset_consumption_profile_id'] = completed['consumption_profile_id']
    args = payload.get('args')
    assert isinstance(args, list) and all(isinstance(item, str) for item in args)
    data_argument = (
        'data=${SM_WORKSPACE_ROOT}/datasets/'
        f'{completed["dataset_version_id"]}/data.yaml'
    )
    rewritten_args = [data_argument if item.startswith('data=') else item for item in args]
    assert sum(item.startswith('data=') for item in args) == 1
    payload['args'] = rewritten_args
    job = live_stack.panel(
        'POST',
        f'/api/plugins/training-core/experiments/{live_stack.experiment_id}/jobs/submit',
        json=payload,
    )
    job_id = str(job.get('job_id') or job.get('id') or '')
    assert job_id, job
    terminal_states = {'completed', 'failed', 'cancelled', 'timed_out', 'preempted'}
    try:
        deadline = time.monotonic() + 900
        first_batch_seen = False
        while time.monotonic() < deadline:
            logs = _job_logs(live_stack, job_id)
            first_batch_seen = first_batch_seen or _has_first_batch_evidence(logs)
            job_state = live_stack.panel('GET', f'/api/plugins/training-core/jobs/{job_id}')
            if job_state.get('state') in terminal_states:
                assert first_batch_seen, '真实训练任务未产生首批证据'
                assert job_state['state'] == 'completed' and job_state.get('exit_code') == 0
                return
            time.sleep(5)
        raise AssertionError('真实训练任务未在 900s 内记录 first batch')
    finally:
        current = live_stack.panel('GET', f'/api/plugins/training-core/jobs/{job_id}')
        if current.get('state') not in terminal_states:
            live_stack.panel('POST', f'/api/plugins/training-core/jobs/{job_id}/cancel', json={})


def test_cancelled_import_has_no_dataset_version(live_stack: LiveStack):
    """验证导入被取消后不产出数据集版本。"""
    seeded = CvatSeedClient(
        live_stack.cvat_url,
        live_stack.cvat_username,
        live_stack.cvat_password,
    ).create_detection_task()
    connection = _create_connection(live_stack, seeded.token)
    _docker_container('stop', 'CVAT_E2E_WORKER_CONTAINER')
    try:
        created = live_stack.panel(
            'POST',
            f'/api/plugins/training-cvat/projects/{live_stack.panel_project_id}/cvat-imports',
            json={
                'connection_id': connection['id'],
                'source_kind': 'task',
                'source_id': seeded.task_id,
                'template_id': 'ultralytics-yolo-detect',
                'dataset_name': f'cancel-{seeded.task_name}',
                'version': 'v1',
            },
        )
        cancelled = live_stack.panel(
            'POST',
            f"/api/plugins/training-cvat/projects/{live_stack.panel_project_id}/cvat-imports/{created['id']}/cancel",
            json={},
        )
    finally:
        _docker_container('start', 'CVAT_E2E_WORKER_CONTAINER')
    assert cancelled['status'] == 'cancelled'
    assert cancelled.get('dataset_version_id') in (None, '')


def test_worker_outage_replays_queued_import_without_archive_leak(live_stack: LiveStack):
    """验证 worker 中断期间排队的导入可被重放完成，且不遗留原始归档。"""
    seeded = CvatSeedClient(
        live_stack.cvat_url,
        live_stack.cvat_username,
        live_stack.cvat_password,
    ).create_detection_task()
    connection = _create_connection(live_stack, seeded.token)
    before_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    _docker_container('stop', 'CVAT_E2E_WORKER_CONTAINER')
    try:
        created = live_stack.panel(
            'POST',
            f'/api/plugins/training-cvat/projects/{live_stack.panel_project_id}/cvat-imports',
            json={
                'connection_id': connection['id'],
                'source_kind': 'task',
                'source_id': seeded.task_id,
                'template_id': 'ultralytics-yolo-detect',
                'dataset_name': f'worker-recovery-{seeded.task_name}',
                'version': 'v1',
            },
        )
        assert created['status'] == 'queued'
        assert created.get('dataset_version_id') in (None, '')
    finally:
        _docker_container('start', 'CVAT_E2E_WORKER_CONTAINER')

    completed = _wait_import(live_stack, str(created['id']))
    assert completed['status'] == 'completed', completed
    assert completed['dataset_version_id']
    after_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    _assert_no_raw_archives(after_objects - before_objects)


def test_s3_failure_aborts_and_retry_recovers(live_stack: LiveStack):
    """验证 S3 故障时导入中止，恢复后重试可完成且不遗留原始归档。"""
    seeded = CvatSeedClient(
        live_stack.cvat_url,
        live_stack.cvat_username,
        live_stack.cvat_password,
    ).create_detection_task()
    connection = _create_connection(live_stack, seeded.token)
    before_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    _docker_container('stop', 'CVAT_E2E_S3_CONTAINER')
    try:
        created = live_stack.panel(
            'POST',
            f'/api/plugins/training-cvat/projects/{live_stack.panel_project_id}/cvat-imports',
            json={
                'connection_id': connection['id'],
                'source_kind': 'task',
                'source_id': seeded.task_id,
                'template_id': 'ultralytics-yolo-detect',
                'dataset_name': f's3-recovery-{seeded.task_name}',
                'version': 'v1',
            },
        )
        failed = _wait_import(live_stack, str(created['id']))
    finally:
        _docker_container('start', 'CVAT_E2E_S3_CONTAINER')
        _wait_s3(live_stack)

    assert failed['status'] == 'failed', failed
    assert failed.get('dataset_version_id') in (None, '')
    retried = live_stack.panel(
        'POST',
        (
            f'/api/plugins/training-cvat/projects/{live_stack.panel_project_id}'
            f'/cvat-imports/{created["id"]}/retry'
        ),
        json={},
    )
    assert retried['id'] != created['id']
    completed = _wait_import(live_stack, str(retried['id']))
    assert completed['status'] == 'completed', completed
    assert completed['dataset_version_id']
    after_objects = {
        item.object_name for item in live_stack.s3.list_objects(live_stack.s3_bucket, recursive=True)
    }
    _assert_no_raw_archives(after_objects - before_objects)
