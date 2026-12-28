"""日志脱敏在流式分块边界上的字节保持与重叠窗口回归测试。"""
import pytest

from backend.services.log_redactor import LogRedactor, MARKER


@pytest.mark.parametrize("secret", [b"short", b"runtime-canary-" + b"x" * 40, "凭据边界".encode()])
def test_every_chunk_boundary_masks_secret_and_preserves_source_byte_positions(secret):
    """任意切分位置都要遮蔽密钥，且拼接后字节长度与首尾内容与原文一致。"""
    raw = b"begin " + secret + b" end\n"
    for cut in range(1, len(raw)):
        redactor = LogRedactor((secret,))
        first = redactor.redact(raw[:cut])
        start = max(0, cut - redactor.overlap)
        second = LogRedactor((secret,)).redact(raw[start:], skip=cut - start)
        assert len(first) == cut
        assert len(second) == len(raw) - cut
        assert secret not in first + second
        assert (first + second).startswith(b"begin ")
        assert (first + second).endswith(b" end\n")


def test_overlap_masks_multiple_values_and_streams_without_offset_drift():
    """重叠窗口同时遮蔽多个密钥值，stdout/stderr 独立处理且不产生偏移漂移。"""
    secret = b"first-secret-" + b"x" * 40
    redactor = LogRedactor((secret, b"other-value"))
    stdout, stderr = b"prefix " + secret + b" suffix", b"other-value stderr"
    masked = redactor.redact(stdout)
    assert len(masked) == len(stdout) and secret not in masked and MARKER in masked
    assert len(redactor.redact(stderr)) == len(stderr)
    assert redactor.redact(b"next line", skip=0) == b"next line"


def test_long_secret_and_overlapping_values_keep_bounded_overlap():
    """超长密钥与相互包含的密钥值并存时，重叠窗口长度保持有界。"""
    secret = b"x" * 65536
    redactor = LogRedactor((secret, b"xy", b"y"))
    assert redactor.overlap == 65535
    raw = secret + b"xy"
    masked = redactor.redact(raw)
    assert len(masked) == len(raw)
    assert secret not in masked and b"xy" not in masked
