"""Agent 优化器子包（原 training-agent-optimizer 插件，2026-12 并入 training-core）。

宿主 Agent 通过插件 Hook ``invoke_operation`` 分派工具调用；工具模块在 core
插件启用时注册、禁用时注销。guard 执行器在导入时把审批重放入口注册进宿主
guard 注册表，因此包导入即完成注册（与合并前的插件行为一致）。
"""

from __future__ import annotations

try:
    from . import hooks as _hooks  # noqa: F401
    if str(__package__ or "").startswith("plugins."):
        from . import guard_handlers as _guard_handlers  # noqa: F401
    else:
        _guard_handlers = None
except ImportError:
    if str(__package__ or "").startswith("plugins."):
        raise
    _hooks = None
    _guard_handlers = None
