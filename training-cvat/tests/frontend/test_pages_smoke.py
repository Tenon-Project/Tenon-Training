from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for

import json
import re
from pathlib import Path


PLUGIN_ROOT = plugin_paths_for(__file__).root
FRONTEND_DIR = PLUGIN_ROOT / 'frontend'


def test_declared_cvat_pages_exist_and_are_vue_sfcs():
    for name in (
        'CvatConnections.vue',
        'CvatImportWizard.vue',
        'CvatImportRuns.vue',
        'CvatImportDetail.vue',
    ):
        source = (FRONTEND_DIR / name).read_text(encoding='utf-8')
        assert re.search(r'<template[\s>]', source)
        assert re.search(r'<script setup lang="ts">', source)
        assert 'import axios' not in source
        assert 'new WebSocket' not in source
        assert '/api/' not in source


def test_dynamic_pages_consume_host_injected_route_props():
    expected_props = {
        'CvatConnections.vue': ('projectId',),
        'CvatImportWizard.vue': ('projectId',),
        'CvatImportRuns.vue': ('projectId',),
        'CvatImportDetail.vue': ('projectId', 'importRunId'),
    }
    for name, props in expected_props.items():
        source = (FRONTEND_DIR / name).read_text(encoding='utf-8')
        assert 'defineProps<' in source
        for prop in props:
            assert f'{prop}: string' in source
        assert 'route.params' not in source


def test_import_runs_has_responsive_card_fallback_for_narrow_viewports():
    source = (FRONTEND_DIR / 'CvatImportRuns.vue').read_text(encoding='utf-8')
    table = (FRONTEND_DIR / 'components' / 'CvatImportRunTable.vue').read_text(encoding='utf-8')
    assert 'import CvatImportRunTable' in source
    assert '<CvatImportRunTable' in source
    for expected in (
        'cvat-runs__mobile-list',
        'cvat-runs__mobile-card',
        'cvat-runs__mobile-meta',
        'cvat-runs__mobile-actions',
        '@media (max-width: 599px)',
        'training_cvat.runs.headers.progress',
    ):
        assert expected in table


def test_mobile_detail_sheets_are_explicit_bottom_full_width_surfaces():
    surfaces = (REPOSITORY_ROOT / 'web_develop/src/styles/surfaces.scss').read_text(encoding='utf-8')
    connections = (FRONTEND_DIR / 'CvatConnections.vue').read_text(encoding='utf-8')
    runs = (FRONTEND_DIR / 'CvatImportRuns.vue').read_text(encoding='utf-8')
    for source, class_name in (
        (connections, 'cvat-details-sheet'),
        (runs, 'cvat-runs__detail-sheet'),
    ):
        assert 'location="bottom"' in source
        assert re.search(rf'class="[^"]*{class_name}[^\"]*sm-bottom-sheet', source)
        assert 'sm-bottom-sheet__surface' in source
    assert '.sm-bottom-sheet .v-overlay__content' in surfaces
    assert 'width: 100%' in surfaces
    assert 'max-width: 100vw' in surfaces


def test_connection_page_never_reads_or_refills_token():
    source = (FRONTEND_DIR / 'CvatConnections.vue').read_text(encoding='utf-8')
    assert 'type="password"' in source
    assert 'token_configured' in source
    assert "token.value = ''" in source
    assert re.search(r'\bconnection\.token\b', source) is None
    assert 'cvatEndpoints.rotateToken' in source


def test_detail_uses_shared_visibility_throttled_backoff_polling_without_fixed_interval():
    source = (FRONTEND_DIR / 'CvatImportDetail.vue').read_text(encoding='utf-8')
    detail = (FRONTEND_DIR / 'composables' / 'useCvatImportDetail.ts').read_text(encoding='utf-8')
    polling = (FRONTEND_DIR / 'composables' / 'useCvatPolling.ts').read_text(encoding='utf-8')
    assert 'useCvatImportDetail(projectId, importRunId)' in source
    assert 'useCvatPolling(() => load(true)' in detail
    assert 'controller?.abort()' in detail
    assert 'onUnmounted(' in detail
    assert 'polling.cancel()' in detail
    assert 'visibilitychange' in polling
    assert 'document.visibilityState' in polling
    assert 'setTimeout' in polling
    assert 'attempt' in polling
    assert 'maxDelayMs' in polling
    assert 'setTimeout' not in source
    assert 'setInterval' not in source
    assert 'setInterval' not in detail
    assert 'setTimeout' not in detail
    assert 'dataset_version_id' in source
    assert 'cancelConfirmDialog' in source
    assert 'window.confirm' not in source
    assert 'datasetVersionId' not in source
    assert 'launchUrl' not in source


def test_detail_uses_a_temporary_wide_screen_facts_drawer_and_keeps_facts_inline_on_phone():
    source = (FRONTEND_DIR / 'CvatImportDetail.vue').read_text(encoding='utf-8')
    assert 'v-navigation-drawer' in source
    assert 'location="right"' in source
    assert 'temporary' in source
    assert 'factsDrawerOpen' in source
    assert 'cvat-detail__mobile-facts' in source
    assert 'cvat-detail__side-column' not in source


def _locale_leaves(value: object, prefix: str = '') -> dict[str, str]:
    if isinstance(value, dict):
        leaves: dict[str, str] = {}
        for key, child in value.items():
            child_prefix = f'{prefix}.{key}' if prefix else key
            leaves.update(_locale_leaves(child, child_prefix))
        return leaves
    assert isinstance(value, str), f'{prefix} must be a localized string'
    return {prefix: value}


def test_cvat_locales_have_identical_non_empty_keys():
    locales = {
        locale: _locale_leaves(json.loads((FRONTEND_DIR / 'i18n' / f'{locale}.json').read_text(encoding='utf-8')))
        for locale in ('zh-CN', 'en', 'en-US')
    }
    assert locales['zh-CN'].keys() == locales['en'].keys() == locales['en-US'].keys()
    for locale, entries in locales.items():
        assert all(value.strip() for value in entries.values()), f'{locale} contains an empty localized value'


def test_cvat_pages_use_plugin_i18n_for_visible_copy():
    for name in ('CvatConnections.vue', 'CvatImportWizard.vue', 'CvatImportRuns.vue', 'CvatImportDetail.vue'):
        source = (FRONTEND_DIR / name).read_text(encoding='utf-8')
        assert 'useCvatI18n' in source
