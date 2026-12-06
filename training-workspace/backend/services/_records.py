from __future__ import annotations

from itertools import chain


def model_record(instance) -> dict[str, object]:
    """Project a Django model through its public field metadata."""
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
