from __future__ import annotations

import base64


_JPEG_32X32 = base64.b64decode(
    '/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjI4LjEwMAD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYG'
    'BgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABLAAEBAAAAAAAAAAAAAAAAAA'
    'AABwEBAAAAAAAAAAAAAAAAAAAAABABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABEIACAA'
    'IAMBIgACEQADEQD/2gAMAwEAAhEDEQA/AL+AAAAAAAD/2Q=='
)


def minimal_detection_image() -> tuple[str, bytes, str]:
    return 'road-sign.jpg', _JPEG_32X32, 'image/jpeg'


def rectangle_annotation() -> dict[str, object]:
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
