"""训练插件对宿主非侵入式边界的回归测试。"""
from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

from pathlib import Path


def test_host_has_no_training_plugin_domain_leak() -> None:
    """宿主反向依赖或根目录训练测试都必须阻断回归。"""
    from src.apps.plugin.core.boundary_policy import find_plugin_boundary_violations

    repository_root = REPOSITORY_ROOT
    assert (repository_root / 'src' / 'apps').is_dir(), repository_root
    assert find_plugin_boundary_violations(repository_root) == ()


def test_plugin_domain_test_outside_plugin_is_rejected(tmp_path: Path) -> None:
    """领域测试文件名出现在宿主测试树时必须被边界策略识别。"""
    plugin_dir = tmp_path / 'plugins' / 'training-core'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text('id: training-core\ntest_placement: plugin_only\n', encoding='utf-8')
    test_dir = tmp_path / 'tests' / 'e2e'
    test_dir.mkdir(parents=True)
    (test_dir / 'test_training_scenario.py').write_text('def test_case():\n    pass\n', encoding='utf-8')

    from src.apps.plugin.core.boundary_policy import find_plugin_test_placement_violations

    violations = find_plugin_test_placement_violations(tmp_path)
    assert len(violations) == 1
    assert violations[0].plugin_id == 'training-core'


