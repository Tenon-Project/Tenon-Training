"""SDK V3 用例服务共用的最终用户标识校验。"""

from __future__ import annotations


def require_actor_user_id(value: object) -> int:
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
