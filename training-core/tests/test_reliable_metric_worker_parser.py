"""Deterministic parser regressions for bounded asynchronous metric windows."""
from base64 import b64decode
from decimal import Decimal

import pytest

from backend.services.reliable_metric_worker import _parse_frames
from test_framework_log_metrics import PPO

pytestmark = pytest.mark.unit


def _frame(sequence, offset, body, *, historical=False):
    return {'sequence': sequence, 'stream': 'stdout', 'offset': offset, 'body': body, 'history_only': historical}


def test_framework_table_crosses_frames_and_worker_commit_windows():
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    generic, framework = [], []
    chunks = [_frame(i, offset, PPO[offset:offset + 17]) for i, offset in enumerate(range(0, len(PPO), 17))]
    for start in range(0, len(chunks), 8):
        raw, framework_metrics, state = _parse_frames(state, chunks[start:start + 8], start)
        generic.extend(raw)
        framework.extend(framework_metrics)
    assert not generic
    assert [(m.step, m.name, m.value) for m in framework] == [
        (64, 'sb3/rollout/ep_rew_mean', Decimal('-5.72')),
        (128, 'sb3/train/loss', Decimal('3.37')),
    ]
    assert b64decode(state['stdout_metric_tail']) == PPO


def test_historical_partial_frame_is_not_spliced_into_current_metrics():
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    old = b'{"step":1,"loss":'
    generic, framework, state = _parse_frames(state, [_frame(0, 0, old, historical=True)], 0)
    assert not generic and not framework and state['stdout_metric_discard']
    body = b'9.9}\n{"step":2,"loss":0.4}\n'
    generic, framework, state = _parse_frames(state, [_frame(1, len(old), body)], 1)
    assert [metric.step for _, metrics in generic for metric in metrics] == [2]
    assert [metric.value for _, metrics in generic for metric in metrics] == [Decimal('0.4')]
    assert not state['stdout_metric_discard']


def test_typed_stdout_gap_discards_incomplete_line_across_commit_windows():
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    first = b'{"step":1,"loss":'
    _, _, state = _parse_frames(state, [_frame(0, 0, first)], 0)
    offset = len(first)
    gap = dict(_frame(1, offset, b''), gap_size=99)
    generic, framework, state = _parse_frames(state, [gap], 1)
    assert not generic and not framework and state['stdout_metric_discard']
    assert not b64decode(state['stdout_metric_tail'])
    # A syntactically valid JSON row can still be only the unknown suffix of
    # a lost source line; don't parse it until a known newline boundary.
    first_suffix = b'{"step":99,"loss":'
    _, _, state = _parse_frames(state, [_frame(2, offset + 99, first_suffix)], 2)
    assert state['stdout_metric_discard']
    body = b'0.01}\n{"step":2,"loss":0.4}\n'
    generic, framework, state = _parse_frames(state, [_frame(3, offset + 99 + len(first_suffix), body)], 3)
    assert [metric.step for _, metrics in generic for metric in metrics] == [2]
    assert not framework and not state['stdout_metric_discard']
    assert b'99' not in b64decode(state['stdout_metric_tail'])


def test_stderr_gap_preserves_stdout_partial_metric():
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    first = b'{"step":1,"loss":'
    _, _, state = _parse_frames(state, [_frame(0, 0, first)], 0)
    stderr_gap = dict(_frame(1, 0, b''), stream='stderr', gap_size=31)
    generic, _, state = _parse_frames(state, [stderr_gap, _frame(2, len(first), b'0.5}\n')], 1)
    assert [metric.step for _, metrics in generic for metric in metrics] == [1]
    assert not state['stdout_metric_discard']


@pytest.mark.parametrize('body,size', [(b'', 0), (b'', True), (b'x', 1)])
def test_invalid_gap_response_is_rejected(body, size):
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    with pytest.raises(ValueError, match='gap'):
        _parse_frames(state, [dict(_frame(0, 0, body), gap_size=size)], 0)


def test_framework_table_never_spans_typed_stdout_gap():
    state = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    cut = PPO.index(b'| time/')
    first = PPO[:cut]
    _, _, state = _parse_frames(state, [_frame(0, 0, first)], 0)
    gap = dict(_frame(1, cut, b''), gap_size=7)
    _, _, state = _parse_frames(state, [gap], 1)
    actual = PPO[cut:]
    _, framework, _ = _parse_frames(state, [_frame(2, cut + 7, actual)], 2)
    assert [(metric.step, metric.name, metric.value) for metric in framework] == [
        (128, 'sb3/train/loss', Decimal('3.37')),
    ]
