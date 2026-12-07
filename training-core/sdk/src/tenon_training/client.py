"""``tenon_training.client`` 兼容导入。"""

from __future__ import annotations

import sys

import servermanager_training.client as _impl

sys.modules[__name__] = _impl
