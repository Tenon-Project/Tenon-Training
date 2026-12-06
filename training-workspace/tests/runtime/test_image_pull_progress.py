"""R48：``docker pull`` 逐层拉取进度解析器与 FakeStreamingRunner 单测。

验证 ``image_pull_progress`` 模块在不依赖真实 Docker 的情况下，正确解析
``docker pull`` 的 JSON-lines 流：逐层状态机、字节数累计、畸形行容错、
``Already exists`` 不重复计数、最终 downloaded_bytes/total_bytes 一致。

所有样本取自 docker pull 真实输出格式，用 ``FakeStreamingRunner`` 模拟
逐行产出，断言解析器回调与聚合结果，而非依赖真实容器运行时。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest

from workspace_runtime_agent.image_pull_progress import (
    PullLayerProgress,
    PullStreamError,
    aggregate_pull_stream,
    iter_pull_lines,
    parse_pull_line,
)


SAMPLE_PULL_LINES: Final[list[str]] = [
    # 已存在的层，无进度，不应计入下载字节数。
    '{"status":"Already exists","id":"abc123"}\n',
    # 开始拉取新层，报告总字节数。
    '{"status":"Pulling fs layer","id":"def456","progressDetail":{"total":2048}}\n',
    # 等待中，无字节数。
    '{"status":"Waiting","id":"def456"}\n',
    # 下载中，报告 current/total。
    '{"status":"Downloading","id":"def456","progressDetail":{"current":512,"total":2048}}\n',
    # 下载完成，current == total。
    '{"status":"Download complete","id":"def456","progressDetail":{"current":2048,"total":2048}}\n',
    # 提取完成，无字节数。
    '{"status":"Extracting","id":"def456","progressDetail":{"current":2048,"total":2048}}\n',
    '{"status":"Pull complete","id":"def456"}\n',
    # 汇总行，无 id，跳过。
    '{"status":"Status: Downloaded newer image for registry/code-server:latest"}\n',
    "",
    "  \n",
]


class FakeStreamingRunner:
    """逐行产出 pull 流的假 runner，模拟 ``docker pull`` 的 stdout。"""

    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)
        self.consumed: list[str] = []

    def lines(self) -> Iterator[str]:
        """按顺序返回所有行，并记录已消费的内容。"""
        for line in self._lines:
            self.consumed.append(line)
            yield line


def test_parse_pull_line_accepts_downloading_state_with_progress_detail() -> None:
    """Downloading 行正确解析 current/total 字节数。"""
    line = '{"status":"Downloading","id":"def456","progressDetail":{"current":512,"total":2048}}'
    event = parse_pull_line(line)
    assert event is not None
    assert event.layer_id == "def456"
    assert event.status == "Downloading"
    assert event.current_bytes == 512
    assert event.total_bytes == 2048


def test_parse_pull_line_returns_none_for_empty_and_summary_lines() -> None:
    """空行与无 id 的汇总行返回 None，不构成逐层事件。"""
    assert parse_pull_line("") is None
    assert parse_pull_line("   \n") is None
    assert parse_pull_line('{"status":"Status: Image is up to date"}') is None


def test_parse_pull_line_rejects_invalid_status_and_types() -> None:
    """未知状态返回 None（容错汇总行）；非对象、非数字字节数抛 PullStreamError。"""
    assert parse_pull_line('{"status":"Bogus","id":"abc"}') is None
    with pytest.raises(PullStreamError, match="not valid json"):
        parse_pull_line("{not json")
    with pytest.raises(PullStreamError, match="not an object"):
        parse_pull_line('"just a string"')
    with pytest.raises(PullStreamError, match="current_bytes"):
        parse_pull_line(
            '{"status":"Downloading","id":"abc","progressDetail":{"current":-1,"total":10}}'
        )
    with pytest.raises(PullStreamError, match="total_bytes"):
        parse_pull_line(
            '{"status":"Downloading","id":"abc","progressDetail":{"current":1,"total":true}}'
        )


def test_aggregate_pull_stream_accumulates_bytes_only_for_downloading_states() -> None:
    """只累计 Downloading/Download complete 的字节数，Already exists 不计数。"""
    runner = FakeStreamingRunner(SAMPLE_PULL_LINES)
    events: list[PullLayerProgress] = []
    summary = aggregate_pull_stream(runner.lines(), on_progress=events.append)

    assert summary.errors == ()
    # Downloading(512) + Download complete(2048)；Extracting 不计入。
    assert summary.downloaded_bytes == 512 + 2048
    assert summary.total_bytes == 2048 + 2048  # Downloading + Download complete 的 total
    assert "def456" in summary.layers
    assert "abc123" in summary.layers
    assert summary.layers["def456"].status == "Pull complete"
    assert summary.layers["abc123"].status == "Already exists"
    # 汇总行（无 id）不产生事件。
    assert all(event.layer_id in {"abc123", "def456"} for event in events)
    assert len(runner.consumed) == len(SAMPLE_PULL_LINES)


def test_aggregate_pull_stream_tolerates_malformed_lines_and_records_errors() -> None:
    """畸形行记入 errors 不中断流，后续合法行仍被解析。"""
    lines = [
        '{"status":"Downloading","id":"layer-1","progressDetail":{"current":100,"total":200}}',
        "{not valid json",
        '{"status":"Unknown","id":"layer-2"}',
        '{"status":"Download complete","id":"layer-1","progressDetail":{"current":200,"total":200}}',
    ]
    summary = aggregate_pull_stream(lines)

    # 只有畸形 JSON 计入 errors；未知 status 行被容错跳过。
    assert len(summary.errors) == 1
    assert summary.downloaded_bytes == 300  # 100 + 200
    assert summary.total_bytes == 400  # 200 + 200
    assert summary.layers["layer-1"].status == "Download complete"


def test_iter_pull_lines_raises_on_malformed_line_for_strict_consumers() -> None:
    """iter_pull_lines 在畸形行立即抛错，供需要 fail-fast 的调用方使用。"""
    lines = [
        '{"status":"Downloading","id":"abc","progressDetail":{"current":1,"total":2}}',
        "{broken",
    ]
    iterator = iter_pull_lines(lines)
    first = next(iterator)
    assert first.layer_id == "abc"
    with pytest.raises(PullStreamError, match="not valid json"):
        next(iterator)


def test_pull_layer_progress_rejects_invalid_construction() -> None:
    """PullLayerProgress 构造时校验状态与字节数类型。"""
    with pytest.raises(PullStreamError, match="status"):
        PullLayerProgress(
            layer_id="abc",
            status="bogus",
            current_bytes=None,
            total_bytes=None,
            detail={},
        )
    with pytest.raises(PullStreamError, match="layer id"):
        PullLayerProgress(
            layer_id="",
            status="Downloading",
            current_bytes=None,
            total_bytes=None,
            detail={},
        )
    with pytest.raises(PullStreamError, match="current_bytes"):
        PullLayerProgress(
            layer_id="abc",
            status="Downloading",
            current_bytes=-1,
            total_bytes=10,
            detail={},
        )


def test_aggregate_pull_stream_handles_partial_progress_window() -> None:
    """多次 Downloading 事件累计为 current 之和，模拟滚动窗口。"""
    lines = [
        '{"status":"Pulling fs layer","id":"l1","progressDetail":{"total":1024}}',
        '{"status":"Downloading","id":"l1","progressDetail":{"current":256,"total":1024}}',
        '{"status":"Downloading","id":"l1","progressDetail":{"current":768,"total":1024}}',
        '{"status":"Download complete","id":"l1","progressDetail":{"current":1024,"total":1024}}',
    ]
    summary = aggregate_pull_stream(lines)
    # current 会被累加：256 + 768 + 1024 = 2048（按事件流语义）。
    assert summary.downloaded_bytes == 2048
    assert summary.total_bytes == 3072  # 1024 * 3 次 total 累计
    assert summary.layers["l1"].status == "Download complete"
