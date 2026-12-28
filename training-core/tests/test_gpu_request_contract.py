"""GPU 申请入参契约测试，覆盖显式 GiB 显存约束与厂商字段的严格校验。"""
from __future__ import annotations

import pytest


pytestmark = pytest.mark.unit


def test_gpu_request_uses_strict_public_gib_memory_constraint() -> None:
    """显存约束以公共 GiB 字段表达，解析后补齐 MIG 配置缺省值。"""
    from backend.serializers import parse_gpu_request

    assert parse_gpu_request({
        'count': 2,
        'kind': 'gpu',
        'vendor': 'nvidia',
        'min_memory_gb': 24,
    }) == {
        'count': 2,
        'kind': 'gpu',
        'mig_profile': '',
        'vendor': 'nvidia',
        'min_memory_gb': 24,
    }


@pytest.mark.parametrize('value', (True, '24', -1, 1_000_001))
def test_gpu_request_rejects_non_integer_or_out_of_range_memory(value: object) -> None:
    """显存值非整数、为负或超上限时抛出校验错误。"""
    from backend.exceptions import ValidationError
    from backend.serializers import parse_gpu_request

    with pytest.raises(ValidationError):
        parse_gpu_request({'count': 1, 'vendor': 'nvidia', 'min_memory_gb': value})


@pytest.mark.parametrize('vendor', (None, '', '   ', 42, 'v' * 33))
def test_gpu_request_requires_a_bounded_nonblank_vendor(vendor: object) -> None:
    """厂商字段缺失、空白、非字符串或超长时抛出校验错误。"""
    from backend.exceptions import ValidationError
    from backend.serializers import parse_gpu_request

    with pytest.raises(ValidationError):
        parse_gpu_request({'count': 1, 'vendor': vendor, 'min_memory_gb': 0})