def test_plugin_domain_reference_inside_generic_host_test_is_rejected(tmp_path: Path) -> None:
    """宿主测试即使文件名中性，正文引用具体插件也必须被识别。"""
    plugin_dir = tmp_path / 'plugins' / 'training-core'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text('id: training-core\ntest_placement: plugin_only\n', encoding='utf-8')
    test_dir = tmp_path / 'tests' / 'unit'
    test_dir.mkdir(parents=True)
    (test_dir / 'test_sdk_context.py').write_text(
        "PLUGIN_ID = 'training-core'\n",
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_plugin_test_placement_violations

    violations = find_plugin_test_placement_violations(tmp_path)
    assert len(violations) == 1
    assert violations[0].path == 'tests/unit/test_sdk_context.py'
    assert violations[0].line == 1
    assert violations[0].token == 'training-core'


def test_declared_test_fixture_is_allowed_only_in_host_tests(tmp_path: Path) -> None:
    """通用 SDK 测试夹具不应被当作具体业务插件，但不能泄漏进生产源码。"""
    plugin_dir = tmp_path / 'plugins' / 'sdk-fixture'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text(
        'id: sdk-fixture\ntest_placement: plugin_only\ntest_fixture: true\n',
        encoding='utf-8',
    )
    host_test = tmp_path / 'tests' / 'unit' / 'test_sdk_context.py'
    host_test.parent.mkdir(parents=True)
    host_test.write_text("PLUGIN_ID = 'sdk-fixture'\n", encoding='utf-8')
    host_source = tmp_path / 'apps' / 'core' / 'bad_reference.py'
    host_source.parent.mkdir(parents=True)
    host_source.write_text("PLUGIN_ID = 'sdk-fixture'\n", encoding='utf-8')

    from src.apps.plugin.core.boundary_policy import find_plugin_boundary_violations

    violations = find_plugin_boundary_violations(tmp_path)
    assert [(item.path, item.line, item.token) for item in violations] == [
        ('apps/core/bad_reference.py', 1, 'sdk-fixture'),
    ]


def test_plugin_family_namespace_inside_host_test_is_rejected(tmp_path: Path) -> None:
    """同族插件共享的事件与任务命名空间不得泄漏到宿主测试。"""
    for plugin_id in ('training-core', 'training-runner'):
        plugin_dir = tmp_path / 'plugins' / plugin_id
        plugin_dir.mkdir(parents=True)
        (plugin_dir / 'plugin.yaml').write_text(
            f'id: {plugin_id}\ntest_placement: plugin_only\n',
            encoding='utf-8',
        )
    test_dir = tmp_path / 'tests' / 'unit'
    test_dir.mkdir(parents=True)
    (test_dir / 'test_events.py').write_text(
        "EVENT_NAME = 'training.job.finished'\n",
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_plugin_test_placement_violations

    violations = find_plugin_test_placement_violations(tmp_path)
    assert len(violations) == 1
    assert violations[0].plugin_id == 'training-*'
    assert violations[0].token == 'training.'


def test_single_plugin_neutral_port_prefix_is_not_treated_as_owned_family(tmp_path: Path) -> None:
    """单插件 ID 的通用前缀可用于中性宿主 Port，完整插件 ID 仍必须阻断。"""
    plugin_dir = tmp_path / 'plugins' / 'vcs-forge'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text(
        'id: vcs-forge\ntest_placement: plugin_only\n',
        encoding='utf-8',
    )
    host_dir = tmp_path / 'apps' / 'core'
    host_dir.mkdir(parents=True)
    neutral_port = tmp_path / 'apps' / 'plugin' / 'ports'
    neutral_port.mkdir(parents=True)
    (neutral_port / 'vcs.py').write_text(
        "PORT_NAME = 'vcs.repository.create'\n",
        encoding='utf-8',
    )
    (host_dir / 'consumer.py').write_text(
        "PORT_NAME = 'vcs.repository.create'\n",
        encoding='utf-8',
    )
    (host_dir / 'leak.py').write_text(
        "PLUGIN_ID = 'vcs-forge'\n",
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_host_plugin_boundary_violations

    violations = find_host_plugin_boundary_violations(tmp_path)
    assert [(item.path, item.token) for item in violations] == [
        ('apps/core/leak.py', 'vcs-forge'),
    ]


def test_plugin_runtime_direct_database_import_is_rejected(tmp_path: Path) -> None:
    """插件服务层不得绕过 SDK 直接导入 Django 数据库。"""
    plugin_dir = tmp_path / 'plugins' / 'training-core' / 'backend' / 'services'
    plugin_dir.mkdir(parents=True)
    manifest_path = plugin_dir.parents[1] / 'plugin.yaml'
    manifest_path.write_text('id: training-core\ntest_placement: plugin_only\n', encoding='utf-8')
    (plugin_dir / 'unsafe_service.py').write_text(
        'from django.db import IntegrityError\n',
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_plugin_direct_host_access_violations

    violations = find_plugin_direct_host_access_violations(tmp_path)
    assert len(violations) == 1
    assert violations[0].plugin_id == 'training-core'
    assert violations[0].token == 'from django.db'


def test_host_frontend_and_root_config_domain_leaks_are_rejected(tmp_path: Path) -> None:
    """宿主前端源码与根配置不得硬编码训练插件领域。"""
    plugin_dir = tmp_path / 'plugins' / 'training-core'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text(
        'id: training-core\ntest_placement: plugin_only\n',
        encoding='utf-8',
    )
    sibling_dir = tmp_path / 'plugins' / 'training-runner'
    sibling_dir.mkdir(parents=True)
    (sibling_dir / 'plugin.yaml').write_text(
        'id: training-runner\ntest_placement: plugin_only\n',
        encoding='utf-8',
    )
    frontend_dir = tmp_path / 'web_develop' / 'src' / 'components'
    frontend_dir.mkdir(parents=True)
    (frontend_dir / 'sidebar.vue').write_text(
        "const pluginId = 'training-core'\n",
        encoding='utf-8',
    )
    (tmp_path / '.env.example').write_text(
        'TRAINING_CACHE_TTL=60\n',
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_plugin_boundary_violations

    violations = find_plugin_boundary_violations(tmp_path)
    paths = {item.path for item in violations}
    assert 'web_develop/src/components/sidebar.vue' in paths
    assert '.env.example' in paths


def test_companion_repository_domain_leak_is_rejected(tmp_path: Path) -> None:
    """Node 等伴生仓库中的领域实现也必须由插件目录持有。"""
    service_dir = tmp_path / 'node_agent' / 'services'
    service_dir.mkdir(parents=True)
    (service_dir / 'docker.py').write_text(
        "WORKSPACE_ROOT = '/var/lib/training'\n",
        encoding='utf-8',
    )
    allowed_dir = tmp_path / 'plugins' / 'training-runtime'
    allowed_dir.mkdir(parents=True)
    (allowed_dir / 'handler.py').write_text(
        "PLUGIN_ID = 'training-runtime'\n",
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_repository_family_violations

    violations = find_repository_family_violations(
        tmp_path,
        family='training',
        owner='training-*',
    )
    assert len(violations) == 1
    assert violations[0].path == 'node_agent/services/docker.py'


def test_primary_manifests_drive_companion_repository_scan(tmp_path: Path) -> None:
    """伴生仓库审计必须复用主仓 manifest 声明，不能维护领域白名单。"""
    primary_root = tmp_path / 'panel'
    plugin_dir = primary_root / 'plugins' / 'training-core'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.yaml').write_text(
        'id: training-core\ntest_placement: plugin_only\n',
        encoding='utf-8',
    )
    companion_root = tmp_path / 'node'
    service_dir = companion_root / 'node_agent' / 'services'
    service_dir.mkdir(parents=True)
    (service_dir / 'runner.py').write_text(
        "SAFE_FLAG = 'training_runner'\n",
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_companion_plugin_boundary_violations

    violations = find_companion_plugin_boundary_violations(
        primary_root,
        companion_roots=(companion_root,),
    )

    assert len(violations) == 1
    assert violations[0].plugin_id == 'training-core'
    assert violations[0].path == 'node/node_agent/services/runner.py'


def test_companion_manifest_boundary_tokens_block_neutralized_domain_names(tmp_path: Path) -> None:
    """低层领域名即使不含插件家族前缀，也必须被 companion manifest 阻断。"""
    primary_root = tmp_path / 'panel'
    primary_plugin = primary_root / 'plugins' / 'primary-core'
    primary_plugin.mkdir(parents=True)
    (primary_plugin / 'plugin.yaml').write_text(
        'id: primary-core\ntest_placement: plugin_only\n',
        encoding='utf-8',
    )
    companion_root = tmp_path / 'node'
    node_plugin = companion_root / 'plugins' / 'sample-runtime'
    node_plugin.mkdir(parents=True)
    (node_plugin / 'plugin.json').write_text(
        '{"id":"sample-runtime","boundary_tokens":["sample_runner_flag"]}',
        encoding='utf-8',
    )
    (node_plugin / 'handler.py').write_text(
        'SETTING = "sample_runner_flag"\n',
        encoding='utf-8',
    )
    core_dir = companion_root / 'node_agent' / 'config'
    core_dir.mkdir(parents=True)
    (core_dir / 'loader.py').write_text(
        'DEFAULT = {"sample_runner_flag": False}\n',
        encoding='utf-8',
    )

    from src.apps.plugin.core.boundary_policy import find_companion_plugin_boundary_violations

    violations = find_companion_plugin_boundary_violations(
        primary_root,
        companion_roots=(companion_root,),
    )

    assert len(violations) == 1
    assert violations[0].plugin_id == 'sample-runtime'
    assert violations[0].path == 'node/node_agent/config/loader.py'
    assert violations[0].token == 'sample_runner_flag'


def test_live_companion_node_has_no_training_domain_leak() -> None:
    """Node 子模块存在时必须同步执行真实边界审计。"""
    from src.apps.plugin.core.boundary_policy import find_companion_plugin_boundary_violations

    repository_root = REPOSITORY_ROOT
    companion_root = repository_root / 'node'
    assert (companion_root / 'node_agent').is_dir(), f'node 子模块未初始化: {companion_root}'

    assert find_companion_plugin_boundary_violations(
        repository_root,
        companion_roots=(companion_root,),
    ) == ()
