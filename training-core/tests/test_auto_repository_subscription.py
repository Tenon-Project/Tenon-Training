"""项目创建事件订阅的声明式装配测试。

自动开通依赖 `training.project.created` 订阅；订阅若没装上，项目创建后不会
有任何仓库开通请求，页面会长期停在空态。

宿主在 modern facade 下 `subscribe_event()` 不注册订阅（`_events_subscribe`
只返回握手信息），真正生效的是 `hooks.py` 里的 `@event(name=...)` 声明，
因此这里验证声明存在且指向自动开通处理函数。
"""
from __future__ import annotations

import re

from pathlib import Path


_HOOKS = Path(__file__).resolve().parents[1] / 'backend' / 'hooks.py'


def test_project_created_event_is_declared() -> None:
    """`training.project.created` 必须以 @event 声明，不能只写 subscribe_event。"""
    source = _HOOKS.read_text(encoding='utf-8')
    block = re.search(
        r'@event\(name="training\.project\.created"\)\s*\ndef\s+(\w+)\([^)]*\):\s*\n(.*?)(?=\n@|\Z)',
        source,
        re.S,
    )
    assert block is not None, 'training.project.created 未用 @event 声明'
    body = block.group(2)
    assert 'auto_repository' in body and 'on_project_created' in body


def test_event_declaration_is_unique() -> None:
    """同一事件不得重复声明，否则投递会重复开通过程。"""
    source = _HOOKS.read_text(encoding='utf-8')
    assert source.count('@event(name="training.project.created")') == 1


def test_merged_manifest_exposes_callable_handler() -> None:
    """合并后的 effective manifest 必须含该事件且 handler 可调用。

    源码正则只能证明「写了装饰器」；HookRegistry 收集/合并若回归，运行时
    仍然收不到事件，页面上表现为项目永远没有仓库。
    """
    from training_core_manifest_utils import effective_manifest

    events = effective_manifest().get('events') or []
    entries = [item for item in events if isinstance(item, dict) and item.get('name') == 'training.project.created']
    assert len(entries) == 1
    handler = entries[0].get('handler')
    assert callable(handler)


def test_auto_repository_has_no_dynamic_subscription() -> None:
    """`subscribe_event` 在 modern facade 下是空操作，不得作为订阅手段。"""
    package = _HOOKS.parent
    for path in package.rglob('*.py'):
        assert "subscribe_event('training.project.created'" not in path.read_text(encoding='utf-8'), path
