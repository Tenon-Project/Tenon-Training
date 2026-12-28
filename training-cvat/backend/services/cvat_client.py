"""training-cvat CVAT REST 客户端。

封装 CVAT 服务端 API 的调用：连接测试、格式发现、项目/任务目录分页、
数据集导出、异步请求轮询与取消；所有响应经严格结构校验，
出网统一走插件宿主认证通道。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit, urlunsplit

from src.plugin_sdk import AuthenticatedHttpRequest

from ..dtos import (
    CvatAsyncRequest,
    CvatConnectionHealth,
    CvatExportFormat,
    CvatPage,
    CvatResource,
)
from ..exceptions import (
    CvatProtocolError,
    CvatUpstreamUnavailable,
    CvatValidationError,
    TrainingCvatError,
)
from .connection_url import normalize_base_url


_REQUEST_STATUSES = frozenset({'queued', 'started', 'finished', 'failed'})


def _positive_int(value: object, field: str) -> int:
    """校验 CVAT 响应字段为正整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatProtocolError(f'CVAT {field} 必须是正整数')
    return value


def _required_string(value: object, field: str, *, max_length: int = 500) -> str:
    """校验 CVAT 响应字段为非空字符串并限长。"""
    if not isinstance(value, str) or not value.strip():
        raise CvatProtocolError(f'CVAT {field} 缺失或类型非法')
    normalized = value.strip()
    if '\x00' in normalized or len(normalized) > max_length:
        raise CvatProtocolError(f'CVAT {field} 非法或过长')
    return normalized


def _url_origin(value: str) -> tuple[str, str, int]:
    """解析 URL 的协议、主机与端口（校验端口合法性）。

    Args:
        value: 待解析的 URL。

    Returns:
        (协议, 主机, 端口) 三元组，缺省端口按协议补 443/80。

    Raises:
        CvatProtocolError: 端口非法时。
    """
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise CvatProtocolError('CVAT URL 端口非法') from exc
    default_port = 443 if parsed.scheme.lower() == 'https' else 80
    return parsed.scheme.lower(), str(parsed.hostname or '').lower(), port or default_port


