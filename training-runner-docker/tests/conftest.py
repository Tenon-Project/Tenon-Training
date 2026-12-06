"""Shared fixtures for training-runner-docker tests."""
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
    """Reset every monkey-patchable seam before each test."""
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
        caller_plugin_id="training-scheduler",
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
        def __init__(self):
            self.store: dict[tuple[str, tuple[tuple[str, object], ...]], object] = {}
            self.set_calls: list[tuple[str, tuple[tuple[str, object], ...], object, int]] = []
            self.delete_calls: list[tuple[str, tuple[tuple[str, object], ...]]] = []
            self.add_lock = Lock()

        @staticmethod
        def _key(key):
            return tuple(sorted(dict(key.fields).items()))

        def namespace(self, name):
            outer = self

            class _Namespace:
                def get(self, *, key, default=None):
                    return outer.store.get((name, outer._key(key)), default)

                def set(self, *, key, value, ttl_seconds):
                    normalized = outer._key(key)
                    outer.store[(name, normalized)] = value
                    outer.set_calls.append((name, normalized, value, ttl_seconds))

                def add(self, *, key, value, ttl_seconds):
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
    """Monotonic clock that advances only when test calls tick()."""

    class _Clock:
        def __init__(self):
            self.now = 1_000.0

        def __call__(self):
            return self.now

        def tick(self, seconds: float) -> float:
            self.now += seconds
            return self.now

    return _Clock()


@pytest.fixture
def job_spec_factory():
    from _docker_helpers import make_job_spec
    return make_job_spec


@pytest.fixture
def allocation_factory():
    from _docker_helpers import make_allocation
    return make_allocation
