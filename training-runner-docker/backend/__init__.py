"""TrainingRunnerDocker — Docker 容器训练 runner。

本模块的实际实现拆到 ``runner.py``，``__init__.py`` 仅做导出，以方便后续
添加内部子模块（container_lifecycle / image_pull / log_stream 等）
而无需改 import 路径。
"""
from .runner import TrainingRunnerDocker
from . import hooks as _hooks  # noqa: F401

plugin = TrainingRunnerDocker()

__all__ = ["TrainingRunnerDocker", "plugin"]
