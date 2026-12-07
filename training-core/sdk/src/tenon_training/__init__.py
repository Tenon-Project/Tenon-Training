"""Tenon 训练追踪 SDK 的对外导入名。

实现仍位于 ``servermanager_training``，此处保持 ``tenon_training`` 导入路径与
console script 契约稳定。
"""

from __future__ import annotations

from servermanager_training import *  # noqa: F401,F403
from servermanager_training import __all__  # noqa: F401
