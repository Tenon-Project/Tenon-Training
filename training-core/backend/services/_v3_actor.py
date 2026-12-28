"""SDK V3 用例服务共用的最终用户标识校验。"""

from __future__ import annotations


def require_actor_user_id(value: object) -> int:
    """把 SDK 传入的操作者标识归一化为正整数用户 ID。

    Args:
        value: 调用方传入的原始值，允许整数或纯十进制数字字符串。

    Returns:
        大于 0 的用户 ID。

    Raises:
        ValueError: 值类型不受支持、非纯 ASCII 数字或不为正数。
    """
    if type(value) is int:
        user_id = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal():
        user_id = int(value)
    else:
        raise ValueError("actor_user_id 无效")
    if user_id <= 0:
        raise ValueError("actor_user_id 无效")
    return user_id


__all__ = ("require_actor_user_id",)
