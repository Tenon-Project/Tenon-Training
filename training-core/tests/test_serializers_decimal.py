"""training-core 十进制解析的非有限值拒绝测试。"""
from __future__ import annotations

import pytest

from backend.exceptions import ValidationError
from backend.serializers import parse_decimal, parse_optional_decimal


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity', 'inf', '-inf'])
def test_parse_decimal_rejects_non_finite_values(value: str) -> None:
    """NaN / Infinity 必须在解析层被拒，不能落到 DecimalField 变成 500。"""
    with pytest.raises(ValidationError):
        parse_decimal(value, 'pool_total_gpu_hours')


def test_parse_decimal_accepts_finite_values() -> None:
    """有限数值正常解析。"""
    assert parse_decimal('12.5', 'amount') == parse_decimal('12.50', 'amount')
    assert parse_decimal(0, 'amount') == 0
    assert parse_decimal('-3', 'amount', minimum=None) == -3


def test_parse_decimal_still_enforces_minimum() -> None:
    """最小值约束保持生效。"""
    with pytest.raises(ValidationError):
        parse_decimal('-1', 'amount', minimum=0)


def test_parse_optional_decimal_rejects_non_finite() -> None:
    """可选字段同样拒绝非有限值。"""
    with pytest.raises(ValidationError):
        parse_optional_decimal({'amount': 'Infinity'}, 'amount')


def test_parse_optional_decimal_allows_absent_and_none() -> None:
    """缺省或显式 None 返回 None。"""
    assert parse_optional_decimal({}, 'amount') is None
    assert parse_optional_decimal({'amount': None}, 'amount') is None
