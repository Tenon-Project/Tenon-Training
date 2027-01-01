import base64
from hashlib import sha256

import pytest
from backend.services.reliable_log_ingress import parse_frame


def test_delta_and_full_frames_have_same_stream_digests():
    prefix = b"x" * 65536
    raw = b"epoch 12\r"
    frame = dict(job_id="22222222-2222-2222-2222-222222222222", request_id="dispatch-"+"a"*64,
                 seq=100, stream="stderr", stream_offset=len(prefix), phase="launch",
                 bytes_b64=base64.b64encode(raw).decode(), raw_digest=sha256(raw).hexdigest(),
                 overlap_digest=sha256(prefix).hexdigest())
    full = dict(frame, overlap_b64=base64.b64encode(prefix).decode())
    delta = dict(frame, tail_digest=sha256((prefix+raw)[-65536:]).hexdigest())
    assert parse_frame(delta)[-3:] == (raw, b"", parse_frame(full)[-1])
    for bad in (dict(delta, overlap_b64=""), dict(delta, stream_offset=0),
                dict(delta, raw_digest="0"*64), dict(delta, tail_digest="invalid")):
        with pytest.raises(ValueError):
            parse_frame(bad)


def test_unknown_docker_job_is_retained_without_ack():
    from unittest.mock import Mock
    from backend.services.reliable_log_ingress import on_output_frame
    raw = b"unacked"
    job = "22222222-2222-2222-2222-222222222222"
    handle = "dispatch-" + "a"*64
    node = "11111111-1111-1111-1111-111111111111"
    value = dict(job_id=job, request_id=handle, seq=0, stream="stdout",
        stream_offset=0, phase="launch", bytes_b64=base64.b64encode(raw).decode(),
        raw_digest=sha256(raw).hexdigest(), overlap_digest=sha256(b"").hexdigest(), overlap_b64="")
    deferred = {"status": "deferred", "reason": "unknown_job"}
    host, redactor = Mock(), Mock()
    assert on_output_frame(host, value, origin=(node, "plugin:training-runner-docker:output_frame"),
        load_execution=lambda _: deferred, load_redactor=redactor) == deferred
    redactor.assert_not_called()
    host.call_plugin_api.assert_not_called()
    host.host_dispatch_node_action.assert_not_called()
    with pytest.raises(PermissionError):
        on_output_frame(host, value, origin=None, load_execution=lambda _: deferred, load_redactor=redactor)
    host.call_plugin_api.return_value = deferred
    redactor.return_value = Mock(overlap=0, needles=())
    assert on_output_frame(host, value, origin=(node, "plugin:training-runner-docker:output_frame"),
        load_execution=lambda _: {"job_id":job,"handle_id":handle,"node_uuid":node},
        load_redactor=redactor) == deferred
    host.host_dispatch_node_action.assert_not_called()
