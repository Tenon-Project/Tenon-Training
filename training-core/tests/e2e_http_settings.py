"""Isolated live-HTTP settings that let explicit E2E S3 storage env override install data."""

from __future__ import annotations

import os

S3 = {  # noqa: F405
    **S3,  # noqa: F405
    'ENDPOINT': os.environ['S3_ENDPOINT'],
    'PUBLIC_ENDPOINT': os.environ.get('S3_PUBLIC_ENDPOINT', os.environ['S3_ENDPOINT']),
    'ACCESS_KEY': os.environ['S3_ACCESS_KEY'],
    'SECRET_KEY': os.environ['S3_SECRET_KEY'],
    'BUCKET': os.environ['S3_BUCKET'],
    'SECURE': os.environ.get('S3_SECURE', 'False').lower() == 'true',
    'PUBLIC_SECURE': os.environ.get('S3_PUBLIC_SECURE', os.environ.get('S3_SECURE', 'False')).lower() == 'true',
}
