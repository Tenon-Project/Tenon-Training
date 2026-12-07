"""``tenon_training.frameworks`` 兼容导入。"""

from __future__ import annotations

import sys

import servermanager_training.frameworks as _impl

sys.modules[__name__] = _impl
