"""training-* 插件必须经由真实插件生命周期加载的端到端测试。
(manifest sync → 权限审批 → 沙箱执行 → on_load → hook 注册) 全程不得
出现任何 WARNING 或 ERROR 日志。

这能捕获一整类单元测试无法发现的缺陷：
  * `submit publisher 安装失败: 无权访问危险属性: __dict__` — Python 3.13
    标准库 dataclasses 使用 getattr(cls, '__dict__')，沙箱反射守卫在调用方
    是标准库（而非插件代码）时也误拦截。
  * `worker handler registration denied: 缺少权限: worker.handler` —
    manifest 漏声明 on_load 所需权限。
  * `submit publisher 安装失败: 插件无权直接导入: django.db` — 沙箱导入
    守卫把 django.db 列入 SENSITIVE_INTERNAL_PATHS 时，未考虑持有
    database.* 权限插件的 SAFE_BUSINESS_IMPORTS 豁免。

标准的 ``verify_builtin_plugins_real_enable.py`` 只检查 ``enable_plugin()``
不抛异常——它不检查日志记录。没有本测试，插件可以在「加载成功」的同时
输出 WARNING，掩盖已损坏的功能（publisher 未接线、handler 未注册等）。
"""
from __future__ import annotations

from pathlib import Path

import pytest


PLUGIN_IDS = (
    'training-core',
    'training-runner-docker',
    'training-runner-venv',
)

# 各训练插件在 plugin.yaml 中声明的直接依赖，按启用顺序列出。
# enable_dependencies=True 只按计划启用已满足的依赖，不会把 disabled 的依赖
# 视为已满足；参数化用例之间会 teardown 卸载全部插件，因此需要显式重建链。
# 原 training-scheduler / training-agent-optimizer 已并入 training-core，
# runner 只依赖 core。
PLUGIN_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    'training-core': (),
    'training-runner-docker': ('training-core',),
    'training-runner-venv': ('training-core',),
}


def _effective_manifest(loader, plugin_dir: Path, manifest: dict) -> dict:
    """返回加载器视角的有效 manifest：已加载则直接返回，否则合并类内 hook 定义。"""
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
    """测试体执行前同步全部所需插件的 manifest 并完成权限审批。

    enable_plugin() 会检查数据库记录的审批与依赖链（training-runner-* 需要
    training-core 审批并启用）。transaction=True 的测试会清空 `plugin` 表，
    因此必须按用例（function 作用域）执行——不能用 session 作用域。

    Teardown：卸载本夹具触及的全部插件，既保证用例相互独立，也避免把仍在
    加载的插件的重复调度任务注册泄漏到下游测试文件（如
    test_phase1a_security_matrix.py）。
    """
    # 部分依赖声明了 sensitive cache namespace；测试必须显式提供
    # 宿主所有的加密主密钥，不能依赖其他用例残留的环境变量。
    monkeypatch.setenv('PLUGIN_SECRET_MASTER_KEY', 'test-training-plugin-cache-key')

    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.manager import plugin_manager

    loader = PluginLoader()
    ordered_dirs = [
        'training-core',
        'training-runner-docker',
        'training-runner-venv',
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

    # Teardown：按依赖逆序卸载，清理进程级状态（注册表、调度任务、hook、
    # sys.modules），让后续测试看到干净环境。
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
    """捕获插件生命周期中 loguru 输出的全部 WARNING 及以上级别记录。

    系统使用 loguru（而非标准库 logging），挂标准库 Handler 看不到任何内容。
    这里注册一个把记录写入列表的 loguru sink 并 yield 该列表；teardown 时移除。
    """
    from src.plugin_sdk import Log

    records: list[dict] = []

    def _sink(message):
        record = message.record
        if record['level'].no >= 30:  # WARNING 及以上级别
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
    """判断日志记录是否与目标插件相关，排除 pip 升级提示等良性噪音。"""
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
    """真实管线契约：每个 training-* 插件经完整生命周期加载且不产生任何 WARNING/ERROR 日志。"""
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
