"""UUID 标识符的规范形式归一化工具。

SDK 数据仓储的 DTO 以带连字符的小写形式返回 UUID 字段，数据库以无连字符
形式存储，HTTP 路由层只接受规范形式。服务与仓储内部对标识符做字符串比较
（集合比对、字典键归属判断）前必须统一归一，避免同一标识符因表示形式
不同被误判为不同资源而触发 IDOR 或运行时错误。
"""

from __future__ import annotations

import uuid as _uuid


def canonical_uuid_text(text: str) -> str:
    """如果 text 可解析为 UUID，返回其规范形式（小写、带连字符）；否则原样返回。

    非 UUID 标识符（如名称、slug）不受影响，保持向后兼容。
    """
    try:
        return str(_uuid.UUID(text))
    except (TypeError, ValueError):
        return text


__all__ = ("canonical_uuid_text",)
