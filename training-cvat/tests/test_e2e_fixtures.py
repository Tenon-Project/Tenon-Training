"""端到端夹具的自校验测试。

覆盖最小检测图像的 JPEG 尺寸与标注框边界，以及训练日志探针的双流读取。
"""

from __future__ import annotations

import struct

from e2e.fixtures.ultralytics_minimal import minimal_detection_image, rectangle_annotation
from e2e.test_cvat_dataset_import_e2e import _job_logs


def _jpeg_dimensions(payload: bytes) -> tuple[int, int]:
    """读取测试 JPEG 的 SOF 尺寸，不引入 Pillow 等额外依赖。"""
    index = 2
    while index + 4 <= len(payload):
        if payload[index] != 0xFF:
            index += 1
            continue
        marker = payload[index + 1]
        index += 2
        if marker in {0xD8, 0xD9}:
            continue
        length = struct.unpack(">H", payload[index:index + 2])[0]
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            height, width = struct.unpack(">HH", payload[index + 3:index + 7])
            return width, height
        index += length
    raise AssertionError("测试 JPEG 缺少 SOF 尺寸段")


def test_ultralytics_e2e_fixture_is_large_enough_for_real_training() -> None:
    """验证夹具图像尺寸足够训练，且标注框落在图像边界内。"""
    _filename, payload, _content_type = minimal_detection_image()
    width, height = _jpeg_dimensions(payload)
    points = rectangle_annotation()["shapes"][0]["points"]

    assert width >= 10 and height >= 10
    assert 0 <= points[0] < points[2] <= width
    assert 0 <= points[1] < points[3] <= height


def test_real_training_log_probe_reads_stdout_and_stderr() -> None:
    """验证日志探针分别按 stdout 与 stderr 拉取两路日志。"""
    calls: list[str] = []

    class _Stack:
        """记录 GET 路径并返回固定日志分片的栈替身。"""

        def panel(self, method: str, path: str):
            """校验方法为 GET，记录路径并返回含该路径的分片。"""
            assert method == "GET"
            calls.append(path)
            return {"chunks": [{"text": path}]}

    logs = _job_logs(_Stack(), "job-1")

    assert set(logs) == {"stdout", "stderr"}
    assert calls == [
        "/api/plugins/training-core/jobs/job-1/logs?stream=stdout",
        "/api/plugins/training-core/jobs/job-1/logs?stream=stderr",
    ]
