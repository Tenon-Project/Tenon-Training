from __future__ import annotations

from types import SimpleNamespace

import pytest


POOL_ID = "123e4567-e89b-12d3-a456-426614174000"


def _request(**overrides):
    """构建运行时池策略设置验证的请求数据"""
    values = {
        "allowed_runtime_target_kinds": ["dedicated_hosts"],
        "default_runtime_pool_id": POOL_ID,
        "allow_project_pool_selection": False,
    }
    values.update(overrides)
    return {
        "values": values,
        "changed_keys": sorted(overrides) or ["default_runtime_pool_id"],
        "actor_user_id": 42,
    }


def _install(monkeypatch, *, pool=None):
    """安装设置验证的测试依赖，配置插件桩和运行时宿主"""
    from backend import settings_validation

    selected = pool or {
        "id": POOL_ID,
        "target_kind": "dedicated_hosts",
        "available": True,
        "draining": False,
    }
    plugin = SimpleNamespace(host_get_system_audit_user_id=lambda: 9001)
    host = SimpleNamespace(list_pools=lambda actor: (selected,))
    monkeypatch.setattr(settings_validation, "get_plugin", lambda _plugin_id: plugin)
    monkeypatch.setattr(
        settings_validation,
        "workspace_runtime_host",
        lambda owner: host,
    )


def test_runtime_pool_policy_setting_validator_accepts_matching_available_pool(
    monkeypatch,
):
    """验证运行时池策略设置验证器接受匹配的可用池"""
    from backend.settings_validation import validate_runtime_pool_policy_settings

    _install(monkeypatch)

    assert validate_runtime_pool_policy_settings(_request()) == {"valid": True}


@pytest.mark.parametrize("overrides,message", [
    ({"allowed_runtime_target_kinds": []}, "非空"),
    ({"allowed_runtime_target_kinds": ["dedicated_hosts", "dedicated_hosts"]}, "不重复"),
    ({"allowed_runtime_target_kinds": ["invalid"]}, "合法"),
    ({"default_runtime_pool_id": "not-a-uuid"}, "UUID"),
    ({"allow_project_pool_selection": "yes"}, "布尔"),
])
def test_runtime_pool_policy_setting_validator_rejects_invalid_values(
    monkeypatch,
    overrides,
    message,
):
    """验证运行时池策略设置验证器拒绝无效值"""
    from backend.settings_validation import validate_runtime_pool_policy_settings

    _install(monkeypatch)

    with pytest.raises(ValueError, match=message):
        validate_runtime_pool_policy_settings(_request(**overrides))


def test_runtime_pool_policy_validator_accepts_unconfigured_default_pool(monkeypatch):
    """验证运行时池策略验证器接受未配置的默认池"""
    from backend.settings_validation import validate_runtime_pool_policy_settings

    _install(monkeypatch)

    assert validate_runtime_pool_policy_settings(
        _request(default_runtime_pool_id="")
    ) == {"valid": True}


@pytest.mark.parametrize(
    "target_kind",
    ["panel_local", "dedicated_hosts", "fixed_node", "node_group"],
)
def test_runtime_pool_policy_validator_accepts_each_target_kind(monkeypatch, target_kind):
    """验证运行时池策略验证器接受每种目标类型"""
    from backend.settings_validation import validate_runtime_pool_policy_settings

    _install(
        monkeypatch,
        pool={
            "id": POOL_ID,
            "target_kind": target_kind,
            "available": True,
            "draining": False,
        },
    )

    assert validate_runtime_pool_policy_settings(
        _request(allowed_runtime_target_kinds=[target_kind])
    ) == {"valid": True}


@pytest.mark.parametrize("pool,message", [
    ({"id": POOL_ID, "target_kind": "fixed_node", "available": True, "draining": False}, "类型"),
    ({"id": POOL_ID, "target_kind": "dedicated_hosts", "available": False, "draining": False}, "不可用"),
    ({"id": POOL_ID, "target_kind": "dedicated_hosts", "available": True, "draining": True}, "不可用"),
])
def test_runtime_pool_policy_setting_validator_rejects_mismatched_or_unavailable_pool(
    monkeypatch,
    pool,
    message,
):
    """验证运行时池策略设置验证器拒绝不匹配或不可用池"""
    from backend.settings_validation import validate_runtime_pool_policy_settings

    _install(monkeypatch, pool=pool)

    with pytest.raises(ValueError, match=message):
        validate_runtime_pool_policy_settings(_request())
