"""CVAT 端到端种子数据客户端。

登录 CVAT、创建带标签的项目与任务、上传最小检测图像并写入矩形标注，
供 training-cvat 导入链路的真实端到端测试使用。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

import requests

from e2e.fixtures.ultralytics_minimal import minimal_detection_image, rectangle_annotation


@dataclass(frozen=True)
class SeededCvatTask:
    """种子完成后可被导入流程消费的 CVAT 任务标识与凭据。"""

    project_id: int
    task_id: int
    task_name: str
    token: str


class CvatSeedClient:
    """通过 CVAT REST API 铺设端到端测试数据的客户端。"""

    def __init__(self, base_url: str, username: str, password: str):
        """登录 CVAT 并把返回的 API token 装入会话请求头。

        Args:
            base_url: CVAT 服务基址，结尾斜杠会被去除。
            username: 登录用户名。
            password: 登录密码。

        Raises:
            RuntimeError: 登录响应未携带 API token。
            requests.HTTPError: 登录请求返回错误状态码。
        """
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()
        response = self.session.post(
            f'{self.base_url}/api/auth/login',
            json={'username': username, 'password': password},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        token = str(payload.get('key') or payload.get('token') or payload.get('access') or '')
        if not token and isinstance(payload.get('data'), dict):
            data = payload['data']
            token = str(data.get('key') or data.get('token') or data.get('access') or '')
        if not token:
            raise RuntimeError('CVAT 登录成功但响应未包含 API token')
        self.token = token
        self.session.headers.update({'Authorization': f'Token {token}'})

    def _project_labels(self, project_id: int, raw_labels: object) -> list[dict[str, object]]:
        """归一项目标签响应，必要时回查 /api/labels。

        Args:
            project_id: 项目标识，用于回查标签接口。
            raw_labels: 项目响应中的原始标签字段，可能是列表或分页对象。

        Returns:
            标签字典组成的列表。

        Raises:
            RuntimeError: 标签响应既不是列表也不是分页对象。
        """
        if isinstance(raw_labels, list):
            return [dict(item) for item in raw_labels if isinstance(item, dict)]
        if isinstance(raw_labels, dict) and isinstance(raw_labels.get('results'), list):
            return [dict(item) for item in raw_labels['results'] if isinstance(item, dict)]
        response = self.session.get(
            f'{self.base_url}/api/labels',
            params={'project_id': project_id, 'page_size': 100},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        results = payload.get('results') if isinstance(payload, dict) else payload
        if not isinstance(results, list):
            raise RuntimeError('CVAT labels 响应不是列表或分页对象')
        return [dict(item) for item in results if isinstance(item, dict)]

    def create_detection_task(self) -> SeededCvatTask:
        """创建项目、任务，上传图片并写入矩形标注。

        Returns:
            含项目、任务标识与 API token 的种子结果。

        Raises:
            RuntimeError: 项目未返回标签、上传响应缺少 rq_id。
            TimeoutError: 上传或任务就绪超出等待上限。
        """
        suffix = uuid.uuid4().hex[:10]
        project_response = self.session.post(
            f'{self.base_url}/api/projects',
            json={'name': f'training-cvat-e2e-{suffix}', 'labels': [{'name': 'road-sign'}]},
            timeout=30,
        )
        project_response.raise_for_status()
        project = project_response.json()
        project_id = int(project['id'])
        labels = self._project_labels(project_id, project.get('labels'))
        if not labels:
            detail = self.session.get(f'{self.base_url}/api/projects/{project_id}', timeout=30)
            detail.raise_for_status()
            labels = self._project_labels(project_id, detail.json().get('labels'))
        if not labels:
            raise RuntimeError('CVAT Project 未返回已创建标签')
        label_id = int(labels[0]['id'])

        task_name = f'road-sign-task-{suffix}'
        task_response = self.session.post(
            f'{self.base_url}/api/tasks',
            json={'name': task_name, 'project_id': project_id, 'segment_size': 1},
            timeout=30,
        )
        task_response.raise_for_status()
        task_id = int(task_response.json()['id'])

        filename, content, content_type = minimal_detection_image()
        upload = self.session.post(
            f'{self.base_url}/api/tasks/{task_id}/data',
            data={'image_quality': '70', 'use_cache': 'true'},
            files={'client_files[0]': (filename, content, content_type)},
            timeout=60,
        )
        upload.raise_for_status()
        upload_payload = upload.json()
        request_id = upload_payload.get('rq_id') if isinstance(upload_payload, dict) else None
        if not isinstance(request_id, str) or not request_id.strip():
            raise RuntimeError('CVAT 数据上传响应未包含有效 rq_id')
        self._wait_upload_finished(request_id.strip())
        self._wait_task_ready(task_id)

        annotation = rectangle_annotation()
        annotation['shapes'][0]['label_id'] = label_id
        annotated = self.session.put(
            f'{self.base_url}/api/tasks/{task_id}/annotations',
            json=annotation,
            timeout=30,
        )
        annotated.raise_for_status()
        return SeededCvatTask(project_id=project_id, task_id=task_id, task_name=task_name, token=self.token)

    def _wait_upload_finished(self, request_id: str, timeout_seconds: int = 180) -> None:
        """轮询上传请求直至完成。

        Args:
            request_id: CVAT 异步请求标识。
            timeout_seconds: 等待上限秒数。

        Raises:
            RuntimeError: 上传失败或返回未知状态。
            TimeoutError: 超出等待上限仍未完成。
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            response = self.session.get(f'{self.base_url}/api/requests/{request_id}', timeout=30)
            response.raise_for_status()
            payload = response.json()
            status = str(payload.get('status') or '') if isinstance(payload, dict) else ''
            if status == 'finished':
                return
            if status == 'failed':
                message = str(payload.get('message') or '未提供原因')[:300]
                raise RuntimeError(f'CVAT 数据上传失败: {message}')
            if status not in {'queued', 'started'}:
                raise RuntimeError(f'CVAT 数据上传返回未知状态: {status or "<empty>"}')
            time.sleep(2)
        raise TimeoutError(f'CVAT 数据上传请求 {request_id} 未在 {timeout_seconds}s 内完成')

    def _wait_task_ready(self, task_id: int, timeout_seconds: int = 180) -> None:
        """轮询任务直至进入可标注状态且帧数大于零。

        Args:
            task_id: CVAT 任务标识。
            timeout_seconds: 等待上限秒数。

        Raises:
            TimeoutError: 超出等待上限任务仍未就绪。
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            response = self.session.get(f'{self.base_url}/api/tasks/{task_id}', timeout=30)
            response.raise_for_status()
            payload = response.json()
            state = str(payload.get('status') or '') if isinstance(payload, dict) else ''
            size = payload.get('size') if isinstance(payload, dict) else None
            if state in {'annotation', 'validation', 'completed'} and isinstance(size, int) and not isinstance(size, bool) and size > 0:
                return
            time.sleep(2)
        raise TimeoutError(f'CVAT task {task_id} 未在 {timeout_seconds}s 内就绪')


__all__ = ('CvatSeedClient', 'SeededCvatTask')
