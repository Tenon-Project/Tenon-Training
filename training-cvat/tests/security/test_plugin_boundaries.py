from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for

import ast
import re
import subprocess
from pathlib import Path

import yaml

PLUGIN_ROOT = plugin_paths_for(__file__).root
BACKEND_ROOT = PLUGIN_ROOT / 'backend'


def _cvat_manifest() -> dict:
    return yaml.safe_load((PLUGIN_ROOT / 'plugin.yaml').read_text(encoding='utf-8'))


def _declared_audit_actions(manifest: dict) -> tuple[str, ...]:
    yaml_actions = tuple(
        str(item.get('action') or '')
        for item in manifest.get('audit_actions') or ()
        if isinstance(item, dict)
    )
    hook_source = (BACKEND_ROOT / 'hooks.py').read_text(encoding='utf-8')
    hook_actions = tuple(re.findall(r"@audit_action\('([^']+)'", hook_source))
    return (*yaml_actions, *hook_actions)


_CORE_REFERENCE = re.compile(r"plugins[.\\/-]training[_-]core")


def _training_core_reference(source: str) -> bool:
    tree = ast.parse(source)
    # Two UI navigation links are data, not cross-plugin Python imports. Only
    # exempt their exact f-string AST when returned through the documented URL
    # field/notification variable. All other module/path references remain banned.
    allowed = set()
    navigation = {
        "connection_settings_url": ast.dump(ast.parse(
            'f"/plugins/training-core/projects/{row.project_id}?tab=settings&settingsGroup=cvat-connections"',
            mode="eval").body),
        "link_url": ast.dump(ast.parse(
            'f"/plugins/training-core/datasets/{dataset_id}?projectId={project_id}"',
            mode="eval").body),
    }
    for node in ast.walk(tree):
        pairs = []
        if isinstance(node, ast.Dict):
            pairs = [(key.value, value) for key, value in zip(node.keys, node.values, strict=True)
                     if isinstance(key, ast.Constant) and isinstance(key.value, str)]
        elif isinstance(node, ast.Assign):
            pairs = [(target.id, node.value) for target in node.targets if isinstance(target, ast.Name)]
        for name, value in pairs:
            if name == "connection_settings_url" and isinstance(value, ast.IfExp):
                value = value.body
            if navigation.get(name) == ast.dump(value):
                allowed.update(id(child) for child in ast.walk(value))
    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        if isinstance(node, ast.ImportFrom) and _CORE_REFERENCE.search(node.module or ""):
            return True
        if isinstance(node, ast.Import) and any(_CORE_REFERENCE.search(alias.name) for alias in node.names):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CORE_REFERENCE.search(node.value):
            return True
    return False


def test_training_core_navigation_data_is_not_a_code_import():
    assert not _training_core_reference(
        'link_url = f"/plugins/training-core/datasets/{dataset_id}?projectId={project_id}"'
    )
    assert _training_core_reference("from plugins.training_core import backend")
    assert _training_core_reference("importlib.import_module('plugins.training-core.backend')")
    assert _training_core_reference("open('/plugins/training-core/backend.py')")
    assert _training_core_reference('importlib.import_module(f"/plugins/training-core/datasets/{dataset_id}?projectId={project_id}")')


def test_backend_uses_only_plugin_sdk_and_local_modules():
    forbidden = {
        'host_apps_import': re.compile(r'^\s*(?:from|import)\s+apps(?:\.|\s)', re.MULTILINE),
        'django_import': re.compile(r'^\s*(?:from|import)\s+django(?:\.|\s)', re.MULTILINE),
        'requests_client': re.compile(r'\brequests\s*\.'),
        'direct_s3': re.compile(r'^\s*(?:from|import)\s+minio(?:\.|\s)', re.MULTILINE),
    }
    findings = []
    for path in sorted(BACKEND_ROOT.rglob('*.py')):
        source = path.read_text(encoding='utf-8')
        for name, pattern in forbidden.items():
            if pattern.search(source):
                findings.append(f'{path.relative_to(PLUGIN_ROOT)}: {name}')
        if _training_core_reference(source):
            findings.append(f'{path.relative_to(PLUGIN_ROOT)}: training_core_internal')
    assert findings == []


def test_models_routes_audits_and_events_are_cvat_domain_scoped():
    manifest = _cvat_manifest()
    assert all(str(item['table']).startswith('cvat_') for item in manifest.get('database_models') or [])
    assert all('cvat' in str(item['path']) or 'connections' in str(item['path']) for item in manifest.get('api_routes') or [])
    actions = _declared_audit_actions(manifest)
    assert actions
    assert all(action.startswith('training.cvat.') for action in actions)


def test_companion_repository_tracks_no_training_cvat_domain_source():
    companion = REPOSITORY_ROOT / 'node'
    assert (companion / 'node_agent').is_dir(), 'node 子模块未初始化，无法校验伴生仓边界'
    result = subprocess.run(
        ['git', '-C', str(companion), 'ls-files'],
        check=True,
        capture_output=True,
        text=True,
    )
    tracked = [line for line in result.stdout.splitlines() if 'training-cvat' in line.lower() or 'training_cvat' in line.lower()]
    assert tracked == []
