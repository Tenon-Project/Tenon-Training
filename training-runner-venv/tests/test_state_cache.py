"""training-runner-venv 后端状态缓存服务（state_cache）单元测试。

覆盖准备态与执行态状态的增删改查、日志偏移量跟踪、句柄标识合法性校验、
各类缓存键的 TTL 策略，以及活跃执行索引的命名空间归属。
"""

from __future__ import annotations

import pytest


def test_prep_crud(in_memory_cache):
    """验证准备态状态的保存、读取与删除构成完整闭环。"""
    from backend.services import state_cache
    state_cache.save_prep_state("h1", {"foo": "bar"})
    assert state_cache.load_prep_state("h1") == {"foo": "bar"}
    state_cache.delete_prep_state("h1")
    assert state_cache.load_prep_state("h1") is None


def test_exec_crud_and_update(in_memory_cache):
    """验证执行态状态写入后可按字段增量更新，删除后读取返回空。"""
    from backend.services import state_cache
    state_cache.save_exec_state("e1", {"process_id": "pid:1", "last_known_state": "running"})
    updated = state_cache.update_exec_state("e1", last_known_state="completed", exit_code=0)
    assert updated["process_id"] == "pid:1"
    assert state_cache.load_exec_state("e1")["exit_code"] == 0
    state_cache.delete_exec_state("e1")
    assert state_cache.load_exec_state("e1") is None


def test_update_missing_returns_none(in_memory_cache):
    """更新不存在的执行态句柄时返回 None，而不抛出异常。"""
    from backend.services import state_cache
    assert state_cache.update_exec_state("ghost", x=1) is None


def test_log_offset_tracking(in_memory_cache):
    """验证日志偏移量的默认值、写入覆盖与按句柄批量清除。"""
    from backend.services import state_cache
    assert state_cache.load_log_offset("e1", "stdout") == 0
    state_cache.save_log_offset("e1", "stdout", 99)
    assert state_cache.load_log_offset("e1", "stdout") == 99
    state_cache.delete_log_offsets("e1")
    assert state_cache.load_log_offset("e1", "stdout") == 0


def test_invalid_log_offset_rejected(in_memory_cache):
    """验证负偏移量与非法流名称被拒绝。"""
    from backend.services import state_cache
    with pytest.raises(ValueError):
        state_cache.save_log_offset("e1", "stdout", -1)
    with pytest.raises(ValueError):
        state_cache.save_log_offset("e1", "weird", 1)


def test_handle_id_validation_rejects_path_traversal(in_memory_cache):
    """验证句柄标识中的路径穿越、空串与含空格取值被拒绝。"""
    from backend.services import state_cache
    for value in ("../etc/passwd", "h1:evil", "", "has space"):
        with pytest.raises(ValueError):
            state_cache.save_prep_state(value, {})


def test_ttl_policies(in_memory_cache):
    """验证准备态 1 小时、执行态与日志偏移量 7 天的 TTL 策略。"""
    from backend.services import state_cache
    state_cache.save_prep_state("h1", {"x": 1})
    state_cache.save_exec_state("e1", {"x": 1})
    state_cache.save_log_offset("e1", "stdout", 1)
    ttl_by_key = {(namespace, fields): ttl for namespace, fields, _value, ttl in in_memory_cache.set_calls}
    assert ttl_by_key[("prep_state", (("handle_id", "h1"),))] == 3600
    assert ttl_by_key[("exec_state", (("handle_id", "e1"),))] == 7 * 24 * 60 * 60
    assert ttl_by_key[("log_offset", (("handle_id", "e1"), ("stream", "stdout")))] == 7 * 24 * 60 * 60


def test_active_execs_use_declared_logical_namespace(in_memory_cache):
    """验证活跃执行索引落在声明的 active_execs 逻辑命名空间下。"""
    from backend.services import state_cache

    state_cache.add_active_exec("e1")
    assert state_cache.list_active_execs() == ["e1"]
    assert in_memory_cache.set_calls[-1][:2] == ("active_execs", (("scope", "active"),))


def test_active_index_can_be_replaced_from_authoritative_handles(in_memory_cache):
    """验证活跃执行索引可由权威句柄列表整体替换并稳定排序。"""
    from backend.services import state_cache

    state_cache.replace_active_execs(["e2", "e1"])
    assert state_cache.list_active_execs() == ["e1", "e2"]
