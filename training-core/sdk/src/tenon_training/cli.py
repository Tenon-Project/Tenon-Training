"""``tenon_training.cli`` 兼容入口。"""

from __future__ import annotations

import sys

import servermanager_training.cli as _impl

sys.modules[__name__] = _impl
