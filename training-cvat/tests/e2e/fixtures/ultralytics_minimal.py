"""端到端测试所需的最小检测图像与标注夹具。

提供一张 32x32 的 JPEG 与一个居中的矩形标注，供真实训练与导入链路复用。
"""

from __future__ import annotations

import base64


_JPEG_32X32 = base64.b64decode(
    '/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjI4LjEwMAD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYG'
    'BgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABLAAEBAAAAAAAAAAAAAAAAAA'
    'AABwEBAAAAAAAAAAAAAAAAAAAAABABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABEIACAA'
    'IAMBIgACEQADEQD/2gAMAwEAAhEDEQA/AL+AAAAAAAD/2Q=='
)


def minimal_detection_image() -> tuple[str, bytes, str]:
    """返回最小检测夹具的文件名、JPEG 字节与内容类型。"""
    return 'road-sign.jpg', _JPEG_32X32, 'image/jpeg'


def rectangle_annotation() -> dict[str, object]:
    """返回仅含一个居中矩形框的 CVAT 标注结构。"""
    return {
        'version': 0,
        'tags': [],
        'tracks': [],
        'shapes': [{
            'type': 'rectangle',
            'frame': 0,
            'label_id': None,
            'points': [6.0, 6.0, 26.0, 26.0],
            'occluded': False,
            'outside': False,
            'z_order': 0,
            'rotation': 0.0,
            'attributes': [],
            'group': 0,
            'source': 'manual',
        }],
    }


__all__ = ('minimal_detection_image', 'rectangle_annotation')
