"""训练调度插件的可替换运行时测试注入状态。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class SchedulerRuntimeState:
    """仅供训练调度插件自身使用的运行时测试替换点。"""

    filter_visible_job_ids: Callable[..., object] | None = None
    call_training_core: Callable[..., object] | None = None
    publish_event: Callable[..., object] | None = None


scheduler_runtime_state = SchedulerRuntimeState()
