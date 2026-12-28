"""Venv Runner 插件节点回传 action 测试。"""
from __future__ import annotations

import base64
import hashlib
import json

import pytest

from backend.node_actions import handle_output, handle_state_changed
from backend.services import state_cache


def test_output_cursor_survives_window_rollover(monkeypatch):
    """输出窗口滚动后旧游标仍可读，越界游标返回空而不报错。"""
    monkeypatch.setattr(state_cache, "OUTPUT_MAX_BYTES", 6)
    state_cache.append_node_output("req", "stdout", b"abcdef")
    state_cache.append_node_output("req", "stdout", b"gh")
    assert state_cache.read_node_output("req", "stdout", 6) == b"gh"
    assert state_cache.read_node_output("req", "stdout", 8) == b""
    state_cache.append_node_output("req", "stdout", b"ijklmnop")
    assert state_cache.output_window("req", "stdout") == (10, b"klmnop")
    assert state_cache.read_node_output("req", "stdout", 8) == b"klmnop"


class _Cache:
    """插件测试用的声明式缓存命名空间工厂。"""

    def __init__(self) -> None:
        """初始化空存储字典。"""
        self.data: dict[tuple[str, tuple[tuple[str, object], ...]], object] = {}

    @staticmethod
    def _key(key):
        """把声明式键字段排序归一为可哈希标识。"""
        return tuple(sorted(dict(key.fields).items()))

    def namespace(self, name: str):
        """返回指定名称的内存命名空间。"""
        outer = self

        class _Namespace:
            """单命名空间内存视图，供插件缓存 seam 使用。"""

            def get(self, *, key, default=None):
                """按键读取值，缺失时返回默认值。"""
                return outer.data.get((name, outer._key(key)), default)

            def set(self, *, key, value, ttl_seconds):
                """写入值并忽略 TTL。"""
                del ttl_seconds
                outer.data[(name, outer._key(key))] = value

            def delete(self, *, key):
                """按键删除值，缺失时静默忽略。"""
                outer.data.pop((name, outer._key(key)), None)

        return _Namespace()


class _Plugin:
    """记录通用 operation 完成调用。"""

    def __init__(self) -> None:
        """初始化空的完成调用记录列表。"""
        self.calls: list[tuple[object, ...]] = []

    def host_complete_node_operation(
        self,
        actor_context: dict,
        request_id: str,
        status: str,
        result: dict,
        error: str,
    ) -> dict[str, object]:
        """记录 completion。"""
        self.calls.append((actor_context, request_id, status, result, error))
        return {"updated": True, "status": status}


@pytest.fixture(autouse=True)
def isolated_cache():
    """隔离节点输出缓存。"""
    cache = _Cache()
    state_cache.configure_cache_namespace(cache.namespace)
    try:
        yield cache
    finally:
        state_cache.reset_cache_namespace()


def test_state_changed_completes_prepare_operation() -> None:
    """ready 状态应完成 prepare operation。"""
    plugin = _Plugin()
    result = handle_state_changed(plugin, {
        "request_id": "request-1",
        "job_id": "job-1",
        "phase": "prepare",
        "status": "ready",
        "timestamp": 10.5,
    })

    assert result["updated"] is True
    assert plugin.calls[0][2] == "completed"
    assert plugin.calls[0][3]["state"] == "ready"
    assert plugin.calls[0][3]["last_heartbeat_ms"] == 10500


def test_failed_probe_completes_operation_with_failed_workload_result() -> None:
    """探针成功返回失败进程时 operation 应完成，由 monitor 解释进程终态。"""
    plugin = _Plugin()

    handle_state_changed(plugin, {
        "request_id": "request-probe-failed",
        "job_id": "job-1",
        "phase": "probe",
        "status": "failed",
        "exit_code": 1,
    })

    assert plugin.calls[0][2] == "completed"
    assert plugin.calls[0][3]["state"] == "failed"
    assert plugin.calls[0][3]["exit_code"] == 1
    assert plugin.calls[0][3]["ok"] is False


def test_state_changed_rejects_unknown_fields() -> None:
    """节点回传未知字段必须拒绝。"""
    with pytest.raises(ValueError, match="unknown state_changed fields"):
        handle_state_changed(_Plugin(), {
            "request_id": "request-1",
            "phase": "probe",
            "status": "running",
            "unexpected": True,
        })


def test_output_is_owned_by_plugin_cache() -> None:
    """节点输出应写入插件缓存，而不是宿主公共缓存键。"""
    raw = b"line-1\n"
    result = handle_output(_Plugin(), {
        "request_id": "request-1",
        "job_id": "job-1",
        "phase": "launch",
        "stream": "stdout",
        "seq": 0,
        "bytes_b64": base64.b64encode(raw).decode("ascii"),
    })

    assert result["size_bytes"] == len(raw)
    assert state_cache.read_node_output("request-1", "stdout") == raw


def test_output_rejects_invalid_base64() -> None:
    """非法输出编码必须拒绝。"""
    with pytest.raises(ValueError, match="bytes_b64 is invalid"):
        handle_output(_Plugin(), {
            "request_id": "request-1",
            "stream": "stdout",
            "seq": 0,
            "bytes_b64": "not-base64",
        })


def test_code_preparation_result_is_bound_and_cannot_carry_url_or_fake_stage_size():
    """准备阶段结果按进度令牌绑定，且不接受 URL 或伪造的阶段大小。"""
    handle = "dispatch-" + "a" * 64
    proof = "b" * 32
    job = "job-1"
    state_cache.save_prep_state(f"log-{handle}-prepare", {
        "job_id": job, "token_sha256": hashlib.sha256(proof.encode()).hexdigest(),
    })
    events = []

    class Plugin(_Plugin):
        """断言准备阶段日志落盘契约的插件桩。"""

        def call_plugin_api(self, plugin_id, api, job_id, **kwargs):
            """断言日志落盘走 Core 且标记为准备阶段，并记录载荷。"""
            assert (plugin_id, api, job_id) == ("training-core", "training.logs.store_chunk", job)
            assert kwargs["exec_handle_id"] == handle and kwargs["preparation"] is True
            events.append(kwargs)
            return {}

    payload = {"request_id": f"{handle}-prepare", "job_id": job, "progress_token": proof,
               "stage": "code_verified", "phase": "preparation.stage", "stream": "stdout",
               "seq": 0, "size_bytes": 12345}
    plugin = Plugin()
    assert handle_output(plugin, payload) == {"accepted": True}
    text = base64.b64decode(events[-1]["data_base64"]).decode()
    assert json.loads(text.split(" ", 1)[1]) == {"stage": "code_verified", "size_bytes": 12345}
    assert events[-1]["offset"] == 16_000_000
    assert handle_output(plugin, {**payload, "progress_token": "c" * 32}) == {"accepted": False}
    with pytest.raises(ValueError):
        handle_output(plugin, {**payload, "stage": "code_extracted"})
    with pytest.raises(ValueError):
        handle_output(plugin, {**payload, "size_bytes": "https://private.example/?token=secret"})
    with pytest.raises(ValueError):
        handle_output(plugin, {**payload, "url": "https://private.example/?token=secret"})
    failed = {key: val for key, val in payload.items() if key != "size_bytes"}
    failed.update(stage="code_download_failed", stream="stderr")
    assert handle_output(plugin, failed) == {"accepted": True}
    assert events[-1]["stream"] == "stderr" and events[-1]["offset"] == 18_000_000
    assert "private.example" not in str(events)
