"""导入流程用的插件与 CVAT 客户端替身。

FakeImportPlugin 记录宿主 API 调用、委托、入队、事件与归档导入；
FakeCvatClient 模拟导出请求的排队、轮询、完成与取消。
"""

from __future__ import annotations

from types import SimpleNamespace

from backend.dtos import CvatAsyncRequest, CvatExportFormat

import training_cvat_test_factories as F


class FakeImportPlugin(F.FakePluginService):
    """在通用插件替身之上补齐导入链路所需的宿主能力。"""

    def __init__(self, *, member_user_ids=(1,)):
        """初始化成员集合并建立各类调用记录容器。"""
        super().__init__(member_user_ids=member_user_ids)
        self.core_calls = []
        self.core_payloads = []
        self.enqueued = []
        self.events = []
        self.archive_imports = []
        self.invocation_delegations = {}

    def host_issue_invocation_delegation(self, **request):
        """登记委托请求并返回可引用的委托句柄。"""
        reference = 'delegation-' + str(len(self.invocation_delegations))
        self.invocation_delegations[reference] = request
        return SimpleNamespace(reference=reference)

    def call_plugin_api_delegated(self, target, api, reference, purpose, actor, *args):
        """核对委托请求的绑定字段后再执行真实调用路径。"""
        request = self.invocation_delegations[reference]
        assert request['target_plugin_id'] == target and request['api_name'] == api
        assert request['purpose'] == purpose and request['caller_plugin_id'] == 'training-cvat'
        assert request['final_user_id'] == actor['user_id'] and actor['is_superuser'] is False
        return self.call_plugin_api(target, api, actor, *args)

    def call_plugin_api(self, target_plugin_id, api_name, *args):
        """对宿主数据集导入相关 API 返回固定回执，其余记录后报错。"""
        if api_name == 'training.project.get':
            return super().call_plugin_api(target_plugin_id, api_name, *args)
        self.core_calls.append(api_name)
        payload = args[-1]
        self.core_payloads.append((api_name, dict(payload)))
        if api_name == 'training.dataset.external_tree_import.start':
            return {'lease_id': 'lease-1', 'lease': 'signed-lease-token', 'expires_at': 9999999999}
        if api_name == 'training.dataset.external_tree_import.finalize':
            return {
                'id': '00000000-0000-0000-0000-000000000701',
                'dataset_id': '00000000-0000-0000-0000-000000000702',
                'project_id': str(payload.get('project_id') or ''),
                'content_hash': payload.get('content_hash') or 'f' * 64,
            }
        if api_name == 'training.dataset.consumption.register':
            return {'id': '00000000-0000-0000-0000-000000000703'}
        if api_name == 'training.dataset.external_tree_import.abort':
            return {'lease_id': payload['lease_id'], 'status': 'aborted'}
        raise AssertionError(f'unexpected core api: {api_name}')

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None, **kwargs):
        """记录入队任务并返回带序号的任务句柄。"""
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key, dict(kwargs)))
        return {'id': f'task-{len(self.enqueued)}'}

    def host_import_external_archive(
        self,
        *,
        lease_token,
        download_url,
        secret_ref='',
        authorization_scheme='',
    ):
        """记录归档导入参数并返回固定的内容清单与回执。"""
        self.archive_imports.append((
            lease_token,
            download_url,
            secret_ref,
            authorization_scheme,
        ))
        digest_a = 'a' * 64
        digest_b = 'b' * 64
        digest_c = 'c' * 64
        digest_d = 'd' * 64
        entries = (
            SimpleNamespace(path='data.yaml', sha256=digest_a, size_bytes=20, object_key=f'plugin/training-core/cas/{digest_a[:2]}/{digest_a}'),
            SimpleNamespace(path='images/train/a.jpg', sha256=digest_b, size_bytes=30, object_key=f'plugin/training-core/cas/{digest_b[:2]}/{digest_b}'),
            SimpleNamespace(path='labels/train/a.txt', sha256=digest_c, size_bytes=10, object_key=f'plugin/training-core/cas/{digest_c[:2]}/{digest_c}'),
            SimpleNamespace(path='train.txt', sha256=digest_d, size_bytes=12, object_key=f'plugin/training-core/cas/{digest_d[:2]}/{digest_d}'),
        )
        return SimpleNamespace(
            lease_id='lease-1',
            content_hash='d' * 64,
            total_size_bytes=72,
            entries=entries,
            created_blob_hashes=(digest_a, digest_b, digest_c, digest_d),
            receipt='signed-import-fixture-receipt',
        )

    def publish_event(self, event_name, payload):
        """记录发布的域事件并返回成功。"""
        self.events.append((event_name, dict(payload)))
        return True


class FakeCvatClient:
    """模拟 CVAT 异步导出请求的客户端替身。"""

    def __init__(self):
        """初始化启动记录、当前请求状态与取消记录。"""
        self.started = []
        self.request = CvatAsyncRequest(
            id='rq-1',
            status='queued',
            progress=0,
            message='',
            result_url='',
            operation='export:dataset',
        )
        self.cancelled = []

    def list_formats(self):
        """返回单个可导入可导出的 YOLO 检测格式。"""
        return (
            CvatExportFormat(
                name='Ultralytics YOLO Detection 1.0',
                enabled=True,
                dimension='2d',
                importable=True,
                exportable=True,
            ),
        )

    def start_export(self, source_kind, source_id, format_name, save_images):
        """记录导出启动参数并返回固定请求标识。"""
        self.started.append((source_kind, source_id, format_name, save_images))
        return 'rq-1'

    def get_request(self, request_id):
        """校验请求标识后返回当前请求状态。"""
        assert request_id == 'rq-1'
        return self.request

    def finish(self, *, result_url='https://cvat.example/export.zip?signature=transient'):
        """把请求推进到完成态并带上结果地址。"""
        self.request = CvatAsyncRequest(
            id='rq-1',
            status='finished',
            progress=100,
            message='',
            result_url=result_url,
            operation='export:dataset',
        )

    def cancel_request(self, request_id):
        """记录被取消的请求标识。"""
        self.cancelled.append(request_id)