class CvatClient:
    """绑定单个连接配置的 CVAT REST 客户端。

    通过宿主持证出网通道调用 CVAT API，Token 以 Secret 引用传递，
    不落明文。
    """

    def __init__(self, connection, authenticated_port):
        """初始化客户端。

        Args:
            connection: 连接配置（CvatConnectionConfig）。
            authenticated_port: 宿主认证出网通道适配器。
        """
        self._connection = connection
        self._port = authenticated_port
        self._base_url = self._normalize_base_url(connection.base_url)

    @staticmethod
    def _normalize_base_url(value: object) -> str:
        """复用连接创建时的同一套地址校验，避免请求侧放过危险目标。"""
        return normalize_base_url(value)

    def _organization_header(self) -> tuple[tuple[str, str], ...]:
        """构造组织标识请求头；未配置组织时返回空元组。

        Returns:
            X-Organization 请求头元组。

        Raises:
            CvatValidationError: 组织标识含控制字符或超长时。
        """
        slug = str(self._connection.organization_slug or '').strip()
        if not slug:
            return ()
        if '\r' in slug or '\n' in slug or len(slug) > 160:
            raise CvatValidationError('CVAT organization_slug 非法')
        return (('X-Organization', slug),)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, object] | None = None,
    ):
        """经宿主认证出网通道向 CVAT 发起一次 API 请求。

        传输层异常收敛为类型化的上游不可用错误，不把含目标主机与
        TLS 细节的异常原文外泄；宿主出口策略拒绝保持原语义上抛。

        Args:
            method: HTTP 方法。
            path: API 路径。
            params: 查询参数映射。
            json_body: JSON 请求体映射。

        Returns:
            宿主通道返回的响应对象。

        Raises:
            CvatUpstreamUnavailable: 连接无法建立时。
            TrainingCvatError: 出口策略或 Secret 归属被拒绝时。
        """
        url = urljoin(self._base_url + '/', str(path or '').lstrip('/'))
        request = AuthenticatedHttpRequest(
            plugin_id='training-cvat',
            egress='cvat_api',
            method=method,
            url=url,
            secret_ref=str(self._connection.token_secret_ref),
            # CVAT 个人访问令牌使用 Authorization: Bearer；旧版 Token 方案在
            # CVAT 2.x 上返回 401，导致连接测试与导入全部失败。
            authorization_scheme='Bearer',
            headers=self._organization_header(),
            params=tuple((str(key), str(value)) for key, value in (params or {}).items()),
            json_body=json_body,
        )
        try:
            return self._port.request(request)
        except TrainingCvatError:
            raise
        except PermissionError:
            # 出口策略 / Secret 归属拒绝由宿主判定，保持原语义交给上层映射。
            raise
        except Exception as exc:
            # 传输层异常（DNS / 连接被拒 / TLS 握手 / 超时等）由命名出口的 requests 会话抛出，
            # 原文含目标主机、端口、URL 路径与 TLS 细节。这里收敛为类型化的「上游不可达」，
            # 只保留操作名与异常类名作为排障线索，不把内部细节写进响应或审计。
            raise CvatUpstreamUnavailable(
                f'CVAT {method} 请求无法建立连接（{type(exc).__name__}）',
            ) from exc

    @staticmethod
    def _response_json(response, *, expected_statuses: set[int], operation: str):
        """校验响应状态码与 JSON 结构并返回对象载荷。

        Args:
            response: 宿主通道返回的响应对象。
            expected_statuses: 允许的状态码集合。
            operation: 操作名，用于错误提示。

        Returns:
            解析后的 JSON 对象（空响应体返回空字典）。

        Raises:
            CvatProtocolError: 状态码不在允许集合、响应非 JSON 或不是对象时。
        """
        status_code = int(response.status_code or 0)
        if status_code not in expected_statuses:
            raise CvatProtocolError(
                f'CVAT {operation} 返回非预期状态码 {status_code}',
                code='training_cvat.upstream_status',
            )
        text = str(response.text or '')
        if not text.strip():
            return {}
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise CvatProtocolError(
                f'CVAT {operation} 返回非 JSON 响应',
                code='training_cvat.invalid_json',
            ) from exc
        if not isinstance(payload, Mapping):
            raise CvatProtocolError(f'CVAT {operation} 响应必须是对象')
        return payload

    def test_connection(self) -> CvatConnectionHealth:
        """调用 /api/server/about 执行连通性测试。

        Returns:
            携带 CVAT 名称与版本的健康结果。

        Raises:
            CvatProtocolError: 响应结构非法时。
        """
        response = self._request('GET', '/api/server/about')
        payload = self._response_json(response, expected_statuses={200}, operation='连接测试')
        return CvatConnectionHealth(
            ok=True,
            name=_required_string(payload.get('name'), 'name', max_length=160),
            version=_required_string(payload.get('version'), 'version', max_length=80),
        )

    def list_formats(self) -> tuple[CvatExportFormat, ...]:
        """拉取并校验 CVAT 数据集导出/导入格式清单。

        Returns:
            格式描述元组；importable 标记由启用的 importer 名称匹配得出。

        Raises:
            CvatProtocolError: exporters/importers 结构非法时。
        """
        response = self._request('GET', '/api/server/annotation/formats')
        payload = self._response_json(response, expected_statuses={200}, operation='格式发现')
        raw_exporters = payload.get('exporters')
        raw_importers = payload.get('importers')
        if not isinstance(raw_exporters, list):
            raise CvatProtocolError('CVAT exporters 必须是数组')
        if not isinstance(raw_importers, list):
            raise CvatProtocolError('CVAT importers 必须是数组')
        importable_names: set[str] = set()
        for index, item in enumerate(raw_importers):
            if not isinstance(item, Mapping):
                raise CvatProtocolError(f'CVAT importers[{index}] 必须是对象')
            name = _required_string(item.get('name'), f'importers[{index}].name', max_length=200)
            enabled = item.get('enabled')
            if not isinstance(enabled, bool):
                raise CvatProtocolError(f'CVAT importers[{index}].enabled 类型非法')
            if enabled:
                importable_names.add(name)
        formats: list[CvatExportFormat] = []
        for index, item in enumerate(raw_exporters):
            if not isinstance(item, Mapping):
                raise CvatProtocolError(f'CVAT exporters[{index}] 必须是对象')
            values = {
                'name': _required_string(item.get('name'), f'exporters[{index}].name', max_length=200),
                'enabled': item.get('enabled'),
                'dimension': item.get('dimension'),
            }
            if not isinstance(values['enabled'], bool):
                raise CvatProtocolError(f'CVAT exporters[{index}].enabled 类型非法')
            if not isinstance(values['dimension'], str) or not values['dimension'].strip():
                raise CvatProtocolError(f'CVAT exporters[{index}].dimension 类型非法')
            formats.append(CvatExportFormat(
                name=values['name'],
                enabled=values['enabled'],
                dimension=values['dimension'].strip(),
                importable=values['name'] in importable_names,
                exportable=True,
            ))
        return tuple(formats)

    def _list_resources(
        self,
        path: str,
        *,
        page: int,
        page_size: int,
        extra_params: Mapping[str, str] | None = None,
    ) -> CvatPage:
        """分页读取 CVAT 资源目录并严格校验响应结构。

        Args:
            path: API 路径。
            page: 页码，正整数。
            page_size: 每页条数，1-200。
            extra_params: 附加查询参数。

        Returns:
            资源分页结果。

        Raises:
            CvatValidationError: 分页参数非法时。
            CvatProtocolError: 响应结构非法时。
        """
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise CvatValidationError('page 必须是正整数')
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200:
            raise CvatValidationError('page_size 必须在 1 到 200 之间')
        params = {'page': str(page), 'page_size': str(page_size)}
        params.update(dict(extra_params or {}))
        response = self._request(
            'GET',
            path,
            params=params,
        )
        payload = self._response_json(response, expected_statuses={200}, operation='资源目录')
        count = payload.get('count')
        results = payload.get('results')
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise CvatProtocolError('CVAT count 类型非法')
        if not isinstance(results, list):
            raise CvatProtocolError('CVAT results 必须是数组')
        items: list[CvatResource] = []
        for index, item in enumerate(results):
            if not isinstance(item, Mapping):
                raise CvatProtocolError(f'CVAT results[{index}] 必须是对象')
            items.append(CvatResource(
                id=_positive_int(item.get('id'), f'results[{index}].id'),
                name=_required_string(item.get('name'), f'results[{index}].name', max_length=200),
                updated_date=str(item.get('updated_date') or '')[:80],
                subset=str(item.get('subset') or '')[:100],
            ))
        return CvatPage(
            items=tuple(items),
            count=count,
            next_page=(page + 1 if payload.get('next') else None),
        )

    def list_projects(self, *, page: int, page_size: int) -> CvatPage:
        """分页列出 CVAT 项目。

        Args:
            page: 页码，正整数。
            page_size: 每页条数，1-200。

        Returns:
            项目分页结果。
        """
        return self._list_resources('/api/projects', page=page, page_size=page_size)

    def list_project_tasks(self, project_id: int, *, page: int, page_size: int) -> CvatPage:
        """分页列出指定 CVAT 项目下的任务。

        Args:
            project_id: CVAT 项目 ID，正整数。
            page: 页码，正整数。
            page_size: 每页条数，1-200。

        Returns:
            任务分页结果。
        """
        project_id = _positive_int(project_id, 'project_id')
        return self._list_resources(
            '/api/tasks',
            page=page,
            page_size=page_size,
            extra_params={'project_id': str(project_id)},
        )

    def start_export(
        self,
        source_kind: str,
        source_id: int,
        format_name: str,
        save_images: bool,
        *, require_new: bool = False,
    ) -> str:
        """启动 CVAT 数据集导出（project 或 task）。

        require_new 为 True 时仅接受 202（要求新建导出），
        否则同时接受 409（已有同名导出在进行）。

        Args:
            source_kind: 来源类型，project 或 task。
            source_id: 来源资源 ID。
            format_name: 导出格式名。
            save_images: 是否携带图片。
            require_new: 是否要求新建导出。

        Returns:
            CVAT 异步导出请求 ID（rq_id）。

        Raises:
            CvatValidationError: 参数非法时。
            CvatProtocolError: 响应缺少有效 rq_id 时。
        """
        if source_kind not in {'project', 'task'}:
            raise CvatValidationError('source_kind 只能是 project 或 task')
        source_id = _positive_int(source_id, 'source_id')
        format_name = _required_string(format_name, 'format_name', max_length=200)
        if not isinstance(save_images, bool):
            raise CvatValidationError('save_images 必须是布尔值')
        plural = 'projects' if source_kind == 'project' else 'tasks'
        response = self._request(
            'POST',
            f'/api/{plural}/{source_id}/dataset/export',
            params={
                'format': format_name,
                'save_images': 'true' if save_images else 'false',
            },
        )
        payload = self._response_json(response, expected_statuses={202} if require_new else {202, 409}, operation='启动导出')
        request_id = payload.get('rq_id')
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id.strip()) > 120:
            raise CvatProtocolError('CVAT 导出响应缺少有效 rq_id')
        return request_id.strip()

    def get_request(self, request_id: str) -> CvatAsyncRequest:
        """查询 CVAT 异步请求（导出任务）状态。

        进度归一为 0-100 整数百分比；result_url 丢弃上游 origin、
        仅保留路径与查询并绑定到已校验的连接地址，避免 SSRF。

        Args:
            request_id: CVAT 异步请求 ID。

        Returns:
            异步请求状态对象。

        Raises:
            CvatProtocolError: 请求不存在/已过期或响应结构非法时。
        """
        request_id = _required_string(request_id, 'request_id', max_length=120)
        response = self._request('GET', f'/api/requests/{request_id}')
        if int(response.status_code or 0) in {404, 410}:
            raise CvatProtocolError('CVAT 导出请求或下载结果已过期，请重新创建导入',
                code='training_cvat.cvat_export_result_expired')
        payload = self._response_json(response, expected_statuses={200}, operation='查询异步请求')
        returned_id = _required_string(payload.get('id'), 'id', max_length=120)
        status = _required_string(payload.get('status'), 'status', max_length=20)
        if status not in _REQUEST_STATUSES:
            raise CvatProtocolError('CVAT request status 不在支持范围')
        progress = payload.get('progress')
        if progress is None:
            progress = 0.0
        if (
            isinstance(progress, bool)
            or not isinstance(progress, (int, float))
            or not math.isfinite(float(progress))
            or not 0 <= float(progress) <= 1
        ):
            raise CvatProtocolError('CVAT request progress 类型非法')
        progress_percent = int(round(float(progress) * 100))
        raw_result_url = payload.get('result_url') or ''
        if not isinstance(raw_result_url, str):
            raise CvatProtocolError('CVAT result_url 类型非法')
        if raw_result_url:
            parsed = urlsplit(raw_result_url)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise CvatProtocolError('CVAT result_url 非法')
            # CVAT 按其公开配置生成绝对 URL，该 origin 在容器、反代和 worker
            # 之间可能只是同一服务的不同别名。永远丢弃上游返回的 origin，
            # 仅保留路径和查询参数并绑定到已校验的连接地址，避免 SSRF。
            _url_origin(raw_result_url)  # 同时校验非法端口
            base = urlsplit(self._base_url)
            raw_result_url = urlunsplit((
                base.scheme,
                base.netloc,
                parsed.path,
                parsed.query,
                '',
            ))
        operation = payload.get('operation')
        operation_name = ''
        if isinstance(operation, Mapping):
            operation_name = str(operation.get('type') or '')[:160]
        elif isinstance(operation, str):
            operation_name = operation[:160]
        return CvatAsyncRequest(
            id=returned_id,
            status=status,
            progress=progress_percent,
            message=str(payload.get('message') or '')[:500],
            result_url=raw_result_url,
            operation=operation_name,
        )

    def cancel_request(self, request_id: str) -> None:
        """取消 CVAT 异步请求（导出任务）。

        Args:
            request_id: CVAT 异步请求 ID。

        Raises:
            CvatProtocolError: 响应状态码非预期时。
        """
        request_id = _required_string(request_id, 'request_id', max_length=120)
        response = self._request('POST', f'/api/requests/{request_id}/cancel')
        self._response_json(response, expected_statuses={200, 202, 204}, operation='取消异步请求')


__all__ = ['CvatClient']
