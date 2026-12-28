"""审计项注册契约测试。

write_audit 写入的每个审计动作必须经 @audit_action 注册，否则运行时抛
PluginDefinitionError（API 500）。E85 实证：user_credential_revoked 漏注册
导致 BYOK 撤销接口 500，且 DB 状态已先行落库（用户看到失败但撤销已生效）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"

_WRITE_AUDIT_RE = re.compile(r"write_audit\(\s*[^,\n]+,\s*[\"']([a-z0-9_][a-z0-9_.]*)[\"']")
_AUDIT_ACTION_RE = re.compile(r"@audit_action\(\s*[\"']([a-z0-9_][a-z0-9_.]*)[\"']")


def _collect(pattern: re.Pattern[str]) -> dict[str, set[str]]:
    """按正则扫描 backend 全部源码，汇总命中项及其来源文件名。

    Args:
        pattern: 用于提取审计动作名的预编译正则。

    Returns:
        dict[str, set[str]]: 动作名到出现该动作的源码文件名集合的映射。
    """
    hits: dict[str, set[str]] = {}
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for action in pattern.findall(source):
            hits.setdefault(action, set()).add(path.name)
    return hits


def test_every_write_audit_action_is_registered() -> None:
    """backend 内所有 write_audit 动作必须在 @audit_action 注册表中声明。"""
    written = _collect(_WRITE_AUDIT_RE)
    registered = _collect(_AUDIT_ACTION_RE)
    missing = {action: files for action, files in written.items() if action not in registered}
    assert not missing, f"未注册审计项（write_audit 调用但无 @audit_action 声明）: {missing}"


def test_literal_audit_modules_match_registered_actions() -> None:
    """以 AST 提取字面量 (动作, 模块) 组合，要求 write_audit 写入项全部已注册。

    与正则版互补：这里解析真实调用位置与关键字参数，能发现模块名错配，并顺带
    断言 E85 涉及的具体组合确实被写入过。
    """
    registered = set()
    calls = set()
    for path in BACKEND_ROOT.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "write_audit" not in source and "audit_action" not in source:
            continue
        for call in ast.walk(ast.parse(source)):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name) and call.func.id == "audit_action":
                offset, target = 0, registered
            elif isinstance(call.func, ast.Attribute) and call.func.attr == "write_audit":
                offset, target = 1, calls
            else:
                continue
            keywords = {kw.arg: kw.value for kw in call.keywords}
            action, module = (list(call.args[offset:offset + 2]) + [None, None])[:2]
            action = keywords.get("action", action)
            module = keywords.get("module", module)
            if isinstance(action, ast.Constant) and isinstance(module, ast.Constant):
                target.add((action.value, module.value))
    assert ("training.workspace.inference.user_credential_revoked", "WorkspaceInferenceCredential") in calls
    assert not calls - registered, calls - registered


def test_user_credential_revoked_audit_action_is_registered() -> None:
    """E85 回归：BYOK 撤销审计项必须注册，撤销接口不得 500。"""
    registered = set(_collect(_AUDIT_ACTION_RE))
    assert "training.workspace.inference.user_credential_revoked" in registered
