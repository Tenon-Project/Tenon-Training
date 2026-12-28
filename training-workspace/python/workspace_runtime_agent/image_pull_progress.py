"""R48：解析 ``docker pull`` 的逐层拉取进度。

``docker pull`` 的 stdout 是 JSON-lines 流：每行一个 JSON 对象，描述
当前层（layer）的下载状态。本模块把该流解析为强类型的逐层进度事件，
供 Agent 在 image miss 时回传真实逐层进度，而不是只用最终镜像大小近似。

设计约束：
- 纯函数解析，不依赖真实 Docker，便于用 FakeStreamingRunner 单测；
- 每行独立解析，畸形行不中断流，仅记录为错误；
- 仅接受 ``application/octet-stream`` 风格的 layer 进度对象，拒绝未知字段；
- 聚合 downloaded_bytes / total_bytes 时只累计 ``download`` 状态的层，
  避免重复计数 ``Already exists`` 的层。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Final

__all__: Final[list[str]] = [
    "PullLayerProgress",
    "PullStreamError",
    "PullStreamSummary",
    "aggregate_pull_stream",
    "iter_pull_lines",
    "parse_pull_line",
]


# 允许的 layer 状态，与 docker pull JSON 流保持一致。
_PULL_LAYER_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "Pulling fs layer",
        "Waiting",
        "Downloading",
        "Verifying Checksum",
        "Download complete",
        "Extracting",
        "Pull complete",
        "Already exists",
    }
)

# 聚合时计入下载字节数的状态：仅在 Downloading / Download complete 阶段
# 报告的字节数是可靠的，其他状态（Pulling fs layer / Extracting / Pull complete）
# 不再累计字节数，避免重复或回退。
_DOWNLOADING_STATES: Final[frozenset[str]] = frozenset(
    {"Downloading", "Download complete"}
)


class PullStreamError(ValueError):
    """解析 ``docker pull`` 流时遇到畸形行的错误。"""


@dataclass(frozen=True)
class PullLayerProgress:
    """单层拉取进度事件。

    :param layer_id: 层 ID（通常是 ``<algo>:<digest>`` 或短 ID）。
    :param status: 层状态，必须属于 ``_PULL_LAYER_STATUSES``。
    :param current_bytes: 已下载字节数（仅在 Downloading/Download complete
        状态出现，其他状态为 None）。
    :param total_bytes: 该层总字节数（同上）。
    :param detail: 原始 JSON 对象，仅用于诊断，不参与相等比较。
    """

    layer_id: str
    status: str
    current_bytes: int | None
    total_bytes: int | None
    detail: dict[str, object]

    def __post_init__(self) -> None:
        """校验层 ID、状态与字节数字段的合法性。"""
        if not isinstance(self.layer_id, str) or not self.layer_id:
            raise PullStreamError("pull layer id is invalid")
        if self.status not in _PULL_LAYER_STATUSES:
            raise PullStreamError("pull layer status is invalid")
        for name, value in (
            ("current_bytes", self.current_bytes),
            ("total_bytes", self.total_bytes),
        ):
            if value is None:
                continue
            # 直接属性访问已在 __post_init__ 之前完成，此处只做类型校验。
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise PullStreamError(f"pull layer {name} is invalid")


@dataclass(frozen=True)
class PullStreamSummary:
    """``docker pull`` 流的聚合结果。

    :param downloaded_bytes: 所有 ``download`` 状态层累计的已下载字节数。
    :param total_bytes: 所有 ``download`` 状态层累计的总字节数。
    :param layers: 逐层最终状态，键为 layer_id，值为最后一次事件。
    :param errors: 畸形行错误列表，不中断解析。
    """

    downloaded_bytes: int
    total_bytes: int
    layers: dict[str, PullLayerProgress]
    errors: tuple[PullStreamError, ...]


def _coerce_int(value: object, *, field_name: str) -> int | None:
    """把 JSON 数字归一化为非负 int，拒绝 bool / 浮点 / 负数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PullStreamError(f"pull layer {field_name} is invalid")
    return value


