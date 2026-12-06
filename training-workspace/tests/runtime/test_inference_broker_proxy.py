from __future__ import annotations

import asyncio

import pytest

from workspace_inference_broker import InferenceBrokerError, broker_egress_connector


class _Writer:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.tls_name = ""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None

    async def start_tls(self, _context, *, server_hostname: str) -> None:
        self.tls_name = server_hostname

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_broker_egress_connector_uses_connect_then_tls_without_direct_fallback() -> None:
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
