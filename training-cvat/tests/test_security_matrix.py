"""安全矩阵与帮助文档约束的测试。"""

from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import json
import re
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_training_cvat_security_matrix_covers_release_blockers():
    """验证安全矩阵覆盖 IDOR、SSRF、Secret、归档、幂等、取消与模板。"""
    from scripts.generate_security_matrix import security_matrix

    entries = [item for item in security_matrix(REPOSITORY_ROOT) if str(item['id']).startswith('training_cvat.')]
    assert entries
    coverage = ' '.join(str(value) for item in entries for value in item['must_cover'])
    for requirement in ('IDOR', 'SSRF', 'Secret', '归档', '幂等', '取消', '模板'):
        assert requirement.lower() in coverage.lower()


def test_docsify_help_is_local_markdown_only():
    """验证帮助文档只引用本地 Markdown，不含远程链接、脚本或样式。"""
    import yaml

    manifest = yaml.safe_load((PLUGIN_ROOT / 'plugin.yaml').read_text(encoding='utf-8'))
    assert manifest['docs']['directory'] == 'docs/help'
    for locale in ('zh-CN', 'en-US'):
        directory = PLUGIN_ROOT / 'docs' / 'help' / locale
        readme = (directory / 'README.md').read_text(encoding='utf-8')
        sidebar = (directory / '_sidebar.md').read_text(encoding='utf-8')
        combined = readme + '\n' + sidebar
        assert not re.search(r'https?://|<script|<style|javascript:', combined, re.IGNORECASE)
        assert '![' not in combined
        assert '../' not in sidebar and '](/' not in sidebar
        assert '(README.md)' in sidebar


def test_security_matrix_script_emits_training_cvat_json(capsys):
    """验证矩阵脚本输出含 training-cvat 条目的 JSON。"""
    from scripts.generate_security_matrix import main

    assert main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert any(str(item['id']).startswith('training_cvat.') for item in payload['matrix'])