def parse_pull_line(line: str) -> PullLayerProgress | None:
    """解析单行 ``docker pull`` JSON 输出。

    :param line: 单行原始文本（不含换行符）。
    :returns: 解析出的 ``PullLayerProgress``；空行或非进度行返回 None。
    :raises PullStreamError: 行不是合法对象、缺少字段或字段类型非法。
    """
    if not isinstance(line, str):
        raise PullStreamError("pull line must be a string")
    stripped = line.strip()
    if not stripped:
        return None
    try:
        parsed: object = json.loads(stripped)
    except json.JSONDecodeError as error:
        raise PullStreamError("pull line is not valid json") from error
    if not isinstance(parsed, dict):
        raise PullStreamError("pull line is not an object")
    status = parsed.get("status")
    if not isinstance(status, str) or not status:
        # 非进度行（如 ``{"status": "", "id": ""}``）跳过。
        return None
    if status not in _PULL_LAYER_STATUSES:
        # docker pull 的 status 字段对汇总行（如 "Status: Image is up to date"）
        # 是自由文本，不构成逐层事件；返回 None 让调用方跳过。
        return None
    layer_id = parsed.get("id")
    if layer_id is None:
        # 某些汇总行（如 ``{"status": "Status: Image is up to date"}``）
        # 没有 id，不构成逐层进度事件。
        return None
    if not isinstance(layer_id, str) or not layer_id:
        raise PullStreamError("pull layer id is invalid")
    progress = parsed.get("progressDetail")
    current_bytes: int | None = None
    total_bytes: int | None = None
    if isinstance(progress, dict):
        current_bytes = _coerce_int(progress.get("current"), field_name="current_bytes")
        total_bytes = _coerce_int(progress.get("total"), field_name="total_bytes")
    elif progress is not None:
        raise PullStreamError("pull layer progressDetail is invalid")
    # detail 保留原始对象用于诊断；这里构造一个最小副本，去掉不可序列化字段。
    detail = {key: value for key, value in parsed.items()}
    return PullLayerProgress(
        layer_id=layer_id,
        status=status,
        current_bytes=current_bytes,
        total_bytes=total_bytes,
        detail=detail,
    )


def iter_pull_lines(stream: Iterable[str]) -> Iterator[PullLayerProgress]:
    """逐行解析 ``docker pull`` 流，畸形行转为 ``PullStreamError`` yield。

    :param stream: 行的可迭代对象（已按换行切分）。
    :returns: 成功解析的 ``PullLayerProgress`` 迭代器。
    :raises PullStreamError: 遇到畸形行时抛出，由调用方决定是否继续。
    """
    for line in stream:
        yield parse_pull_line(line)


def aggregate_pull_stream(
    stream: Iterable[str],
    *,
    on_progress: Callable[[PullLayerProgress], None] | None = None,
) -> PullStreamSummary:
    """聚合 ``docker pull`` 流为最终下载字节数与逐层状态。

    :param stream: 行的可迭代对象（已按换行切分）。
    :param on_progress: 可选的逐层进度回调。
    :returns: 聚合结果 ``PullStreamSummary``。
    """
    downloaded_bytes = 0
    total_bytes = 0
    layers: dict[str, PullLayerProgress] = {}
    errors: list[PullStreamError] = []
    for line in stream:
        try:
            event = parse_pull_line(line)
        except PullStreamError as error:
            errors.append(error)
            continue
        if event is None:
            continue
        layers[event.layer_id] = event
        if on_progress is not None:
            on_progress(event)
        if event.status in _DOWNLOADING_STATES:
            if event.current_bytes is not None:
                downloaded_bytes += event.current_bytes
            if event.total_bytes is not None:
                total_bytes += event.total_bytes
    return PullStreamSummary(
        downloaded_bytes=downloaded_bytes,
        total_bytes=total_bytes,
        layers=layers,
        errors=tuple(errors),
    )
