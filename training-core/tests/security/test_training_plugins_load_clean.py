"""training-* 插件必须经由真实插件生命周期加载的端到端测试。
(manifest sync → permission approval → sandbox execution → on_load → hook
registration) WITHOUT any WARNING or ERROR log messages.

This catches an entire class of bugs that unit tests cannot:
  * `submit publisher 安装失败: 无权访问危险属性: __dict__` — Python 3.13 stdlib
    dataclasses uses getattr(cls, '__dict__'), which the sandbox reflection
    guard wrongly blocked even when caller was stdlib (not plugin code).
  * `worker handler registration denied: 缺少权限: worker.handler` — manifest
    forgot to declare the permission needed by on_load.
  * `submit publisher 安装失败: 插件无权直接导入: django.db` — sandbox import
    guard listed django.db in SENSITIVE_INTERNAL_PATHS without considering the
    SAFE_BUSINESS_IMPORTS opt-in for plugins with database.* permissions.

The standard `verify_builtin_plugins_real_enable.py` only checks
`enable_plugin()` doesn't raise — it does NOT inspect log records. Without
this test, plugins can load "successfully" while emitting WARNINGs that mask
broken features (publishers not wired, handlers not registered, etc).
"""
from __future__ import annotations

from pathlib import Path

import pytest


PLUGIN_IDS = (
    'training-core',
    'training-agent-optimizer',
    'training-scheduler',
    'training-runner-docker',
    'training-runner-venv',
)

# 各训练插件在 plugin.yaml 中声明的直接依赖，按启用顺序列出。
# enable_dependencies=True 只按计划启用已满足的依赖，不会把 disabled 的依赖
# 视为已满足；参数化用例之间会 teardown 卸载全部插件，因此需要显式重建链。
PLUGIN_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    'training-core': (),
    'training-scheduler': ('training-core',),
    'training-runner-docker': ('training-core', 'training-scheduler'),
    'training-runner-venv': ('training-core', 'training-scheduler'),
    'training-agent-optimizer': ('training-core',),
}


def _effective_manifest(loader, plugin_dir: Path, manifest: dict) -> dict:
    from src.apps.plugin.permissions import get_manifest_permission_names
    from src.plugin_sdk.hook_registry import HookRegistry

    plugin_id = str(manifest['id'])
    loaded = loader.get_loaded_plugin(plugin_id)
    if loaded is not None:
        return loaded['manifest']
    plugin_class = loader._find_plugin_class(
        plugin_id,
        str(plugin_dir / 'backend'),
        manifest,
        sandbox_disabled=bool(manifest.get('disable_sandbox', False)),
        permissions=get_manifest_permission_names(manifest),
    )
    return HookRegistry.merge_with_yaml(
        plugin_class._hook_definitions, manifest, plugin_id
    )


def _prepare_plugin_row(manager, manifest: dict, dir_name: str):
    """写入插件行的审批与协议状态（共享实现见 ``src/tests/plugin_approval``）。"""
    from src.tests.plugin_approval import prepare_plugin_row

    return prepare_plugin_row(manager, manifest, dir_name)


@pytest.fixture
def prepared_training_plugins(db, monkeypatch):
    """Sync every required plugin's manifest + approve permissions before the
    test body. Required because enable_plugin() checks DB-recorded approvals
    and dependency chain (training-runner-* needs training-core +
    training-scheduler approved+enabled). transaction=True tests truncate the
    `plugin` table, so this MUST run per-test (function scope) — not session.

    Teardown: unload all plugins we touched, both to keep tests independent
    AND to avoid polluting downstream test files (e.g. test_phase1a_security_matrix.py)
    with duplicate scheduler-job registrations from a still-loaded plugin.
    """
    # 部分依赖声明了 sensitive cache namespace；测试必须显式提供
    # 宿主所有的加密主密钥，不能依赖其他用例残留的环境变量。
    monkeypatch.setenv('PLUGIN_SECRET_MASTER_KEY', 'test-training-plugin-cache-key')

    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.manager import plugin_manager

    loader = PluginLoader()
    ordered_dirs = [
        'training-core',
        'training-scheduler',
        'training-runner-docker',
        'training-runner-venv',
        'training-agent-optimizer',
    ]
    # 内置插件根可能多嵌套一层分组目录，get_plugins_dir() 只给外置根；
    # 统一用共享定位器遍历全部插件根。
    from src.tests.plugin_approval import resolve_plugin_dir

    # 记录进入本 fixture 时哪些插件已有运行实例；teardown 只还原这一集合，
    # 避免把整个进程留在"全部卸载"状态（后续 HTTP 测试会因此 500）。
    loaded_before = {
        dir_name
        for dir_name in ordered_dirs
        if plugin_manager.registry.get_plugin(dir_name) is not None
    }
    for dir_name in ordered_dirs:
        try:
            plugin_dir = resolve_plugin_dir(dir_name)
        except LookupError:
            continue
        manifest = _effective_manifest(
            loader, plugin_dir, loader.load_manifest(str(plugin_dir))
        )
        _prepare_plugin_row(plugin_manager, manifest, dir_name)

    yield {'plugins_dir': resolve_plugin_dir('training-core').parent, 'loader': loader}

    # Teardown: unload in reverse-dependency order to clean process-level state
    # (registry, scheduler jobs, hooks, sys.modules) so subsequent tests see a
    # clean slate.
    for dir_name in reversed(ordered_dirs):
        try:
            plugin_manager.unload_plugin(dir_name)
        except Exception:
            pass

    # 同会话中其它插件的测试套件仍需要这些运行时。卸载只针对本测试要观察的
    # 生命周期状态，不能把整个进程留在"全部卸载"的状态，否则后续 HTTP 测试
    # 会以 500 报告 "plugin is not loaded"。只还原本 fixture 进入时已加载的
    # 插件，DB status 在本测试中会被刻意改写，不能作为恢复依据。
    #
    # 恢复走完整的 ``unload_plugin``：它同时清理调度器注册表中的 job。
    # 若只用 ``_unload_runtime_plugin``，残留的 job 会让随后的 load 以
    # "调度任务已存在" 报 ERROR。
    for dir_name in reversed(ordered_dirs):
        if dir_name in loaded_before:
            try:
                plugin_manager.unload_plugin(dir_name)
            except Exception:
                pass
    for dir_name in ordered_dirs:
        if dir_name in loaded_before:
            try:
                plugin_manager._loading_plugins.discard(dir_name)
                plugin_manager.load_plugin(dir_name)
            except Exception:
                # 恢复失败不应掩盖本测试的真实断言结果，交由依赖它的用例暴露。
                pass


