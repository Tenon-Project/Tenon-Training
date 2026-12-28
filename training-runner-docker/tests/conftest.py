"""training-runner-docker 测试的共享夹具。"""
from __future__ import annotations

import sys
from pathlib import Path
from threading import Lock

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PLUGIN_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture(autouse=True)
def _reset_runner_docker_seams():
    """每个用例前后重置所有可被 monkey-patch 的全局接缝。

    在训练插件调用上下文中依次重置缓存命名空间、事件处理器、监控注册表、
    日志缓冲注册表与派发执行器，避免用例之间互相串扰。
    """
    from backend.services.dispatch_v3 import reset_dispatch_executor
    from backend.services.state_cache import reset_cache_namespace
    from backend.event_handlers import reset_event_handlers, reset_start_monitor
    from backend.services.monitor import reset_registry
    from backend.services.log_buffer_registry import clear as clear_buf_registry
    from src.apps.plugin.core.invocation import (
        InvocationContextManager,
        create_invocation_context,
    )

    invocation = create_invocation_context(
        caller_plugin_id="training-core",
        target_plugin_id="training-runner-docker",
        capability="plugin.api",
        callable_name="training.runner.dispatch.v3",
        actor_user_id=42,
    )
    with InvocationContextManager(invocation):
        reset_cache_namespace()
        reset_event_handlers()
        reset_start_monitor()
        reset_registry()
        clear_buf_registry()
        reset_dispatch_executor()
        yield
        reset_cache_namespace()
        reset_event_handlers()
        reset_start_monitor()
        reset_registry()
        clear_buf_registry()
        reset_dispatch_executor()


@pytest.fixture
def in_memory_cache():
    """提供测试用的声明式缓存命名空间工厂。"""
    from backend.services.state_cache import (
        configure_cache_namespace,
        reset_cache_namespace,
    )

    class _DictCache:
        """记录 set/add/delete 调用的字典缓存，用于替代真实缓存后端。"""

        def __init__(self):
            """初始化存储字典、调用记录与互斥锁。"""
            self.store: dict[tuple[str, tuple[tuple[str, object], ...]], object] = {}
            self.set_calls: list[tuple[str, tuple[tuple[str, object], ...], object, int]] = []
            self.delete_calls: list[tuple[str, tuple[tuple[str, object], ...]]] = []
            self.add_lock = Lock()

        @staticmethod
        def _key(key):
            """把声明式键字段排序归一为可哈希标识。"""
            return tuple(sorted(dict(key.fields).items()))

        def namespace(self, name):
            """返回绑定到指定命名空间的内存缓存视图。"""
            outer = self

            class _Namespace:
                """单命名空间读写视图，写入与删除均被记录。"""

                def get(self, *, key, default=None):
                    """按键读取值，缺失时返回默认值。"""
                    return outer.store.get((name, outer._key(key)), default)

                def set(self, *, key, value, ttl_seconds):
                    """覆盖写入值并记录调用与 TTL。"""
                    normalized = outer._key(key)
                    outer.store[(name, normalized)] = value
                    outer.set_calls.append((name, normalized, value, ttl_seconds))

                def add(self, *, key, value, ttl_seconds):
                    """键不存在时写入并返回 True，否则返回 False。"""
                    normalized = outer._key(key)
                    storage_key = (name, normalized)
                    with outer.add_lock:
                        if storage_key in outer.store:
                            return False
                        outer.store[storage_key] = value
                        outer.set_calls.append(
                            (name, normalized, value, ttl_seconds)
                        )
                        return True

                def delete(self, *, key):
                    """按键删除并记录调用，缺失时静默忽略。"""
                    normalized = outer._key(key)
                    outer.store.pop((name, normalized), None)
                    outer.delete_calls.append((name, normalized))

            return _Namespace()

    cache = _DictCache()
    configure_cache_namespace(cache.namespace)
    # 必须还原：这是进程级全局 seam，不还原会让后续其它插件的测试继续用一个
    # 与真实 DB 脱钩的字典缓存（实测会让 training-scheduler 用例在后续文件里
    # 因状态不一致失败）。
    yield cache
    reset_cache_namespace()


@pytest.fixture
def fake_clock():
    """返回单调时钟替身，仅在测试调用 tick() 时推进。"""

    class _Clock:
        """仅在显式 tick 时推进的单调时钟替身。"""

        def __init__(self):
            """把起始时刻固定为 1000 秒。"""
            self.now = 1_000.0

        def __call__(self):
            """返回当前时刻。"""
            return self.now

        def tick(self, seconds: float) -> float:
            """推进指定秒数并返回新时刻。"""
            self.now += seconds
            return self.now

    return _Clock()


@pytest.fixture
def job_spec_factory():
    """提供构造 docker 作业规格的工厂函数。"""
    from _docker_helpers import make_job_spec
    return make_job_spec


@pytest.fixture
def allocation_factory():
    """提供构造 GPU 分配对象的工厂函数。"""
    from _docker_helpers import make_allocation
    return make_allocation
