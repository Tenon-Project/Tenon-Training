"""插件 API 使用的最小 ISO datetime 解析器。"""

from __future__ import annotations

from datetime import datetime

from src.plugin_sdk.time import ensure_aware_datetime


def parse_iso_datetime(value: object) -> datetime | None:
    """解析带日期和时间部分的 ISO 8601 值，不依赖 Django。"""

    text = str(value or "").strip()
    if not text or ("T" not in text and " " not in text):
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        return ensure_aware_datetime(datetime.fromisoformat(text))
    except ValueError:
        return None


__all__ = ("parse_iso_datetime",)
