"""服务层内部使用的通用记录投影工具。"""

from __future__ import annotations

from itertools import chain


def model_record(instance) -> dict[str, object]:
    """按 Django 公开字段元数据投影模型实例。

    Args:
        instance: 已持久化的 Django 模型实例。

    Returns:
        以字段名为键、字段值为值的字典，仅包含可编辑字段。

    Raises:
        TypeError: 实例缺少 Django 元数据（无 `_meta` 或为 None）时抛出。
    """
    try:
        meta = instance._meta
    except AttributeError as exc:
        raise TypeError("model record is missing Django metadata") from exc
    if meta is None:
        raise TypeError("model record is missing Django metadata")
    fields = chain(meta.concrete_fields, meta.private_fields, meta.many_to_many)
    return {
        field.name: field.value_from_object(instance)
        for field in fields
        if bool(field.editable)
    }


__all__ = ["model_record"]
