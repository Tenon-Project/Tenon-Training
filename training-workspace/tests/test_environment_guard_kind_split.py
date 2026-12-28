from pathlib import Path
from uuid import uuid4

import json
import jsonschema
import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _payload(action, options=None):
    """构建审批请求载荷的测试辅助函数"""
    return {"action": action, "request_id": str(uuid4()), "draft_hash": "a" * 64,
            "base_revision_id": str(uuid4()), "options": options if options is not None else {}}


def test_host_registered_kind_uses_existing_preset_and_override_precedence(monkeypatch):
    """验证宿主注册类型使用现有预设和覆盖优先级"""
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_guard_contract
    from src.apps.plugin.guard_registration import PluginGuardRuntime, _kind_spec
    from src.apps.core.guard.contracts import Risk, RiskPolicy, ConfirmStrength
    from src.apps.core.guard.services import policy

    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    contract = normalize_api_v2_guard_contract(manifest, plugin_id="training-workspace")
    rt = PluginGuardRuntime("training-workspace", str(ROOT), (), False, {}, {})
    kinds = {d.id: _kind_spec(rt, d) for d in contract.kinds}
    build = kinds["environment_build"]
    change = kinds["environment_change"]
    assert build.scope_kind == change.scope_kind == "system"
    assert build.base_risk == Risk.MEDIUM and change.base_risk == Risk.HIGH
    assert build.grant_match_fields == change.grant_match_fields == ("action", "request_id", "draft_hash", "base_revision_id", "options")
    assert build.default_policy == change.default_policy
    monkeypatch.setattr(policy, "_scope_override", lambda *_args: None)
    monkeypatch.setattr(policy, "get_preset", lambda: "personal")
    ordinary = policy.resolve_policy(build, Risk.MEDIUM, None)
    assert ordinary.outcome == "confirm"
    assert ordinary.confirm_strength == ConfirmStrength.CLICK and not ordinary.step_up_required and not ordinary.mfa_required
    assert policy.resolve_policy(change, Risk.HIGH, None).outcome == "approval"
    monkeypatch.setattr(policy, "get_preset", lambda: "standard")
    standard = policy.resolve_policy(build, Risk.MEDIUM, None)
    assert standard.outcome == "confirm" and standard.confirm_strength == ConfirmStrength.TYPE_PHRASE
    monkeypatch.setattr(policy, "get_preset", lambda: "strict")
    assert policy.resolve_policy(build, Risk.MEDIUM, None).outcome == "approval"
    explicit = RiskPolicy(outcome="confirm", confirm_strength=ConfirmStrength.STEP_UP,
                          step_up_required=True, mfa_required=True)
    monkeypatch.setattr(policy, "_scope_override", lambda *_args: explicit)
    assert policy.resolve_policy(build, Risk.MEDIUM, None) is explicit


def test_build_schema_excludes_active_changes_and_forged_retry_options():
    """验证构建模式排除活跃变更和伪造重试选项"""
    build_schema = json.loads((ROOT / "contracts/guard/environment_build.json").read_text())
    change_schema = json.loads((ROOT / "contracts/guard/environment.json").read_text())
    for p in (_payload("build"), _payload("retry", {"build_id": str(uuid4()), "arch": "x86_64", "number": 1})):
        jsonschema.validate(p, build_schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(p, change_schema)
    for p in (_payload("apply"), _payload("rollback"), _payload("legacy_import"),
              _payload("build", {"apply": True}),
              _payload("retry", {"build_id": str(uuid4()), "arch": "x86_64", "number": 1, "apply": True}),
              _payload("retry", {"build_id": str(uuid4()), "arch": "x86_64", "number": 0})):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(p, build_schema)


@pytest.mark.parametrize("kind,action,options,handler", [
    ("environment_build", "apply", {"build_id": None, "accepted": [], "confirm_partial": False}, "build_change"),
    ("environment_build", "rollback", {"target_id": str(uuid4())}, "build_change"),
    ("environment_build", "legacy_import", {"targets": {"x86_64": str(uuid4())}}, "build_change"),
    ("environment_change", "build", {}, "apply_change"),
    ("environment_change", "retry", {"build_id": str(uuid4()), "arch": "x86_64", "number": 1}, "apply_change"),
    ("environment_change", "build", {}, "build_change"),
    ("environment_build", "retry", {"build_id": str(uuid4()), "arch": "x86_64", "number": 1, "apply": True}, "build_change"),
])
def test_executor_rejects_wrong_kind_or_forged_action_before_getting_plugin(monkeypatch, kind, action, options, handler):
    """验证执行器在获取插件前拒绝错误类型或伪造动作"""
    from src.plugin_sdk import guard
    from importlib import import_module
    from test_manifest_models_state import _effective_manifest

    # 真实插件加载器为装饰器建立所有者命名空间
    _effective_manifest()
    environment_guard = import_module("plugins.training-workspace.backend.environment_guard")
    monkeypatch.setattr(environment_guard, "get_plugin", lambda *_args: pytest.fail("invalid kind reached plugin/executor"))
    ctx = guard.ExecuteContext(str(uuid4()), 1, "plugin:training-workspace/" + kind,
                               _payload(action, options), "hash", 1, (), "idem")
    result = getattr(environment_guard, handler)(ctx)
    assert result.ok is False
