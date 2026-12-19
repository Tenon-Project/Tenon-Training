from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path


FRONTEND_DIR = plugin_paths_for(__file__).root / 'frontend'


def test_wizard_never_contains_raw_api_prefix_or_token_echo():
    source = (FRONTEND_DIR / 'CvatImportWizard.vue').read_text(encoding='utf-8')
    assert '/api/' not in source
    assert 'Authorization' not in source
    assert 'apiToken' not in source
    assert 'cvatEndpoints.projects' in source
    assert 'cvatEndpoints.tasks' in source


def test_wizard_submits_only_strict_import_contract_fields():
    source = (FRONTEND_DIR / 'CvatImportWizard.vue').read_text(encoding='utf-8')
    expected = {
        'connection_id', 'source_kind', 'source_id',
        'template_id', 'dataset_name', 'version',
    }
    for field in expected:
        assert f'{field}:' in source
    assert 'runtime_format_name' not in source
    assert 'entrypoint:' not in source
    assert 'args:' not in source
    assert 'await router.push' in source


def test_endpoint_builder_encodes_every_dynamic_segment():
    source = (FRONTEND_DIR / 'composables' / 'cvatEndpoints.ts').read_text(encoding='utf-8')
    assert 'encodeURIComponent' in source
    assert 'pageSize: 100' in source
    assert 'page_size: 100' not in source
    for endpoint in ('connections', 'connectionTest', 'rotateToken', 'projects', 'tasks', 'imports', 'importDetail'):
        assert f'{endpoint}:' in source
