"""CVAT HTTP 客户端的请求构造与响应解析测试。

覆盖导出请求参数、Bearer 认证与组织头、格式与分页解析、结果地址重绑到配置源站，
以及协议错误与危险地址的拒绝。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fakes import FakeAuthenticatedHttpPort


def make_connection(**overrides):
    """构造带默认字段的连接配置，可按需覆盖个别字段。"""
    values = {
        'id': '00000000-0000-0000-0000-000000000101',
        'project_id': '00000000-0000-0000-0000-000000000201',
        'base_url': 'http://cvat.internal:8080',
        'token_secret_ref': 'plugin-secret://training-cvat/project-p1/connection-c1',
        'organization_slug': 'vision-team',
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_start_export_uses_returned_runtime_format_name():
    """验证启动导出按运行时格式名传参并返回请求标识。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(202, {'rq_id': 'rq-17'})

    assert client.start_export('task', 42, 'Ultralytics YOLO Detection 1.0', True) == 'rq-17'
    assert port.last_request.url.endswith('/api/tasks/42/dataset/export')
    assert dict(port.last_request.params) == {
        'format': 'Ultralytics YOLO Detection 1.0',
        'save_images': 'true',
    }
    assert port.last_request.method == 'POST'


def test_client_uses_bearer_auth_and_organization_header_without_secret_value():
    """验证请求使用 Bearer 认证与组织头，且不泄露 Secret 值。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(200, {'name': 'CVAT', 'version': '2.42.0'})

    health = client.test_connection()

    assert health.ok is True
    assert health.version == '2.42.0'
    assert port.last_request.authorization_scheme == 'Bearer'
    assert dict(port.last_request.headers)['X-Organization'] == 'vision-team'
    assert 'secret-token' not in repr(port.last_request)


def test_list_formats_parses_only_strict_domain_fields():
    """验证格式解析只保留严格领域字段，未知字段被丢弃。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(200, {
        'exporters': [
            {
                'name': 'Ultralytics YOLO Detection 1.0',
                'ext': 'ZIP',
                'version': '1.0',
                'enabled': True,
                'dimension': '2d',
                'dangerous_unknown': 'ignored',
            },
        ],
        'importers': [{
            'name': 'Ultralytics YOLO Detection 1.0',
            'ext': 'ZIP',
            'version': '1.0',
            'enabled': True,
            'dimension': '2d',
        }],
    })

    formats = client.list_formats()

    assert len(formats) == 1
    assert formats[0].name == 'Ultralytics YOLO Detection 1.0'
    assert formats[0].exportable is True
    assert formats[0].importable is True
    assert not hasattr(formats[0], 'dangerous_unknown')


def test_list_projects_sends_bounded_pagination_and_parses_results():
    """验证项目列表按受限分页参数请求并正确解析结果。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(200, {
        'count': 1,
        'next': None,
        'results': [{'id': 7, 'name': 'Road signs', 'updated_date': '2026-07-12T10:00:00Z'}],
    })

    page = client.list_projects(page=2, page_size=25)

    assert page.count == 1
    assert page.items[0].id == 7
    assert dict(port.last_request.params) == {'page': '2', 'page_size': '25'}


def test_get_request_keeps_result_url_only_in_transient_dto():
    """验证结果地址只存在于瞬时 DTO，进度归一为百分数。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(200, {
        'id': 'rq-17',
        'status': 'finished',
        'progress': 1.0,
        'message': '',
        'result_url': 'http://cvat.internal:8080/result.zip?token=transient',
        'operation': {'type': 'export:dataset'},
    })

    request = client.get_request('rq-17')

    assert request.status == 'finished'
    assert request.progress == 100
    assert request.result_url.endswith('token=transient')
    assert port.last_request.url.endswith('/api/requests/rq-17')


def test_get_request_rebinds_cross_origin_result_url_to_configured_cvat_origin():
    """验证跨源结果地址被重绑到配置的 CVAT 源站，防 SSRF 跳转。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(200, {
        'id': 'rq-17',
        'status': 'finished',
        'progress': 1.0,
        'message': '',
        'result_url': 'http://metadata.internal/latest/token',
        'operation': {'type': 'export:dataset'},
    })

    request = client.get_request('rq-17')

    assert request.result_url == 'http://cvat.internal:8080/latest/token'
    assert 'metadata.internal' not in request.result_url


def test_cancel_request_uses_official_cancel_action():
    """验证取消请求走官方 cancel 动作端点。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(202, {})

    client.cancel_request('rq-17')

    assert port.last_request.method == 'POST'
    assert port.last_request.url.endswith('/api/requests/rq-17/cancel')


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'rq_id': ''},
        {'rq_id': 17},
    ],
)
def test_start_export_rejects_missing_or_invalid_request_id(payload):
    """验证响应缺失或 rq_id 类型非法时抛出协议错误。"""
    from backend.exceptions import CvatProtocolError
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(202, payload)

    with pytest.raises(CvatProtocolError):
        client.start_export('project', 9, 'COCO 1.0', False)


def test_start_export_rejects_non_202_response_without_leaking_body():
    """验证非 202 响应抛协议错误且错误信息不含响应体内容。"""
    from backend.exceptions import CvatProtocolError
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(401, {'detail': 'Token secret-token invalid'})

    with pytest.raises(CvatProtocolError) as exc_info:
        client.start_export('task', 42, 'COCO 1.0', True)
    assert 'secret-token' not in str(exc_info.value)


def test_start_export_accepts_cvat_in_progress_conflict_with_request_id():
    """验证 409 冲突响应中已有的请求标识被当作有效结果接受。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_json(409, {'rq_id': 'rq-existing'})

    assert client.start_export('task', 42, 'COCO 1.0', True) == 'rq-existing'


@pytest.mark.parametrize(
    'base_url',
    (
        'http://169.254.169.254/latest/meta-data/',
        'http://0.0.0.0:2375/',
    ),
)
def test_client_rejects_unsafe_base_url_without_touching_the_network(base_url):
    """请求侧必须与连接创建侧共用同一套地址校验。

    连接创建后仍可能被历史数据或绕过入口写入危险地址，客户端是最后一道
    防线，必须在构造时就拒绝，而不是发起请求后才失败。
    """
    from backend.exceptions import CvatValidationError
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()

    with pytest.raises(CvatValidationError):
        CvatClient(make_connection(base_url=base_url), port)


@pytest.mark.parametrize('base_url', ['http://127.0.0.1:8080', 'http://localhost:8080'])
def test_local_service_requests_still_go_through_the_host_port(base_url):
    """验证本机地址请求仍经宿主端口发出，由宿主出口策略裁决。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    port.queue_failure(PermissionError('egress target is not authorized'))
    client = CvatClient(make_connection(base_url=base_url), port)
    with pytest.raises(PermissionError, match='egress target is not authorized'):
        client.test_connection()
    assert len(port.requests) == 1
    assert port.last_request.url.startswith(base_url + '/api/')
