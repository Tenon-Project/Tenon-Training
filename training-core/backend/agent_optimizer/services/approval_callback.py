"""训练 Agent 写操作的审批恢复兼容导出。

审批恢复已迁移到 ``backend.guard_handlers`` 的 Guard 执行器；本模块不再
提供周期任务轮询入口，只保留重放函数供执行器与测试复用。
"""
from __future__ import annotations

from ..adapters.training_write import execute_approved_operation

__all__ = ["execute_approved_operation"]
