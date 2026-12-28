"""存量 V2 持久化日志策略仅能经显式宿主迁移升级到 V3 契约。"""
from importlib import import_module
from pathlib import Path

import pytest
import yaml
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.exceptions import IrreversibleError

from src.apps.plugin.core.realtime_stream_contract import (
    assert_stream_contract_current, persist_stream_contract,
)
from src.apps.plugin.core.realtime_stream_policy import compile_stream_policies, StreamPolicyError
from src.apps.plugin.models import Plugin, PluginStreamAuthorizationContract


PLUGIN_ID = "training-core"
PREVIOUS_MIGRATION = ("plugin", "0036_host_grant_installation")
MIGRATION = "0037_training_log_stream_authorization_contract"
MANIFEST = Path(__file__).resolve().parents[1] / "plugin.yaml"
V2 = frozenset({
    "d648ecfda003cb396c84e49a2d1c7be675e4be9d4e6b96569a94e00ee4eb0092",
    "e4227008b748e412c5d400581fd36d4152e3fd7e25f45d69246947bd8387a4c3",
    "a807a47236f9b0ed645b892faaec06d708f5804aecbb941447834cd10115055b",
    "a7a96e2ba5a7171dbe997d91ad2da0f8aa8443f5cad59f2380647f071699aa27",
    "bb72d1467aa1f260a49191ac39e537e9c3644e387c22043a1cd6b422a12fc840",
})
V3 = frozenset({
    "d648ecfda003cb396c84e49a2d1c7be675e4be9d4e6b96569a94e00ee4eb0092",
    "e4227008b748e412c5d400581fd36d4152e3fd7e25f45d69246947bd8387a4c3",
    "a807a47236f9b0ed645b892faaec06d708f5804aecbb941447834cd10115055b",
    "a7a96e2ba5a7171dbe997d91ad2da0f8aa8443f5cad59f2380647f071699aa27",
    "605026c7351ffb5059469f5584cc69fc73def6431dbfcb6f0920f07f6881b408",
    "fc59be5ea6817b91914026781d60b5d41a5ce0a276332071fee802751fc945dc",
    "d29703c09ee22efffb671fa68750136f38bfaa171ffa14e93a3699ba5abdd493",
    "a154d140091d0d2c6f0a607357fae1a5f364daf406140df8f5789a5050353fe9",
    "e63415a9f1d57b0e7ad04e3eaf22aa21f24f70c0ed8cc6fc0bc50aa785870baa",
})


@pytest.fixture(autouse=True)
def _isolated_historical_plugin_rows(transactional_db, _ensure_training_core_plugin_row):
    """The ordinary training fixture provisions current rows; each migration case needs a historical blank slate."""
    PluginStreamAuthorizationContract.objects.filter(plugin__name=PLUGIN_ID).delete()
    Plugin.objects.filter(name=PLUGIN_ID).delete()


def _policies():
    """从插件清单编译 V2（存量）与 V3（候选）策略并核对指纹集合。"""
    current = yaml.safe_load(MANIFEST.read_text())["stream_authorization"]
    previous_paths = {
        "jobs/<uuid:job_id>/telemetry",
        "experiments/<uuid:experiment_id>/telemetry",
        "projects/<uuid:project_id>/telemetry",
        "users/<positive_int:user_id>/projects-telemetry",
        "jobs/<uuid:job_id>/all",
    }
    old = [dict(rule) for rule in current if rule["path"] in previous_paths]
    for rule in old:
        if rule["path"] == "jobs/<uuid:job_id>/all":
            rule["binding"] = "bound_only"
    def compile_policy(rules):
        return compile_stream_policies(PLUGIN_ID, rules,
            allowed_api_names=frozenset(rule["api"] for rule in rules),
            allowed_lease_owners=frozenset({"training-workspace"}))
    previous, candidate = compile_policy(old), compile_policy(current)
    assert frozenset(previous.contract_fingerprints()) == V2
    assert frozenset(candidate.contract_fingerprints()) == V3
    return previous, candidate


def _migration():
    """导入并构造 0037 迁移对象。"""
    mod = import_module("src.apps.plugin.migrations." + MIGRATION)
    return mod.Migration(MIGRATION, "plugin")


