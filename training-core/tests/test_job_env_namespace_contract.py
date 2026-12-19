"""任务环境变量命名约定在 Core 与两个 Runner 之间的契约。

Runner 构建运行环境时丢弃 ``SM_`` 前缀的用户变量，只放行系统变量与调参
超参数；Core 的提交校验与 venv 允许列表对账依赖同一套约定。三处常量各自
手抄时，任何一侧改动都会让「提交放行、运行时静默丢弃」或「试验拿不到
超参数」重新出现，而两侧单测各自通过。这里直接解析各侧源码里的常量，
不导入对方模块。
"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGINS_ROOT = plugin_paths_for(__file__).root.parent
_CORE_MODELS = 'training-core/backend/models.py'
_CORE_SUBMISSION = 'training-core/backend/services/submission_v3.py'
_RUNNER_SPECS = {
    'training-runner-docker': 'training-runner-docker/backend/services/docker_spec.py',
    'training-runner-venv': 'training-runner-venv/backend/services/venv_spec.py',
}


def _resolve(node: ast.expr, resolved: dict[str, object]) -> object:
    """把常量表达式的字面值解出来。

    Args:
        node: 常量赋值右侧的表达式。
        resolved: 同一模块内已解出的常量。

    Returns:
        字符串或字符串元组；无法识别时返回 None。
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return resolved.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items: list[str] = []
        for element in node.elts:
            value = _resolve(element, resolved)
            if not isinstance(value, str):
                return None
            items.append(value)
        return tuple(items)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'frozenset'
        and len(node.args) == 1
    ):
        inner = _resolve(node.args[0], resolved)
        return inner if isinstance(inner, tuple) else None
    return None


def _collect(body: list[ast.stmt], values: dict[str, object], prefix: str = '') -> None:
    """按出现顺序收集模块与类体的常量赋值，类内常量以 ``类名.`` 为前缀。"""
    for node in body:
        if isinstance(node, ast.ClassDef):
            _collect(node.body, values, prefix=f'{prefix}{node.name}.')
            continue
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
            value_node = node.value
        else:
            continue
        if value_node is None:
            continue
        value = _resolve(value_node, values)
        if value is None:
            continue
        for name in names:
            values[f'{prefix}{name}'] = value


def _constants(relative_path: str) -> dict[str, object]:
    """解析模块顶层与类体内的常量赋值。"""
    tree = ast.parse((_PLUGINS_ROOT / relative_path).read_text(encoding='utf-8'))
    values: dict[str, object] = {}
    _collect(tree.body, values)
    return values


def test_hpo_param_prefix_is_identical_across_core_and_runners() -> None:
    """调参超参数前缀三处必须一致，否则试验参数会在某一侧被丢弃。"""
    core = _constants(_CORE_MODELS)
    prefix = core['JobEnvNamespace.HPO_PARAM_PREFIX']
    reserved = core['JobEnvNamespace.RESERVED_PREFIX']
    assert isinstance(prefix, str) and isinstance(reserved, str)
    assert prefix.startswith(reserved)
    for runner, path in _RUNNER_SPECS.items():
        assert _constants(path)['ENV_HPO_PARAM_PREFIX'] == prefix, runner


def test_core_unconditional_venv_env_names_are_always_allowed_by_runner() -> None:
    """Core 对账豁免的系统变量必须是 Runner 强制允许列表的子集。

    Core 多豁免一个 Runner 不放行的变量，该变量会在提交时通过、运行时被节点丢弃。
    """
    core = _constants(_CORE_SUBMISSION)['_VENV_UNCONDITIONAL_ENV_NAMES']
    runner = _constants(_RUNNER_SPECS['training-runner-venv'])['MANDATORY_ENV_ALLOWLIST']
    assert isinstance(core, tuple) and isinstance(runner, tuple)
    assert set(core) <= set(runner)


def test_runner_system_env_keys_never_fall_into_hpo_param_namespace() -> None:
    """Runner 的 HPO 前缀例外不得覆盖任何系统变量。"""
    prefix = _constants(_CORE_MODELS)['JobEnvNamespace.HPO_PARAM_PREFIX']
    assert isinstance(prefix, str)
    for runner, path in _RUNNER_SPECS.items():
        for name, value in _constants(path).items():
            if not name.startswith('ENV_') or not name.endswith('_KEY') or not isinstance(value, str):
                continue
            assert not value.startswith(prefix), f'{runner}.{name}={value}'


def test_runner_env_filter_keeps_hpo_params_and_drops_other_reserved_names() -> None:
    """两个 Runner 的环境拼装对保留前缀的判定必须与 Core 一致。"""
    core = _constants(_CORE_MODELS)
    prefix = core['JobEnvNamespace.HPO_PARAM_PREFIX']
    assert isinstance(prefix, str)
    for runner, path in _RUNNER_SPECS.items():
        tree = ast.parse((_PLUGINS_ROOT / path).read_text(encoding='utf-8'))
        build_env = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == '_build_env'
        )
        guards = [
            node for node in ast.walk(build_env)
            if isinstance(node, ast.If)
            and 'ENV_HPO_PARAM_PREFIX' in ast.dump(node.test)
        ]
        assert len(guards) == 1, f'{runner}._build_env 应恰有一处带超参数例外的保留前缀判定'
        assert 'startswith' in ast.dump(guards[0].test)