@pytest.fixture
def captured_logs():
    """Capture all WARNING+ records emitted by loguru during plugin lifecycle.

    The system uses loguru (not stdlib logging), so adding a stdlib Handler
    sees nothing. We register a loguru sink that records into a list and
    yield it; sink is removed in teardown.
    """
    from src.plugin_sdk import Log

    records: list[dict] = []

    def _sink(message):
        record = message.record
        if record['level'].no >= 30:  # WARNING and above
            records.append({
                'level': record['level'].name,
                'name': record['name'] or '',
                'message': record['message'],
            })

    sink_id = Log.add(_sink, level='WARNING')
    try:
        yield records
    finally:
        Log.remove(sink_id)


def _is_relevant(record: dict, plugin_id: str) -> bool:
    msg = record['message']
    name = record['name']
    if plugin_id not in msg and f'plugins.{plugin_id}' not in name:
        return False
    benign_phrases = (
        'pip install --upgrade pip',
        'WARNING: You are using pip version',
    )
    return not any(phrase in msg for phrase in benign_phrases)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('plugin_id', PLUGIN_IDS)
def test_training_plugin_loads_without_warnings(plugin_id, prepared_training_plugins, captured_logs):
    """Real-pipeline contract: every training-* plugin loads through the full
    lifecycle without emitting any WARNING/ERROR log record."""
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.models import Plugin as PluginModel

    # 只 unload 当前 target；依赖（如 training-core 之于 runner-*）保持 enabled，
    # 否则 enable_plugin(target, enable_dependencies=True) 会因 DB 状态非 enabled
    # 而拒绝。fixture 已经把所有 plugin row 准备成 disabled+approved，第一次 test
    # 跑会按依赖顺序激活；后续 test 的依赖已是 enabled。
    try:
        plugin_manager.unload_plugin(plugin_id)
    except Exception:
        pass
    PluginModel.objects.filter(name=plugin_id).update(status='disabled')

    # 依赖必须先处于 enabled：enable_dependencies=True 只按计划启用，不会把
    # disabled 的依赖视为已满足。前一个参数化用例的 teardown 会卸载全部插件
    # 并把 plugin row 留在 disabled；且 register 会把 approved_permissions 收缩
    # 到当前 manifest 审批项的交集，复用同一行时可能已不完整。因此这里重跑
    # _prepare_plugin_row 完整重写审批，再按依赖顺序启用。
    from src.apps.plugin.core.loader import PluginLoader

    dependency_loader = PluginLoader()

    def _resolve_plugin_dir(target_id: str) -> Path:
        """在全部插件根中定位插件目录（共享实现，支持分组嵌套）。"""
        from src.tests.plugin_approval import resolve_plugin_dir

        try:
            return resolve_plugin_dir(target_id)
        except LookupError as exc:
            raise AssertionError(str(exc)) from exc

    for dependency_id in PLUGIN_DEPENDENCIES.get(plugin_id, ()):
        dependency_dir = _resolve_plugin_dir(dependency_id)
        manifest = _effective_manifest(
            dependency_loader, dependency_dir, dependency_loader.load_manifest(str(dependency_dir))
        )
        _prepare_plugin_row(plugin_manager, manifest, dependency_id)
        try:
            plugin_manager.enable_plugin(
                dependency_id,
                confirm_sandbox_disable=True,
                enable_dependencies=False,
            )
        except Exception as exc:
            pytest.fail(
                f'enable dependency {dependency_id!r} for {plugin_id!r} raised: {exc}'
            )

    captured_logs.clear()
    # target 自身同样需要重新审批：上一次 enable 已消费 approved_permissions，
    # 而本用例开头把它重置成了 disabled。
    target_dir = _resolve_plugin_dir(plugin_id)
    target_manifest = _effective_manifest(
        dependency_loader, target_dir, dependency_loader.load_manifest(str(target_dir))
    )
    _prepare_plugin_row(plugin_manager, target_manifest, plugin_id)
    try:
        plugin_manager.enable_plugin(
            plugin_id,
            confirm_sandbox_disable=True,
            enable_dependencies=True,
        )
    except Exception as exc:
        pytest.fail(f'enable_plugin({plugin_id!r}) raised: {exc}')

    relevant = [r for r in captured_logs if _is_relevant(r, plugin_id)]
    if relevant:
        formatted = '\n'.join(f'  [{r["level"]}] {r["name"]}: {r["message"]}' for r in relevant)
        pytest.fail(
            f'Plugin {plugin_id} emitted {len(relevant)} WARNING/ERROR record(s) during real load:\n{formatted}'
        )