def _apply():
    """在既有测试库上以 0036 历史状态执行真实迁移操作，而非启动时新建契约。"""
    # 使用历史（0036）apps 状态对既有测试库执行真实的 Django 迁移操作，
    # 而不是在启动时新建契约。
    migration = _migration()
    previous_state = MigrationExecutor(connection).loader.project_state([PREVIOUS_MIGRATION])
    with connection.schema_editor() as editor:
        migration.apply(previous_state, editor)


def _create_contract(name, fingerprints):
    """创建启用的插件行及其持久化流授权契约，返回 (plugin, row)。"""
    plugin = Plugin.objects.create(name=name, version="1", status="enabled")
    row = PluginStreamAuthorizationContract.objects.create(plugin=plugin, fingerprints=fingerprints)
    return plugin, row


def _unchanged(model_instance, expected):
    """从库中刷新后核对契约指纹仍为期望值（未被迁移触碰）。"""
    model_instance.refresh_from_db()
    assert model_instance.fingerprints == expected


@pytest.mark.django_db(transaction=True)
def test_upgrade_persisted_v2_to_exact_v3_and_deny_rollback():
    """验证 V2 契约经迁移精确升级为 V3、重跑幂等、旧契约拒绝且迁移不可回滚。"""
    old, candidate = _policies()
    plugin = Plugin.objects.create(name=PLUGIN_ID, version="1", status="enabled")
    persist_stream_contract(old)
    before = list(old.contract_fingerprints())
    row = PluginStreamAuthorizationContract.objects.get(plugin=plugin)
    unrelated, other = _create_contract("stream-contract-other", ["a" * 64])
    assert_stream_contract_current(old)

    # 既有的宿主编译器/持久化栅栏会拒绝替换契约。
    with pytest.raises(StreamPolicyError, match="removed or changed"):
        persist_stream_contract(candidate)
    _unchanged(row, before)
    _apply()
    _unchanged(row, sorted(V3))
    _unchanged(other, ["a" * 64])
    assert Plugin.objects.get(pk=plugin.pk).status == "enabled"
    assert Plugin.objects.get(pk=unrelated.pk).status == "enabled"
    assert_stream_contract_current(candidate)
    persist_stream_contract(candidate)  # 真实启动现在接纳精确的候选契约
    _apply()  # 部分部署/重试后重跑迁移无害
    _unchanged(row, sorted(V3))
    with pytest.raises(StreamPolicyError, match="contract changed"):
        assert_stream_contract_current(old)
    with pytest.raises(StreamPolicyError, match="removed or changed"):
        persist_stream_contract(old)

    migration = _migration()
    previous_state = MigrationExecutor(connection).loader.project_state([PREVIOUS_MIGRATION])
    with connection.schema_editor() as editor:
        with pytest.raises(IrreversibleError):
            migration.unapply(previous_state, editor)
    _unchanged(row, sorted(V3))
    _unchanged(other, ["a" * 64])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("existing", [False, True])
def test_fresh_install_does_not_create_or_change_contract(existing):
    """验证全新安装不创建也不改动契约；已存在插件行时同样不触碰。"""
    _, candidate = _policies()
    if existing:
        Plugin.objects.create(name=PLUGIN_ID, version="1", status="enabled")
    _apply()
    assert Plugin.objects.filter(name=PLUGIN_ID).exists() == existing
    assert not PluginStreamAuthorizationContract.objects.filter(plugin__name=PLUGIN_ID).exists()
    if existing:
        persist_stream_contract(candidate)
        assert_stream_contract_current(candidate)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("unexpected", [
    ["bad"],
    sorted(V2) + ["a" * 64],           # 无关的额外受保护规则
    sorted(V2) + [sorted(V2)[0]],      # 重复指纹
    sorted(V2)[1:],                    # 缺失已确立的规则
    sorted(V2 | V3),                   # 新旧哈希混合
    [],
])
def test_unknown_contract_fails_closed_without_touching_any_row(unexpected):
    """验证未知契约指纹使迁移闭锁失败，且不触碰任何已有行。"""
    _policies()
    _plugin, row = _create_contract(PLUGIN_ID, unexpected)
    _other, other = _create_contract("stream-contract-other", ["a" * 64])
    with pytest.raises(RuntimeError):
        _apply()
    _unchanged(row, unexpected)
    _unchanged(other, ["a" * 64])
