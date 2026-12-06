from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from workspace_inference_broker import BrokerAdmission, BrokerRequest, InferenceBroker, InferenceBrokerError


def _admission(**changes):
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
    with pytest.raises(InferenceBrokerError, match="admission is invalid"):
        _admission(egress_policy="allow all")


async def _resolved(value):
    return value


async def _settled(calls, run_id, usage, state):
    calls.append((run_id, dict(usage), state))
