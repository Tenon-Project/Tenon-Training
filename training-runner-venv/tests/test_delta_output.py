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
