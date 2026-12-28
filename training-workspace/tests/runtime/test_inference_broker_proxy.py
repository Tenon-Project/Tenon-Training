"""校验推理出口连接器强制经代理 CONNECT 隧道再升级为 TLS，不做直连回退。

代理返回非 200 时必须拒绝并关闭连接，确保上游地址无法绕过出口策略直连。
"""

from __future__ import annotations

import asyncio

import pytest

from workspace_inference_broker import InferenceBrokerError, broker_egress_connector


class _Writer:
    """记录写入内容与 TLS 握手主机名的假流写入端。"""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.tls_name = ""
        self.closed = False

    def write(self, data: bytes) -> None:
        """按顺序累积写入的原始字节。"""
        self.writes.append(data)

    async def drain(self) -> None:
        """空实现，保持与 ``asyncio.StreamWriter`` 一致的异步背压接口。"""
        return None

    async def start_tls(self, _context, *, server_hostname: str) -> None:
        """记录 TLS 握手使用的 server_hostname，供断言 SNI 目标。"""
        self.tls_name = server_hostname

    def close(self) -> None:
        """标记连接已关闭，供断言失败路径释放连接。"""
        self.closed = True


@pytest.mark.asyncio
async def test_broker_egress_connector_uses_connect_then_tls_without_direct_fallback() -> None:
    """验证连接器先向固定代理发 CONNECT，成功后在同一连接上以目标域名做 TLS 握手。"""
    writer = _Writer()

    async def open_proxy(host: str, port: int):
        assert (host, port) == ("sm-inference-egress", 3128)
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        reader.feed_eof()
        return reader, writer

    connect = broker_egress_connector(host="sm-inference-egress", open_connection=open_proxy)
    _reader, result_writer = await connect("api.example.test", 443, "api.example.test")
    assert result_writer is writer
    assert writer.writes == [b"CONNECT api.example.test:443 HTTP/1.1\r\nHost: api.example.test:443\r\n\r\n"]
    assert writer.tls_name == "api.example.test"


@pytest.mark.asyncio
async def test_broker_egress_connector_rejects_proxy_failure() -> None:
    """验证代理返回 403 时连接器抛错并关闭连接，不回退到直连。"""
    writer = _Writer()

    async def open_proxy(_host: str, _port: int):
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        reader.feed_eof()
        return reader, writer

    with pytest.raises(InferenceBrokerError, match="rejected"):
        await broker_egress_connector(host="sm-inference-egress", open_connection=open_proxy)(
            "api.example.test", 443, "api.example.test"
        )
    assert writer.closed is True
