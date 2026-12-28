"""日志脱敏上下文的持久化、恢复与清理回归测试。

覆盖 Runner 重启后恢复脱敏密钥、非法上下文失败关闭、满尺寸密钥分片、
分片缺失时拒绝部分恢复，以及清理幂等与失败可重试等行为。
"""
from datetime import datetime, timezone
from dataclasses import replace
import json

import pytest

from src.tests.runner_secret_store import SecretStore
from backend import event_handlers
from backend.services import log_redaction_context


class Plugin(SecretStore):
    """仅用于测试的插件替身，固定为 training-runner-docker。"""

    plugin_id = "training-runner-docker"


@pytest.fixture(autouse=True)
def clear_memory():
    """每个用例前后清空进程内的脱敏值缓存。"""
    event_handlers._SECRET_REDACTIONS.clear()
    yield
    event_handlers._SECRET_REDACTIONS.clear()


@pytest.mark.parametrize("values", [(), ("token-before-rotation", "tracking-token", "token-before-rotation")])
def test_restart_restores_context_without_resolving_rotated_project_secrets(values):
    """Runner 重启后能从持久化上下文恢复脱敏值，且无需重新解析已轮换的项目密钥。"""
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "execution", values)
    stored = plugin.secret_contexts[(log_redaction_context.NAMESPACE, "execution")]
    assert stored.expires_at > datetime.now(timezone.utc)
    assert (stored.expires_at - datetime.now(timezone.utc)).days <= 8
    event_handlers._SECRET_REDACTIONS.clear()
    assert event_handlers._restore_secret_redactions(plugin, "execution") is True
    assert event_handlers._redact_for_handle("execution", b"token-before-rotation tracking-token") == (
        b"[REDACTED_SECRET]**** **************" if values else b"token-before-rotation tracking-token")
    event_handlers._delete_secret_redactions(plugin, "execution")
    assert plugin.secret_contexts == {}
    assert "execution" not in event_handlers._SECRET_REDACTIONS


@pytest.mark.parametrize("change", ["owner", "handle", "payload", "unavailable"])
def test_invalid_or_missing_context_fails_closed(change):
    """上下文归属、句柄、载荷不匹配或存储不可用时必须失败关闭，不缓存任何脱敏值。"""
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "execution", ("private-canary",))
    event_handlers._SECRET_REDACTIONS.clear()
    if change == "unavailable":
        plugin.secret_contexts.clear()
    else:
        original = plugin.host_resolve_secret
        result = original(log_redaction_context.NAMESPACE, "execution")
        if change == "owner":
            result = replace(result, plugin_id="other-plugin", secret_ref="plugin-secret://other-plugin/execution-log-redactions/execution")
        elif change == "handle":
            result = replace(result, key="other", secret_ref=f"plugin-secret://{plugin.plugin_id}/execution-log-redactions/other")
        else:
            result = replace(result, value=json.dumps({"handle_id": "other", "values": ["private-canary"]}))
        plugin.host_resolve_secret = lambda *_args: result
    assert event_handlers._restore_secret_redactions(plugin, "execution") is False
    assert "execution" not in event_handlers._SECRET_REDACTIONS


@pytest.mark.parametrize("count", [1, 64, 128])
def test_full_size_secrets_are_sharded_without_reducing_supported_secret_size(count):
    """满尺寸脱敏值必须自动分片存储，且每条记录不超过单值上限。"""
    values = tuple(str(index).zfill(2) + "x" * (65536 - 2) for index in range(count))
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "large-execution", values)
    assert len(plugin.secret_contexts) > 2
    assert all(len(item.value.encode("utf-8")) <= 65536 for item in plugin.secret_contexts.values())
    event_handlers._SECRET_REDACTIONS.clear()
    assert log_redaction_context.restore(plugin, "large-execution") == values
    event_handlers._delete_secret_redactions(plugin, "large-execution")
    assert not plugin.secret_contexts


def test_missing_or_changed_part_never_restores_partial_context():
    """分片缺失或被篡改时绝不恢复部分脱敏上下文。"""
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "execution", ("canary",))
    event_handlers._SECRET_REDACTIONS.clear()
    key = (log_redaction_context.NAMESPACE, "execution.part.0")
    original = plugin.secret_contexts.pop(key)
    assert event_handlers._restore_secret_redactions(plugin, "execution") is False
    plugin.secret_contexts[key] = replace(original, value="changed")
    assert event_handlers._restore_secret_redactions(plugin, "execution") is False


def test_cleanup_is_idempotent_and_removes_orphan_parts_without_manifest():
    """清单已丢失时清理仍幂等，并能回收孤儿分片。"""
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "execution", ("x" * 65536,))
    plugin.secret_contexts.pop((log_redaction_context.NAMESPACE, "execution"))
    event_handlers._delete_secret_redactions(plugin, "execution")
    event_handlers._delete_secret_redactions(plugin, "execution")
    assert not plugin.secret_contexts


def test_cleanup_failure_remains_retryable_until_storage_recovers(monkeypatch):
    """清理遇到存储异常时保留上下文并标记可重试，恢复后清理成功。"""
    from src.plugin_sdk.errors import PluginUnavailableError
    plugin = Plugin()
    event_handlers._persist_secret_redactions(plugin, "execution", ("canary",))
    original = plugin.host_delete_secrets
    plugin.host_delete_secrets = lambda *_args: (_ for _ in ()).throw(ConnectionError("private-canary"))
    with pytest.raises(PluginUnavailableError) as captured:
        event_handlers._delete_secret_redactions(plugin, "execution")
    assert captured.value.retryable and "private-canary" not in str(captured.value)
    assert plugin.secret_contexts and "execution" in event_handlers._SECRET_REDACTIONS
    plugin.host_delete_secrets = original
    event_handlers._delete_secret_redactions(plugin, "execution")
    assert not plugin.secret_contexts
