"""Conservative metrics extracted from actual complete framework console records.

No inference from partial progress, setup messages, or missing step information.
Source anchors are the absolute end offsets of complete observable records, making
reconstruction from immutable log chunks deterministic across ingestion retries.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from ..repositories.log_ingest import LogMetricDraft

_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_BOUNDARY = re.compile(rb"\r\n|\n|\r")
_SEPARATOR = re.compile(r"^-{8,}$")
_ROW = re.compile(r"^\|\s*([A-Za-z0-9_.\-/]+)\s*\|\s*(.*?)\s*\|$")
_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_NUM_RE = re.compile(_NUM)
_STEP_RE = re.compile(r"\d{1,19}")
_EVAL_START = re.compile(r"^\[Evaluation\] Running \d+ episodes at step ([\d,]+)$")
_EVAL_BEST = re.compile(r"^\[Evaluation\] New best mean reward: (" + _NUM + r")$")
_EVAL_ROW = re.compile(r"^\[Evaluation\] step=([\d,]+) mean_reward=(" + _NUM + r")(?:\s+.*)?$")
_EPOCH = re.compile(r"^(\d{1,8})/(\d{1,8})$")
_GPU_MEMORY = re.compile(r"\d+(?:\.\d+)?[KMGTP]?B?", re.I)
_YOLO_LOSSES = frozenset({"box_loss", "cls_loss", "dfl_loss", "l1_loss", "seg_loss", "pose_loss",
                           "kobj_loss", "angle_loss", "rle_loss"})
_SB3_SECTIONS = frozenset({"rollout", "train", "time", "eval"})
_MAX_LINES = 128


@dataclass(frozen=True, slots=True)
class ObservedMetric:
    anchor: int
    draft: LogMetricDraft


def _number(raw: str) -> Decimal | None:
    if len(raw) > 48 or not _NUM_RE.fullmatch(raw):
        return None
    try:
        val = Decimal(raw).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return val if val.is_finite() and abs(val) < Decimal("1000000000000") else None


def _step(raw: str) -> int | None:
    raw = raw.replace(",", "")
    if not _STEP_RE.fullmatch(raw):
        return None
    value = int(raw)
    return value if value <= 2**63 - 1 else None


def parse_framework_metrics(data: bytes, *, start_offset: int = 0) -> tuple[ObservedMetric, ...]:
    """Parse a contiguous stdout window; omit the first line if its start is unknown."""
    result: list[ObservedMetric] = []
    section = ""
    table: dict[str, str] | None = None
    table_lines = 0
    eval_step: int | None = None
    yolo_losses: tuple[str, ...] = ()
    yolo_epoch: int | None = None
    yolo_validation = False
    def add(anchor: int, step: int, name: str, raw: str) -> None:
        value = _number(raw)
        if value is not None:
            result.append(ObservedMetric(anchor, LogMetricDraft(step, name, value)))

    pos = 0
    for boundary in _BOUNDARY.finditer(data):
        raw = data[pos:boundary.start()]
        anchor = start_offset + boundary.end()
        unknown_start = start_offset > 0 and pos == 0
        pos = boundary.end()
        if unknown_start or len(raw) > 4096:
            table = None
            section = ""
            eval_step = None
            yolo_losses = ()
            yolo_epoch = None
            yolo_validation = False
            continue
        text = _ANSI.sub(b"", raw).decode("utf-8", "replace").strip()
        if _SEPARATOR.fullmatch(text):
            if table:
                step = _step(table.get("time/total_timesteps", ""))
                if step is not None and _step(table.get("time/iterations", "")) is not None:
                    for name, number in table.items():
                        if name not in {"time/total_timesteps", "time/iterations"}:
                            add(anchor, step, "sb3/" + name, number)
            table, section, table_lines = {}, "", 0
            continue
        if table is not None:
            row = _ROW.fullmatch(text)
            if row and table_lines < _MAX_LINES:
                table_lines += 1
                name, value = row.groups()
                if name.endswith("/") and not value:
                    section = name[:-1] if name[:-1] in _SB3_SECTIONS else ""
                elif section:
                    table[f"{section}/{name}"] = value
                continue
            table, section = None, ""
        if match := _EVAL_START.fullmatch(text):
            eval_step = _step(match.group(1))
            continue
        if match := _EVAL_BEST.fullmatch(text):
            if eval_step is not None:
                add(anchor, eval_step, "sb3/eval/best_mean_reward", match.group(1))
            eval_step = None
            continue
        if match := _EVAL_ROW.fullmatch(text):
            step = _step(match.group(1))
            if step is not None:
                add(anchor, step, "eval/mean_reward", match.group(2))
            eval_step = None
            continue
        # A following checkpoint/training event invalidates incomplete eval context.
        if text.startswith(("[Checkpoint]", "[Training]", "[Evaluation]")):
            eval_step = None

        words = text.split()
        if len(words) >= 5 and words[0:2] == ["Epoch", "GPU_mem"] and words[-2:] == ["Instances", "Size"]:
            fields = tuple(words[2:-2])
            yolo_losses = fields if fields and set(fields) <= _YOLO_LOSSES else ()
            yolo_validation = False
            yolo_epoch = None
            continue
        if yolo_losses and words and (match := _EPOCH.fullmatch(words[0])):
            epoch, epochs = map(int, match.groups())
            # Every progress update uses the same columns, but only a proven
            # completed epoch is eligible. Do not parse partial batch losses.
            if (not 1 <= epoch <= epochs or "100%" not in text or
                    len(words) < 4 + len(yolo_losses) or not _GPU_MEMORY.fullmatch(words[1])):
                continue
            values = words[2:2 + len(yolo_losses)]
            if any(_number(value) is None for value in values):
                continue
            yolo_epoch = epoch
            yolo_validation = False
            for name, value in zip(yolo_losses, values):
                add(anchor, epoch, "yolo/train/" + name, value)
            continue
        if yolo_epoch is not None and words[:3] == ["Class", "Images", "Instances"] and (
                "mAP50" in text and "mAP50-95" in text):
            yolo_validation = True
            continue
        if yolo_validation and len(words) >= 7 and words[0] == "all":
            values = words[3:7]
            if all(_number(value) is not None and 0 <= _number(value) <= 1 for value in values):
                for name, value in zip(("precision", "recall", "mAP50", "mAP50-95"), values):
                    add(anchor, yolo_epoch, "yolo/val/" + name, value)
                yolo_validation = False
                yolo_epoch = None
    return tuple(result)
