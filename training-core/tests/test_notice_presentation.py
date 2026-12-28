"""Real producer's legacy site notice is covered inside its owning plugin."""
from pathlib import Path

import pytest
import yaml

from src.apps.message.notice_presentation import format_plugin_notice


def test_actual_historical_settlement_notice():
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text())
    uuid = "12345678-1234-1234-1234-123456789abc"
    message = {"source": "plugin:training-core", "title": "训练任务已结算",
               "content": f"训练任务 train.py（UUID：{uuid}）已结算，实际消耗 1.5 GPU·小时，退还 2 GPU·小时。"}
    formatted = format_plugin_notice(message, manifest, "training-core")
    assert formatted["body"] == ""
    assert [f["value"] for f in formatted["facts"]] == ["train.py", uuid, "1.5 GPU·小时", "2 GPU·小时"]
    assert [f["labels"]["en"] for f in formatted["facts"]] == ["Training job", "Job UUID", "Actual usage", "Returned hours"]
    assert all(set(f["labels"]) == {"zh-CN", "zh-TW", "en", "ja"} for f in formatted["facts"])
    assert format_plugin_notice({**message, "source": "plugin:other"}, manifest, "training-core") is None
    broken = {**message, "content": "训练任务 demo（UUID：不合法）已完成。"}
    assert format_plugin_notice(broken, manifest, "training-core") is None
    generic = {**message, "title": "训练任务已开始", "content": f"训练任务 demo（UUID：{uuid}）已开始。"}
    assert format_plugin_notice(generic, manifest, "training-core")["body"] == "已开始。"
