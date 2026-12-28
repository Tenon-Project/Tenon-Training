"""校验推理代理核心的准入校验、用量归一化与流式结局结算策略。

以注入的解析、转发与结算回调驱动 ``InferenceBroker``，覆盖：仅转发已准入
的有界请求、超限与过期准入在取凭据前拒绝、流式分块原样透传、客户端断开与
超时各结算一次，以及出口策略非法时准入即失效。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from workspace_inference_broker import BrokerAdmission, BrokerRequest, InferenceBroker, InferenceBrokerError


def _admission(**changes):
    """构造一条默认极小尺寸上限的准入记录，允许按关键字覆盖任意字段。"""
    values = {
        "run_id": "run-1", "provider_id": "provider-1", "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1", "egress_policy": "llm-egress", "model_id": "model", "credential_ref": "plugin-secret://training-workspace/a/b",
        "max_request_bytes": 10, "max_response_bytes": 20, "max_stream_seconds": 2,
        "expires_at": datetime(2026, 8, 8, tzinfo=timezone.utc) + timedelta(minutes=1),
    }
    values.update(changes)
    return BrokerAdmission(**values)


@pytest.mark.asyncio
async def test_broker_forwards_only_admitted_bounded_request_and_settles_usage():
    """验证已准入的有界请求被转发，并按 completed 结局以原样用量结算一次。"""
    calls = []
    broker = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id)),
        resolve_secret=lambda reference: _resolved("secret-value"),
        forward=lambda admission, secret, body, stream: _resolved((b"ok", {"input_tokens": 1, "output_tokens": 2})),
        settle=lambda run_id, usage, state: _settled(calls, run_id, usage, state),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    assert await broker.dispatch(BrokerRequest("run-1", b"{}", False)) == b"ok"
    assert calls == [("run-1", {"input_tokens": 1, "output_tokens": 2}, "completed")]


@pytest.mark.asyncio
async def test_broker_rejects_oversized_or_expired_admission_without_forwarding_secret():
    """验证请求超限与准入过期都在解析凭据和访问上游之前被拒绝。"""
    broker = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id)),
        resolve_secret=lambda _reference: pytest.fail("secret must not be resolved"),
        forward=lambda *_args: pytest.fail("upstream must not run"),
        settle=lambda *_args: _resolved(None),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    with pytest.raises(InferenceBrokerError, match="request exceeds"):
        await broker.dispatch(BrokerRequest("run-1", b"x" * 11, False))
    expired = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id, expires_at=datetime(2026, 8, 8, tzinfo=timezone.utc))),
        resolve_secret=lambda _reference: pytest.fail("secret must not be resolved"),
        forward=lambda *_args: pytest.fail("upstream must not run"), settle=lambda *_args: _resolved(None),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    with pytest.raises(InferenceBrokerError, match="expired"):
        await expired.dispatch(BrokerRequest("run-1", b"{}", False))


@pytest.mark.asyncio
async def test_broker_streams_chunks_without_reframing_and_settles_once_on_completion():
    """验证流式分块原样透传不重新组帧，正常结束时按累计用量结算一次。"""
    calls = []

    async def stream(*_args):
        yield b'data: {"id":"one"}\n\n'
        yield b'data: {"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n'
        yield b"data: [DONE]\n\n"

    broker = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id, max_response_bytes=1024)),
        resolve_secret=lambda _reference: _resolved("secret-value"),
        forward=lambda *_args: pytest.fail("fixed forward must not run"),
        forward_stream=stream,
        settle=lambda run_id, usage, state: _settled(calls, run_id, usage, state),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )

    assert [chunk async for chunk in broker.dispatch_stream(BrokerRequest("run-1", b"{}", True))] == [
        b'data: {"id":"one"}\n\n',
        b'data: {"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n',
        b"data: [DONE]\n\n",
    ]
    assert calls == [("run-1", {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}, "completed")]


@pytest.mark.asyncio
async def test_broker_stream_client_disconnect_and_timeout_each_settle_once():
    """验证客户端主动断开与流超时分别以对应结局结算一次，用量记为零。"""
    disconnect_calls = []
    async def pending_stream(*_args):
        yield b"data: first\n\n"
        await asyncio.Event().wait()

    disconnected = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id, max_response_bytes=1024)),
        resolve_secret=lambda _reference: _resolved("secret-value"),
        forward=lambda *_args: pytest.fail("fixed forward must not run"),
        forward_stream=pending_stream,
        settle=lambda run_id, usage, state: _settled(disconnect_calls, run_id, usage, state),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    iterator = disconnected.dispatch_stream(BrokerRequest("run-1", b"{}", True))
    assert await anext(iterator) == b"data: first\n\n"
    await iterator.aclose()
    assert disconnect_calls == [("run-1", {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, "client_disconnect")]

    timeout_calls = []

    async def timeout_stream(*_args):
        await asyncio.Event().wait()
        yield b"unreachable"

    timed_out = InferenceBroker(
        resolve_admission=lambda run_id: _resolved(_admission(run_id=run_id, max_stream_seconds=1)),
        resolve_secret=lambda _reference: _resolved("secret-value"),
        forward=lambda *_args: pytest.fail("fixed forward must not run"),
        forward_stream=timeout_stream,
        settle=lambda run_id, usage, state: _settled(timeout_calls, run_id, usage, state),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    with pytest.raises(InferenceBrokerError, match="timed out"):
        async for _chunk in timed_out.dispatch_stream(BrokerRequest("run-1", b"{}", True)):
            pass
    assert timeout_calls == [("run-1", {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, "timeout")]


def test_admission_rejects_an_invalid_egress_policy():
    """验证出口策略含空格等非法取值时准入记录构造即失败。"""
    with pytest.raises(InferenceBrokerError, match="admission is invalid"):
        _admission(egress_policy="allow all")


async def _resolved(value):
    """把给定值包装成已完成的协程结果，供注入回调使用。"""
    return value


async def _settled(calls, run_id, usage, state):
    """把结算入参（用量拷贝为普通字典）追加到调用记录列表。"""
    calls.append((run_id, dict(usage), state))
