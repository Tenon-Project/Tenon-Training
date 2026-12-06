"""Tests for backend.services.state_cache."""
from __future__ import annotations

import pytest


def test_save_and_load_prep_state(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_prep_state("h1", {"foo": "bar", "n": 7})
    got = state_cache.load_prep_state("h1")
    assert got == {"foo": "bar", "n": 7}


def test_load_missing_prep_returns_none(in_memory_cache):
    from backend.services import state_cache

    assert state_cache.load_prep_state("never") is None


def test_delete_prep_state_clears(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_prep_state("h1", {"x": 1})
    state_cache.delete_prep_state("h1")
    assert state_cache.load_prep_state("h1") is None


def test_exec_state_round_trip(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_exec_state("e1", {"container_id": "c123", "state": "running"})
    got = state_cache.load_exec_state("e1")
    assert got["container_id"] == "c123"


def test_update_exec_state_merges_fields(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_exec_state("e1", {"container_id": "c123", "last_known_state": "running"})
    updated = state_cache.update_exec_state("e1", last_known_state="completed", exit_code=0)
    assert updated["container_id"] == "c123"
    assert updated["last_known_state"] == "completed"
    assert updated["exit_code"] == 0


def test_update_exec_state_returns_none_when_missing(in_memory_cache):
    from backend.services import state_cache

    assert state_cache.update_exec_state("ghost", foo=1) is None


def test_log_offset_defaults_to_zero(in_memory_cache):
    from backend.services import state_cache

    assert state_cache.load_log_offset("e1", "stdout") == 0


def test_log_offset_round_trip(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_log_offset("e1", "stdout", 12345)
    assert state_cache.load_log_offset("e1", "stdout") == 12345


def test_log_offset_negative_rejected(in_memory_cache):
    from backend.services import state_cache

    with pytest.raises(ValueError):
        state_cache.save_log_offset("e1", "stdout", -1)


def test_log_offset_invalid_stream_rejected(in_memory_cache):
    from backend.services import state_cache

    with pytest.raises(ValueError):
        state_cache.save_log_offset("e1", "weird", 1)


def test_delete_log_offsets_clears_both_streams(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_log_offset("e1", "stdout", 10)
    state_cache.save_log_offset("e1", "stderr", 20)
    state_cache.delete_log_offsets("e1")
    assert state_cache.load_log_offset("e1", "stdout") == 0
    assert state_cache.load_log_offset("e1", "stderr") == 0


def test_handle_id_validation_rejects_injection(in_memory_cache):
    from backend.services import state_cache

    with pytest.raises(ValueError):
        state_cache.save_prep_state("../etc/passwd", {})
    with pytest.raises(ValueError):
        state_cache.save_prep_state("h1:evil", {})
    with pytest.raises(ValueError):
        state_cache.save_prep_state("", {})


def test_ttl_applied_to_set_calls(in_memory_cache):
    from backend.services import state_cache

    state_cache.save_prep_state("h1", {"x": 1})
    state_cache.save_exec_state("e1", {"y": 2})
    state_cache.save_log_offset("e1", "stdout", 1)
    writes = {(namespace, fields): ttl for namespace, fields, _value, ttl in in_memory_cache.set_calls}
    assert writes[("prep_state", (("handle_id", "h1"),))] == state_cache.PREP_TTL_SECONDS
    assert writes[("exec_state", (("handle_id", "e1"),))] == state_cache.EXEC_TTL_SECONDS
    assert writes[("log_offset", (("handle_id", "e1"), ("stream", "stdout")))] == state_cache.LOG_OFFSET_TTL_SECONDS


def test_active_index_can_be_replaced_from_authoritative_handles(in_memory_cache):
    from backend.services import state_cache

    state_cache.replace_active_execs(["e2", "e1"])
    assert state_cache.list_active_execs() == ["e1", "e2"]
