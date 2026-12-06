"""插件测试清理列表的覆盖契约。

``training-core`` 的模型表由迁移动态物化，测试清理列表是手写枚举。新增模型
后忘记补进列表会让残留数据跨测试累积，一旦表上有唯一约束就会让后续用例
失败（``TrainingGangExecution.handle`` 已实锤）。

这里把「清理列表必须覆盖全部已注册模型」固化成断言，防止再次漂移。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CORE_CONFTEST = PLUGIN_ROOT / 'tests' / 'conftest.py'


def _registered_model_names() -> set[str]:
    """读取真实的 ``DATABASE_MODELS_BY_NAME`` 注册表键集合。

    此前用正则扫描源码，只匹配双引号形式，导致 5 个以单引号注册的模型
    （``DatasetBlobGrant`` 等）对门禁完全隐形；直接导入注册表不依赖引号风格。
    """
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    return set(DATABASE_MODELS_BY_NAME)


def _cleanup_model_names() -> set[str]:
    """从 conftest 的 model_names 列表提取待清理模型名。"""
    tree = ast.parse(CORE_CONFTEST.read_text(encoding='utf-8'))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        targets = [target for target in node.targets if isinstance(target, ast.Name)]
        if not any(target.id == 'model_names' for target in targets):
            continue
        for element in node.value.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                names.add(element.value)
    return names


def test_cleanup_list_covers_every_registered_model() -> None:
    """每个已注册模型都必须出现在测试清理列表中。"""
    registered = _registered_model_names()
    cleaned = _cleanup_model_names()
    assert registered, '未从 model_definitions 提取到任何已注册模型'
    missing = sorted(registered - cleaned)
    assert not missing, (
        '以下模型未进入 training-core 测试清理列表，残留数据会跨用例累积'
        '并在唯一约束上炸掉后续测试：\n' + '\n'.join(f'  - {name}' for name in missing)
    )


@pytest.mark.parametrize('table', ['TrainingGangExecution'])
def test_gang_execution_is_cleaned_by_scheduler_suite(table: str) -> None:
    """scheduler 套件写入 core 的 gang 表，必须由 scheduler conftest 一并清理。"""
    scheduler_conftest = PLUGIN_ROOT.parent / 'training-scheduler' / 'tests' / 'conftest.py'
    text = scheduler_conftest.read_text(encoding='utf-8')
    assert table in text, (
        f'{table} 由 scheduler 写入 training-core 表；scheduler conftest 未清理它时，'
        '固定 handle 会在后续用例触发 UNIQUE constraint 失败。'
    )
