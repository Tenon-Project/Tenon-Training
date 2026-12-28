"""CVAT 客户端传输层错误映射的测试。

覆盖底层连接异常收敛为类型化的上游不可达、插件类型化错误原样透出，
以及出口策略拒绝保持原语义。
"""

from __future__ import annotations

import pytest

from fakes import FakeAuthenticatedHttpPort
from test_cvat_client import make_connection


def test_transport_failure_maps_to_typed_upstream_unavailable_without_leaking_details():
    """传输层异常（DNS/连接被拒/TLS/超时）必须收敛为类型化的上游不可达，且不泄漏内部细节。"""
    from backend.exceptions import CvatUpstreamUnavailable
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_failure(ConnectionError(
        "HTTPSConnectionPool(host='cvat.internal', port=8080): Max retries exceeded with url: "
        "/api/server/about (Caused by SSLError(SSLEOFError(8, 'EOF occurred in violation of protocol')))"
    ))

    with pytest.raises(CvatUpstreamUnavailable) as exc_info:
        client.test_connection()

    error = exc_info.value
    assert error.code == 'training_cvat.upstream_unavailable'
    assert error.http_status == 503
    message = str(error)
    for leaked in ('cvat.internal', '8080', 'HTTPSConnectionPool', 'SSLError', '/api/server/about'):
        assert leaked not in message
    # 保留可排障的最小线索：HTTP 方法与底层异常类名
    assert 'GET' in message
    assert 'ConnectionError' in message


def test_plugin_errors_are_not_rewrapped_by_the_transport_mapping():
    """插件自身抛出的类型化错误必须原样透出，不能被包装成「上游不可达」。"""
    from backend.exceptions import CvatProtocolError
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_failure(CvatProtocolError('CVAT 返回非预期状态码 500'))

    with pytest.raises(CvatProtocolError) as exc_info:
        client.test_connection()

    assert str(exc_info.value) == 'CVAT 返回非预期状态码 500'
    assert exc_info.value.code != 'training_cvat.upstream_unavailable'


def test_permission_denied_from_egress_policy_is_not_rewrapped():
    """出口策略 / Secret 归属拒绝保持原语义，由上层映射为权限错误。"""
    from backend.services.cvat_client import CvatClient

    port = FakeAuthenticatedHttpPort()
    client = CvatClient(make_connection(), port)
    port.queue_failure(PermissionError('secret_owner_mismatch'))

    with pytest.raises(PermissionError):
        client.test_connection()
