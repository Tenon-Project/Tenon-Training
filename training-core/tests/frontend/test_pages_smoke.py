"""Frontend Vue file smoke tests.

Ensures every page declared in plugin.yaml ``frontend:`` and ``host_slots:``
exists on disk and has the three SFC blocks expected by the plugin loader.
"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import re
import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root
TESTS_ROOT = PLUGIN_ROOT / 'tests'
FRONTEND_DIR = PLUGIN_ROOT / 'frontend'
tests_root_str = str(TESTS_ROOT)
if tests_root_str not in sys.path:
    sys.path.insert(0, tests_root_str)

from training_core_manifest_utils import effective_manifest

_SFC_TEMPLATE = re.compile(r"<template[\s>]", re.IGNORECASE)
_SFC_SCRIPT = re.compile(r"<script[\s>]", re.IGNORECASE)


def _frontend_source(entry: str) -> str:
    visited = set()
    sources = []

    def read_module(file: Path):
        file = file.resolve()
        if not file.is_relative_to(FRONTEND_DIR.resolve()) or file in visited:
            return
        visited.add(file)
        source = file.read_text(encoding='utf-8')
        sources.append(source)
        for relative in re.findall(r"(?:from\s+|import\s*(?:\(\s*)?)['\"]([^'\"]+)['\"]", source):
            if not relative.startswith('.'):
                continue
            target = file.parent / relative
            candidates = [target, target.with_suffix('.ts'), target.with_suffix('.vue'), target / 'index.ts']
            module = next((candidate for candidate in candidates if candidate.is_file() and candidate.suffix in {'.ts', '.vue'}), None)
            if module:
                read_module(module)

    read_module(FRONTEND_DIR / entry)
    return '\n'.join(sources)


def _manifest():
    return effective_manifest()


def _frontend_entries():
    manifest = _manifest()
    pages = list(manifest.get('frontend') or [])
    return pages


def _host_slot_entries():
    manifest = _manifest()
    return list(manifest.get('host_slots') or [])


def test_all_declared_pages_exist_on_disk():
    missing = []
    for comp in _frontend_entries():
        entry = (comp or {}).get('entry') or ''
        if not entry:
            continue
        path = FRONTEND_DIR / entry
        if not path.exists():
            missing.append(entry)
    assert not missing, f'缺失的前端页面文件: {missing}'


def test_host_slot_components_exist_on_disk():
    missing = []
    for entry in _host_slot_entries():
        comp_path = (entry or {}).get('component_path') or ''
        if not comp_path:
            continue
        # component_path is plugin-root-relative (e.g. "frontend/HostSlots/X.vue")
        path = PLUGIN_ROOT / comp_path
        if not path.exists():
            missing.append(comp_path)
    assert not missing, f'缺失的 host_slot 组件: {missing}'


@pytest.mark.parametrize(
    'page_name',
    [
        'TrainingProjectsList.vue',
        'TrainingProjectDetail.vue',
        'TrainingProjectPoolConfig.vue',
        'TrainingExperimentDetail.vue',
        'TrainingJobSubmit.vue',
        'TrainingJobDetail.vue',
        'TrainingEnvPresetList.vue',
        'TrainingDatasetList.vue',
        'DatasetResourceExplorer.vue',
    ],
)
def test_page_has_template_and_script_blocks(page_name):
    path = FRONTEND_DIR / page_name
    assert path.exists(), f'页面不存在: {page_name}'
    content = path.read_text(encoding='utf-8')
    assert _SFC_TEMPLATE.search(content), f'{page_name} 缺少 <template> 块'
    assert _SFC_SCRIPT.search(content), f'{page_name} 缺少 <script> 块'


def test_job_submit_uses_server_bound_dataset_consumption_profile():
    source = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    endpoints = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')

    assert 'dataset_consumption_profile_id' in source
    assert 'entrypointPreview' in source and 'argsPreview' in source
    assert 'consumptionProfiles' in endpoints
    assert 'dataset_consumption_profile_id: selectedProfileId.value' in source
    assert 'entrypoint: form.value.entrypoint' not in source
    assert 'resolveDatasetVersionPrefill' in source
    assert 'route.query.datasetVersionId' in source
    assert 'training_core.jobSubmit.datasets.prefillUnavailable' in source


def test_env_preset_desktop_detail_uses_a_temporary_theme_safe_side_drawer():
    """P07 桌面详情必须使用可关闭的临时侧拉，而非固定占位布局。"""
    source = _frontend_source('TrainingEnvPresetList.vue')

    assert 'data-test="env-preset-detail-drawer"' in source
    assert '<v-navigation-drawer' in source
    assert 'location="right"' in source
    assert 'temporary' in source
    assert 'width="432"' in source
    assert 'training-envpresets--detail-open' not in source
    assert 'position: fixed;' not in source
    assert 'background: rgb(var(--v-theme-surface));' in source
    assert '.training-envpresets__detail-drawer :deep(.env-preset-versions__header)' in source
    assert 'display: none;' in source


@pytest.mark.parametrize(
    'page_name',
    [
        'TrainingRunList.vue',
        'TrainingRunDetail.vue',
        'TrackingSdkGuide.vue',
        'RunMetricPanel.vue',
    ],
)
def test_tracking_phase_a_frontend_pages_have_template_and_script(page_name):
    path = FRONTEND_DIR / page_name
    assert path.exists(), f'页面不存在: {page_name}'
    content = path.read_text(encoding='utf-8')
    assert _SFC_TEMPLATE.search(content), f'{page_name} 缺少 <template> 块'
    assert _SFC_SCRIPT.search(content), f'{page_name} 缺少 <script> 块'


def test_tracking_phase_a_frontend_pages_use_endpoints_and_i18n():
    list_src = (FRONTEND_DIR / 'TrainingRunList.vue').read_text(encoding='utf-8')
    detail_src = (FRONTEND_DIR / 'TrainingRunDetail.vue').read_text(encoding='utf-8')
    guide_src = (FRONTEND_DIR / 'TrackingSdkGuide.vue').read_text(encoding='utf-8')
    assert 'trainingEndpoints.runSearch.search' in list_src, 'TrainingRunList 必须使用真实 runSearch 分页端点'
    assert 'trainingEndpoints.tracking.runDetail' in detail_src, 'TrainingRunDetail 必须使用 trackingEndpoints 引用'
    assert 'RunMetricPanel' in detail_src, 'TrainingRunDetail 必须挂载 RunMetricPanel 组件'
    panel_src = (FRONTEND_DIR / 'RunMetricPanel.vue').read_text(encoding='utf-8')
    assert 'trainingEndpoints.tracking.runMetrics' in panel_src, 'RunMetricPanel 必须引用指标序列端点'
    assert 'trainingEndpoints.tracking.runMetricNames' in panel_src, 'RunMetricPanel 必须引用指标名端点'
    assert 'trainingEndpoints.tracking.sdkGuide' in guide_src, 'TrackingSdkGuide 必须使用 trackingEndpoints'
    assert 'useTrainingI18n' in list_src and 'useTrainingI18n' in detail_src and 'useTrainingI18n' in guide_src
    assert 'pagedItems' in list_src and '<v-pagination' in list_src, 'TrainingRunList 必须把真实 Run 列表接到可操作分页'
    assert 'parseTrackingRunSearchPage' in list_src and 'serverTotal' in list_src
    assert 'pageSize' in list_src and 'runList.pagination.pageSize' in list_src
    assert 'import axios' not in panel_src
    assert 'new WebSocket' not in list_src and 'new WebSocket' not in detail_src and 'new WebSocket' not in guide_src
    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'runDetail' in endpoints_src and 'runMetrics' in endpoints_src and 'runMetricNames' in endpoints_src and 'sdkGuide' in endpoints_src


def test_phase_b_frontend_panels_exist_and_use_endpoints():
    """前端：UnifiedTimelinePanel / TensorBoardSessionsPanel 存在并使用端点引用。"""
    timeline_src = (FRONTEND_DIR / 'UnifiedTimelinePanel.vue').read_text(encoding='utf-8')
    sessions_src = (FRONTEND_DIR / 'TensorBoardSessionsPanel.vue').read_text(encoding='utf-8')
    assert _SFC_TEMPLATE.search(timeline_src), 'UnifiedTimelinePanel 缺少 <template>'
    assert _SFC_SCRIPT.search(timeline_src), 'UnifiedTimelinePanel 缺少 <script>'
    assert _SFC_TEMPLATE.search(sessions_src), 'TensorBoardSessionsPanel 缺少 <template>'
    assert _SFC_SCRIPT.search(sessions_src), 'TensorBoardSessionsPanel 缺少 <script>'
    assert 'trainingEndpoints.unifiedTimeline' in timeline_src, 'UnifiedTimelinePanel 必须引用 unifiedTimeline 端点'
    assert 'trainingEndpoints.tensorboardSessions' in sessions_src, 'TensorBoardSessionsPanel 必须引用 tensorboardSessions 端点'
    assert 'tensorboardSessions.proxyInfo' in sessions_src, 'TensorBoardSessionsPanel 必须使用 proxy-info 展示真实访问状态'
    assert 'tensorboardSessions.proxyTicket' in sessions_src, 'TensorBoardSessionsPanel 必须通过授权接口签发短期代理票据'
    assert 'tensorboardSessions.ownerUnknown' in sessions_src, 'TensorBoardSessionsPanel 不得向用户回显 owner_user_id'
    assert '#{{ s.owner_user_id }}' not in sessions_src
    assert '<iframe' in sessions_src and 'sandbox="allow-scripts allow-same-origin"' in sessions_src, 'TensorBoard 必须通过受限 iframe 嵌入'
    assert 'useTrainingI18n' in timeline_src and 'useTrainingI18n' in sessions_src
    assert 'import axios' not in timeline_src and 'import axios' not in sessions_src
    assert 'new WebSocket' not in timeline_src and 'new WebSocket' not in sessions_src
    assert 'filterNodeUuid' in timeline_src and 'filterRank' in timeline_src, '统一时间线必须提供节点和 rank 筛选'
    assert 'node_uuid' in timeline_src and 'rank' in timeline_src, '统一时间线事件必须展示节点和 rank 维度'
    assert 'nodeLabel' in timeline_src and 'nodeReference' in timeline_src, '统一时间线不得直接展示节点 UUID'
    assert 'sourceLabel' in timeline_src and 'eventTypeLabel' in timeline_src, '统一时间线来源和事件类型必须经过本地化'

    run_detail = (FRONTEND_DIR / 'TrainingRunDetail.vue').read_text(encoding='utf-8')
    assert 'UnifiedTimelinePanel' in run_detail, 'TrainingRunDetail 必须挂载 UnifiedTimelinePanel'
    assert 'TensorBoardSessionsPanel' in run_detail, 'TrainingRunDetail 必须挂载 TensorBoardSessionsPanel'

    job_detail = _frontend_source('TrainingJobDetail.vue')
    assert 'data-test="job-stage-history"' in job_detail, '任务诊断页必须展示按阶段归并的真实审计历史'
    assert 'trainingEndpoints.jobs.timeline(jobId.value)' in job_detail
    assert 'useJobTimeline' in job_detail

    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'tensorboardSessions' in endpoints_src and 'unifiedTimeline' in endpoints_src


def test_phase_b_frontend_i18n_keys_present():
    """前端：i18n 必须覆盖 tensorboardSessions 与 unifiedTimeline 键。"""
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        content = (FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8')
        assert 'tensorboardSessions' in content, f'{locale} 缺少 tensorboardSessions 键'
        assert 'unifiedTimeline' in content, f'{locale} 缺少 unifiedTimeline 键'
        assert '"stop"' in content or '"stop":' in content, f'{locale} 缺少 stop 键'


def test_phase_c_frontend_pages_exist_and_use_endpoints():
    """前端：TrainingRunSearch / TrainingExperimentReports 存在并使用端点引用。"""
    search_src = (FRONTEND_DIR / 'TrainingRunSearch.vue').read_text(encoding='utf-8')
    reports_src = (FRONTEND_DIR / 'TrainingExperimentReports.vue').read_text(encoding='utf-8')
    assert _SFC_TEMPLATE.search(search_src), 'TrainingRunSearch 缺少 <template>'
    assert _SFC_SCRIPT.search(search_src), 'TrainingRunSearch 缺少 <script>'
    assert _SFC_TEMPLATE.search(reports_src), 'TrainingExperimentReports 缺少 <template>'
    assert _SFC_SCRIPT.search(reports_src), 'TrainingExperimentReports 缺少 <script>'
    assert 'trainingEndpoints.runSearch' in search_src, 'TrainingRunSearch 必须引用 runSearch 端点'
    for required in ('runSearch.count', 'runSearch.parallelCoordinates', 'runSearch.scatter'):
        assert required in search_src, f'TrainingRunSearch 必须调用 {required}'
    assert 'runSearch.structured' in search_src, 'TrainingRunSearch 必须调用 Pydantic 结构化搜索端点'
    for required in (
        'structuredMode',
        'structuredForm.params',
        'structuredForm.metrics',
        'structuredForm.tags',
        'experimentOptions',
        'datasetVersionOptions',
        'modelVersionOptions',
        'registeredModelOptions',
        'datasetVersionIds',
        'registeredModelIds',
    ):
        assert required in search_src, f'TrainingRunSearch 缺少结构化筛选能力: {required}'
    for forbidden in (
        "training_core.runSearch.experimentId', '实验 ID'",
        "training_core.runSearch.datasetVersionIds', '数据集版本 ID'",
        "training_core.runSearch.modelVersionIds', '模型版本 ID'",
        "training_core.runSearch.registeredModelIds', '注册模型 ID'",
    ):
        assert forbidden not in search_src, f'TrainingRunSearch 不得回退为内部 ID 文本输入: {forbidden}'
    assert 'parseModelVersions' in search_src and 'parseRegisteredModels' in search_src
    assert "value: 'like'" in search_src, '结构化筛选必须使用受限 like 通配而非原始正则'
    assert "operator: 'regex'" not in search_src, '结构化筛选不得暴露原始正则操作符'
    assert 'trainingEndpoints.savedViews' in search_src, 'TrainingRunSearch 必须引用 savedViews 端点'
    assert 'statusLabel' in search_src, 'TrainingRunSearch 状态必须经过本地化'
    assert 'training-run-search__toolbar' in search_src, 'TrainingRunSearch 工具栏必须有响应式布局钩子'
    assert '@media (max-width: 600px)' in search_src, 'TrainingRunSearch 必须声明移动端断点'
    assert 'trainingEndpoints.reports' in reports_src, 'TrainingExperimentReports 必须引用 reports 端点'
    assert 'trainingEndpoints.archives' in reports_src, 'TrainingExperimentReports 必须引用 archives 端点'
    assert 'useReportExport' in reports_src and ':download="downloadName"' in reports_src, 'TrainingExperimentReports 必须提供真实快照下载链接'
    assert 'training_core.reportWorkspace.exportAction' in reports_src
    assert 'useTrainingI18n' in search_src and 'useTrainingI18n' in reports_src
    generate_dialog_src = (FRONTEND_DIR / 'components' / 'ReportGenerateDialog.vue').read_text(encoding='utf-8')
    assert 'ReportGenerateDialog' in reports_src and ':run-options="runOptions"' in reports_src
    assert "training_core.reports.formRuns" in generate_dialog_src
    assert "selectedRunIds" in reports_src
    assert "Idempotency-Key" in reports_src
    assert "run_ids_text" not in reports_src
    assert "training_core.reports.formRunIdsPlaceholder" not in reports_src
    assert ":placeholder=\"'run-id-1, run-id-2'\"" not in reports_src
    assert 'import axios' not in search_src and 'import axios' not in reports_src
    assert 'new WebSocket' not in search_src and 'new WebSocket' not in reports_src

    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'runSearch' in endpoints_src, 'trainingEndpoints 必须包含 runSearch'
    for required in ('structured', 'parallelCoordinates', 'scatter', 'count'):
        assert required in endpoints_src, f'trainingEndpoints.runSearch 必须包含 {required}'
    assert 'savedViews' in endpoints_src, 'trainingEndpoints 必须包含 savedViews'
    assert 'comparisonSets' in endpoints_src, 'trainingEndpoints 必须包含 comparisonSets'
    assert 'reports' in endpoints_src, 'trainingEndpoints 必须包含 reports'
    assert 'archives' in endpoints_src, 'trainingEndpoints 必须包含 archives'


def test_phase_c_frontend_i18n_keys_present():
    """前端：i18n 必须覆盖 runSearch 与 reports 键。"""
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        content = (FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8')
        assert 'runSearch' in content, f'{locale} 缺少 runSearch 键'
        assert 'reports' in content, f'{locale} 缺少 reports 键'
        for key in ('structuredMode', 'datasetFilters', 'modelFilters', 'addFilter'):
            assert f'"{key}"' in content, f'{locale} 缺少 runSearch.{key} 键'


def test_phase_d_frontend_page_exists_and_uses_endpoints():
    """前端：TrainingModelRegistry 存在并使用端点引用。"""
    registry_src = (FRONTEND_DIR / 'TrainingModelRegistry.vue').read_text(encoding='utf-8')
    assert _SFC_TEMPLATE.search(registry_src), 'TrainingModelRegistry 缺少 <template>'
    assert _SFC_SCRIPT.search(registry_src), 'TrainingModelRegistry 缺少 <script>'
    assert 'trainingEndpoints.models' in registry_src, 'TrainingModelRegistry 必须引用 models 端点'
    assert 'trainingEndpoints.modelVersions' in registry_src, 'TrainingModelRegistry 必须引用 modelVersions 端点'
    for required in (
        'trainingEndpoints.promotionRequests.list',
        'trainingEndpoints.promotionRequests.approve',
        'trainingEndpoints.promotionRequests.reject',
        'expected_updated_at',
    ):
        assert required in registry_src, f'TrainingModelRegistry 必须接通 {required}'
    assert 'useTrainingI18n' in registry_src
    assert 'import axios' not in registry_src
    assert 'new WebSocket' not in registry_src

    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'models:' in endpoints_src, 'trainingEndpoints 必须包含 models'
    assert 'modelVersions:' in endpoints_src, 'trainingEndpoints 必须包含 modelVersions'
    assert 'modelAliases:' in endpoints_src, 'trainingEndpoints 必须包含 modelAliases'
    assert 'modelSignature:' in endpoints_src, 'trainingEndpoints 必须包含 modelSignature'
    assert 'modelCard:' in endpoints_src, 'trainingEndpoints 必须包含 modelCard'
    assert 'promotionRequests:' in endpoints_src, 'trainingEndpoints 必须包含 promotionRequests'


def test_phase_d_frontend_i18n_keys_present():
    """前端：i18n 必须覆盖 modelRegistry 键。"""
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        content = (FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8')
        assert 'modelRegistry' in content, f'{locale} 缺少 modelRegistry 键'


def test_phase_e_frontend_page_exists_and_uses_endpoints():
    """前端：TrainingHpoStudyList 存在并使用端点引用。"""
    hpo_src = _frontend_source('TrainingHpoStudyList.vue')
    assert _SFC_TEMPLATE.search(hpo_src), 'TrainingHpoStudyList 缺少 <template>'
    assert _SFC_SCRIPT.search(hpo_src), 'TrainingHpoStudyList 缺少 <script>'
    assert 'trainingEndpoints.hpo' in hpo_src, 'TrainingHpoStudyList 必须引用 hpo 端点'
    for operation in ('start', 'pause', 'cancel'):
        assert f'trainingEndpoints.hpo.{operation}(props.projectId,' in hpo_src
    assert 'trainingEndpoints.hpo.detail(item.project_id, item.id)' in hpo_src
    assert 'trainingEndpoints.hpo.trials(scope.project_id, scope.id)' in hpo_src
    assert 'useTrainingI18n' in hpo_src
    assert 'import axios' not in hpo_src
    assert 'new WebSocket' not in hpo_src
    assert 'v-model="detailDrawer"' in hpo_src, 'HPO 详情在桌面端必须由右侧侧拉状态控制'
    assert 'location="right"' in hpo_src and re.search(r'<v-navigation-drawer\b[^>]*\btemporary\b[^>]*\bwidth="680"', hpo_src), 'HPO 桌面详情必须使用右侧临时侧拉'
    assert 'class="hpo-detail__results-grid"' in (FRONTEND_DIR / 'components' / 'HpoStudyDetailPanel.vue').read_text(encoding='utf-8')
    assert 'selectedStudy.value = null' in hpo_src, 'HPO 列表失败时不得残留陈旧详情'
    assert 'search_space_text' not in hpo_src, 'HPO 创建页不得要求用户输入搜索空间 JSON'
    assert 'job_template_text' not in hpo_src, 'HPO 创建页不得要求用户输入任务模板 JSON'
    assert 'toSearchSpaceSpec(parameter)' in hpo_src, 'HPO 参数行必须生成受契约约束的搜索空间'
    assert "count: form.value.gpu_count, kind: 'gpu'" in hpo_src
    assert 'parseHpoStudies' in hpo_src
    assert 'mobileDetailSheet' in hpo_src
    assert 'v-model="detailSheet"' in hpo_src
    assert 'class="sm-bottom-sheet"' in hpo_src
    assert 'training_core.hpo.cancelConfirm' in hpo_src

    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'hpo:' in endpoints_src, 'trainingEndpoints 必须包含 hpo'
    assert "path('projects', projectId, 'hpo-studies', studyId" in endpoints_src


def test_phase_e_frontend_i18n_keys_present():
    """前端：i18n 必须覆盖 hpo 键。"""
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        content = (FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8')
        assert '"hpo"' in content, f'{locale} 缺少 hpo 键'
        for key in ('"searchSpace"', '"parameterTypes"', '"jobConfiguration"', '"trialGpuCount"'):
            assert key in content, f'{locale} 缺少 HPO 结构化表单 i18n 键: {key}'


def test_phase_g_frontend_page_exists_and_uses_endpoints():
    """前端：5 个数据治理页面存在并使用端点引用。"""
    pages = (
        ('DatasetProfilePanel.vue', 'trainingEndpoints.governance'),
        ('DatasetSchemaPanel.vue', 'trainingEndpoints.governance'),
        ('DatasetQualityRules.vue', 'trainingEndpoints.governance'),
        ('DatasetSliceManager.vue', 'trainingEndpoints.governance'),
        ('TrainingLineageGraph.vue', 'trainingEndpoints.governance'),
    )
    for filename, endpoint_ref in pages:
        src = (FRONTEND_DIR / filename).read_text(encoding='utf-8')
        assert _SFC_TEMPLATE.search(src), f'{filename} 缺少 <template>'
        assert _SFC_SCRIPT.search(src), f'{filename} 缺少 <script>'
        assert endpoint_ref in src, f'{filename} 必须引用 governance 端点'
        assert 'useTrainingI18n' in src, f'{filename} 必须使用 useTrainingI18n'
        assert 'import axios' not in src, f'{filename} 不得直接 import axios'
        assert 'new WebSocket' not in src, f'{filename} 不得创建原始 WebSocket'

    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'governance:' in endpoints_src, 'trainingEndpoints 必须包含 governance'
    lineage_src = (FRONTEND_DIR / 'TrainingLineageGraph.vue').read_text(encoding='utf-8')
    for expected in (
        'trainingEndpoints.governance.datasetLineage',
        'trainingEndpoints.governance.modelLineage',
        'metadataSummary(item.metadata_json)',
        'training_core.datasetGovernance.lineage.metadata',
        'training_core.datasetGovernance.lineage.sourceRequired',
        'training_core.datasetGovernance.lineage.nodeOrdinal',
        'training_core.datasetGovernance.lineage.errors.loadFailed',
        'training_core.datasetGovernance.lineage.actions.retry',
    ):
        assert expected in lineage_src
    assert 'v-else-if="loadError"' in lineage_src
    assert 'rgba(var(--v-border-color)' in lineage_src
    assert 'rgba(0, 0, 0' not in lineage_src
    assert 'shortId(' not in lineage_src
    assert '{{ projectId }}' not in lineage_src
    assert 'JSON.stringify(value)' not in lineage_src


def test_phase_g_frontend_i18n_keys_present():
    """前端：i18n 必须覆盖 datasetGovernance 键。"""
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        content = (FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8')
        assert 'datasetGovernance' in content, f'{locale} 缺少 datasetGovernance 键'


def test_legacy_workspace_frontend_pages_and_endpoints_are_removed():
    endpoints_src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'workspaces:' not in endpoints_src
    assert not (FRONTEND_DIR / 'TrainingWorkspaceList.vue').exists()
    assert not (FRONTEND_DIR / 'TrainingWorkspaceDetail.vue').exists()


def test_legacy_workspace_frontend_i18n_keys_are_removed():
    for locale in ('zh-CN.json', 'en-US.json', 'en.json'):
        payload = json.loads((FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8'))
        assert 'workspaces' not in payload.get('training_core', {}), f'{locale} 仍保留旧 workspaces 键'


def _job_log_source() -> str:
    """聚合插件本地日志视图和状态实现，保留真实接线检查。"""
    return '\n'.join((FRONTEND_DIR / name).read_text(encoding='utf-8') for name in (
        'components/LogTail.vue', 'composables/useJobLogs.ts', 'composables/jobLogBuffer.ts',
    ))


def test_log_tail_component_subscribes_to_training_core_owned_stream():
    """前端不得直接耦合 Runner 插件日志流。"""
    log_tail = _job_log_source()
    job_detail = (FRONTEND_DIR / 'TrainingJobDetail.vue').read_text(encoding='utf-8')
    assert 'training-runner-docker' not in job_detail
    assert 'training-runner-venv' not in job_detail
    assert 'hostEndpoints.plugins.streamTicket' not in log_tail
    assert 'trainingEndpoints.jobs.logStreamTicket' in log_tail
    assert 'trainingEndpoints.jobs.logs' in log_tail
    assert "useJobLogs(toRef(props, 'jobId'), toRef(props, 'finished'))" in log_tail
    assert 'jobs/${id}/all' in log_tail
    assert 'new PluginStreamClient(sdk.pluginId, streamId' in log_tail
    assert "transport: 'sse'" in log_tail
    assert 'JobLogBuffer' in log_tail
    assert 'MAX_JOB_LOG_CHARACTERS' in log_tail
    assert 'new EventSource' not in log_tail
    assert 'new WebSocket' not in log_tail


def test_log_tail_uses_server_issued_sse_ticket_url_directly() -> None:
    """SSE ticket 已绑定完整路径，前端不得再次拼接 WS/SSE 路径。"""
    log_tail = _job_log_source()

    assert 'return { url: url.href, expires_at: ticket.expires_at }' in log_tail
    assert 'ticket.stream_id !== localStreamId' in log_tail
    assert 'streamId = `plugin/${sdk.pluginId}/${localStreamId}`' in log_tail
    assert 'localStreamId = `jobs/${id}/all`' in log_tail
    assert 'url.origin !== window.location.origin' in log_tail
    assert 'url.username || url.password || url.hash' in log_tail
    assert "+ '/sse'" not in log_tail


def test_dataset_upload_external_methods_use_host_credentials_not_placeholder_services():
    src = (FRONTEND_DIR / 'components' / 'DatasetUploadDialog.vue').read_text(encoding='utf-8')
    sftp_src = (FRONTEND_DIR / 'components' / 'DatasetSftpCredentials.vue').read_text(encoding='utf-8')
    for value in (src, sftp_src):
        assert re.search(r'\bany\b', value) is None
        assert "toLocaleString('zh-CN'" not in value
        assert "toLocaleDateString('zh-CN'" not in value
        assert 'import axios' not in value
        assert 'new WebSocket' not in value
    for expected in (
        'interface UploadTicket',
        'interface DirectoryChunk',
        'interface CommitUploadPayload',
        'useTrainingI18n',
        'value="sftp"',
        'value="git"',
        'DatasetSftpCredentials',
        'trainingEndpoints.datasets.prepareUpload',
        'trainingEndpoints.datasets.commitUpload',
        'trainingEndpoints.datasets.sftpStatus',
        'trainingEndpoints.datasets.sftpCommit',
        'training_core.datasetUpload.actions.uploadAndSubmit',
        'submissionError.value = errorMessage(err)',
        'trainingEndpoints.datasets.availability',
    ):
        assert expected in src
    for expected in (
        'expiresInSeconds',
        'terminalCommand',
        'training_core.datasetUpload.sftp.hint',
        'training_core.datasetUpload.sftp.refresh',
    ):
        assert expected in sftp_src
    for forbidden in (
        'sftp.training.local',
        'git@training.local',
        'deploy_key',
        'Deploy Key',
        '当前为占位',
        'external.hint.sftp',
    ):
        assert forbidden not in src


def test_job_detail_exposes_retry_clone_and_lineage_actions():
    src = '\n'.join((FRONTEND_DIR / name).read_text(encoding='utf-8') for name in (
        'TrainingJobDetail.vue', 'components/JobDetailHeader.vue',
        'composables/useJobLifecycleActions.ts', 'composables/useJobArtifactActions.ts',
        'components/JobArtifactsTable.vue', 'components/JobCheckpointsTable.vue',
        'components/JobResultTable.vue', 'composables/useJobResultPresentation.ts', 'types/jobResults.ts',
    ))
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    assert 'setInterval' not in src
    for expected in (
        'interface TrainingJobDetailItem',
        'interface JobArtifactItem',
        'interface JobCheckpointItem',
        'interface ModelVersionItem',
        'interface JobTimelineResponse',
        'interface CloneJobPayload',
        'useTrainingI18n',
        'trainingEndpoints.jobs.retry',
        'trainingEndpoints.jobs.clone',
        'trainingEndpoints.jobs.timeline',
        'trainingEndpoints.jobs.resolveDiagnosis',
        'trainingEndpoints.jobs.replayCleanupDiagnosis',
        'training_core.jobDetail.actions.retryPage',
        'trainingEndpoints.jobs.artifacts',
        'trainingEndpoints.artifacts.downloadUrl',
        'trainingEndpoints.jobs.checkpoints',
        'trainingEndpoints.jobs.modelVersions',
        'lineage_kind',
        'retry_attempt',
        'resume_checkpoint_id',
        'checkpointOptions',
        'timelineLoading',
        'diagnostics',
        'resolvingDiagnosisCode',
        'replayingCleanupCode',
        'onResolveDiagnosis',
        'onReplayCleanup',
        'canReplayCleanup',
        'formatDuration',
        'timelineEventLabel',
        'timelineStatusLabel',
        'timelineLabel',
        'localizeRawStateTokens',
        'training_core.jobDetail.messages.retryCreated',
        'training_core.jobDetail.timeline.eventsMap.stateChanged',
        'training_core.jobDetail.timeline.statuses.completed',
        'training_core.jobDetail.messages.diagnosisResolved',
        'training_core.jobDetail.messages.cleanupReplayRequested',
        'training_core.jobDetail.actions.resolveDiagnosis',
        'training_core.jobDetail.actions.replayCleanup',
        'training_core.jobDetail.confirm.replayCleanup',
        'training_core.jobDetail.clone.title',
        'training_core.jobDetail.tabs.timeline',
        'training_core.jobDetail.artifacts.headers.name',
        'training_core.jobDetail.checkpoints.headers.step',
        'training_core.jobDetail.details.checkpointConfigured',
        'training_core.jobDetail.timeline.nodeCount',
        # P05 后轮询收敛到共享退避轮询 composable（visibility 节流在其中实现）
        'useTrainingPolling',
        'mdi-reload',
        'mdi-content-copy',
        'mdi-download',
        'mdi-broom',
        'mdi-timeline-clock-outline',
        'mdi-package-variant-closed',
        'mdi-map-marker-check-outline',
    ):
        assert expected in src
    assert 'training_core.jobDetail.models.headers.gitCommit' not in src
    assert '{{ shortId }}' not in src
    assert 'shortText(' not in src


def test_job_detail_exposes_resource_charts_tab():
    """任务详情页必须以独立 Tab 承载资源曲线，并保留 URL 标签恢复语义。"""
    detail = _frontend_source('TrainingJobDetail.vue')
    for expected in (
        'value="resources"',
        "training_core.jobDetail.tabs.resources",
        'JobResourceCharts',
        ':job-state="job.compute_released === true',
        "'finalizing' : job.state",
    ):
        assert expected in detail
    # routeTab 白名单必须包含 resources，否则刷新后回退到概览。
    assert "'resources'" in detail


def test_job_resource_charts_component_contract():
    """资源曲线组件必须覆盖加载、空态、失败与降级四态。"""
    src = _frontend_source('components/JobResourceCharts.vue')
    for expected in (
        'useJobResourceSeries',
        'ResourceLineChart',
        'v-skeleton-loader',
        'jobDetail.resourceCharts.errors.loadFailed',
        'jobDetail.resourceCharts.empty',
        'jobDetail.resourceCharts.emptyRunning',
        'jobDetail.resourceCharts.degradedHint',
        'jobDetail.resourceCharts.interval',
        ':items="intervalOptions"',
    ):
        assert expected in src
    # help-id 只挂在页签上，避免同一锚点命中两个元素。
    detail = _frontend_source('TrainingJobDetail.vue')
    assert detail.count('data-help-id="training.job.resources"') == 1
    assert src.count('data-help-id="training.job.resources"') == 0
    # 插件前端禁止固定轮询、裸 WebSocket 与 any。
    assert re.search(r'\bany\b', src) is None
    assert 'setInterval' not in src
    assert 'new WebSocket(' not in src
    assert 'new EventSource(' not in src
    assert 'from \'axios\'' not in src


def test_job_resource_series_has_no_hardcoded_api_path():
    """资源曲线取数必须经 trainingEndpoints 构造路径，不硬编码宿主 API。"""
    for name in (
        'components/JobResourceCharts.vue',
        'composables/useJobResourceSeries.ts',
    ):
        src = (FRONTEND_DIR / name).read_text(encoding='utf-8')
        assert '/api/' not in src
        assert 'axios' not in src


def test_job_resource_line_chart_avoids_fixed_dimensions():
    """折线组件必须自适应宽度，且不直接引入第三方图表库。

    图表能力由宿主以 ``PluginChart`` 组件形式提供，插件源码只需从插件 UI 入口
    导入，因此这里断言源码不出现具体图表库名字，避免插件绕过宿主封装自接依赖。
    """
    src = _frontend_source('components/ResourceLineChart.vue')
    assert '@tenon/plugin-ui' in src
    assert 'PluginChart' in src
    assert 'height' in src
    assert 'chart.js' not in src
    assert 'echarts' not in src
    assert re.search(r'\bany\b', src) is None


def test_job_resource_series_polling_is_bounded():
    """资源曲线轮询必须复用共享退避轮询，且仅活跃态继续。"""
    src = _frontend_source('composables/useJobResourceSeries.ts')
    for expected in (
        'useTrainingPolling',
        'schedule',
        'cancel',
        'AbortController',
    ):
        assert expected in src
    assert 'setInterval' not in src
    assert re.search(r'\bany\b', src) is None


def test_job_resource_series_loads_for_terminal_jobs():
    """终态任务也必须加载一次曲线，否则详情页永远显示无数据。

    该回归曾导致只有运行中任务能看到曲线，历史任务完全空白。
    """
    src = (FRONTEND_DIR / 'composables' / 'useJobResourceSeries.ts').read_text(encoding='utf-8')
    # 轮询回调里不得在加载前因非活跃态提前返回。
    callback = src.split('useTrainingPolling(', 1)[1].split('baseDelayMs:', 1)[0]
    assert 'await fetchOnce()' in callback
    assert 'if (!isActive.value)' not in callback
    # 活跃态判断必须发生在加载之后，用于决定是否继续轮询。
    assert "if (isActive.value && telemetryStream.status.value !== 'open')" in callback
    assert 'polling.schedule(true)' in callback


def test_job_resource_series_terminal_window_uses_job_end():
    """终态任务的时间窗必须以任务结束时间为终点。"""
    src = (FRONTEND_DIR / 'composables' / 'useJobResourceSeries.ts').read_text(encoding='utf-8')
    assert 'series.value.end_ts' in src
    assert 'isActive.value || series.value.end_ts <= 0' in src


def test_experiment_detail_exposes_analysis_workbench():
    src = _frontend_source('TrainingExperimentDetail.vue')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface TrainingExperimentDetailItem',
        'interface TrainingJobListItem',
        'interface ExperimentAnalysisResponse',
        'interface MetricSeries',
        'interface DeleteExperimentResponse',
        'useTrainingI18n',
        'trainingEndpoints.experiments.analysis',
        'selectedJobIds',
        'metricFilter',
        'metric_series',
        'rankings',
        'checkpoint',
        'mdi-chart-line',
        'mdi-compare',
        'MetricComparisonChart',
        'groupedMetricSeries',
        'canonicalMetricName',
        'trainingEndpoints.jobs.archive',
        'goJobCheckpoint',
        'goRunTracking',
        'goReports',
        'overviewMetrics',
        'recentActivities',
        'formatGpuSummary',
        'gpuSummary(item.assigned_gpus, item.gpu_request',
        "activeTab === 'overview'",
        "activeTab === 'reports'",
        'UserIdentity',
        'training_core.experimentDetail.analysis.title',
        'training_core.experimentDetail.jobs.headers.state',
        "resp?.state === 'pending_approval'",
        "showInfo(deleteStateLabel(resp.state))",
        'training_core.experimentDetail.errors.serviceUnavailable',
        'training_core.experimentDetail.errors.forbidden',
        'training_core.experimentDetail.errors.notFound',
        'trainingApiErrorStatus',
        'loadError',
        '{ silent: true }',
        '@details="goJob',
    ):
        assert expected in src


def test_project_detail_exposes_notification_and_webhook_settings():
    src = _frontend_source('TrainingProjectDetail.vue')
    assert re.search(r'(?:[:<]\s*any\b|\bas\s+any\b)', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface TrainingProjectDetailItem',
        'interface ProjectWebhook',
        'interface ProjectSecretMetadata',
        'interface ProjectNotificationPreferences',
        'useTrainingI18n',
        'trainingEndpoints.projects.notificationPreferences',
        'trainingEndpoints.projects.webhooks',
        'trainingEndpoints.projects.createWebhook',
        'project-webhook-settings',
        'ProjectWebhookActions',
        'trainingEndpoints.projects.createSecret',
        'updateWebhook(projectId, id)',
        '@details="openExperiment"',
        'useProjectNotificationPreferences',
        'webhookForm',
        'failure_count',
        'dlq_at',
        'mdi-cog-outline',
        'mdi-content-save',
        'job.failed',
        'job.diagnosis.updated',
        'job.no_logs',
        'job.metrics_stalled',
        'queue.wait_overdue',
        'gang.scheduling_failed',
        'gpu.low_utilization',
        'node.offline',
        'node.drained',
        'retry.exhausted',
        'budget.project_near_exhausted',
        'budget.user_near_exhausted',
        'trainingEndpoints.projects.secrets',
        'projectSecretForm',
        'project-secret-settings',
        'ProjectSecretDetailPanel',
        'canReadSecrets',
        'training_core.projectDetail.notifications.messages.saved',
        'training_core.projectDetail.webhooks.messages.created',
        'training_core.projectDetail.secrets.messages.created',
    ):
        assert expected in src


def test_project_detail_localizes_and_suppresses_raw_load_errors():
    src = _frontend_source('TrainingProjectDetail.vue')
    assert 'c => c.get<TrainingProjectDetailItem>(trainingEndpoints.projects.detail(pid),' in src
    assert '{ silent: true }' in src
    assert 'function errorStatus(err: unknown): number | null' in src
    for expected in (
        "training_core.projectDetail.messages.serviceUnavailable",
        "training_core.projectDetail.messages.forbidden",
        "training_core.projectDetail.messages.notFound",
    ):
        assert expected in src
    assert 'return err.message' not in src
    assert "t('training_core.projectDetail.eyebrow'" not in (FRONTEND_DIR / 'TrainingProjectDetail.vue').read_text(encoding='utf-8')


def test_frontend_api_paths_are_centralized_in_endpoint_builder():
    # 调度器页面并入后保留它自己的端点构建器；插件内所有 API 路径必须收敛在
    # 这两个声明式端点模块里，页面与组件不得硬编码 /api/ 前缀。
    endpoint_files = {
        FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts',
        FRONTEND_DIR / 'composables' / 'schedulerEndpoints.ts',
    }
    offenders = []
    for path in FRONTEND_DIR.rglob('*'):
        if not path.is_file() or path.suffix not in {'.vue', '.ts'}:
            continue
        if path in endpoint_files:
            continue
        src = path.read_text(encoding='utf-8')
        if '/api/' in src or '/api/plugins/training-core' in src:
            offenders.append(path.relative_to(FRONTEND_DIR).as_posix())
    assert offenders == []


def test_training_endpoint_builder_declares_core_paths():
    src = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    for expected in (
        "TRAINING_PLUGIN_PREFIX = '/api/plugins/training-core'",
        'projects',
        'jobs',
        'timeline',
        'retry',
        'clone',
        'queue',
        'userPools',
        'me',
        'update',
        'quotaCatalog',
        'quotaOverview',
        'notifications',
        'webhooks',
        'versionTree',
        'logStreamTicket',
    ):
        assert expected in src


def test_training_api_composable_uses_typed_http_client_contract():
    src = (FRONTEND_DIR / 'composables' / 'useTrainingApi.ts').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'export interface TrainingHttpClient',
        'export interface PluginFrontendHost',
        'unknown',
        'inject<TrainingHttpClient | null>',
        'useTrainingI18n',
        'training_core.common.errors.httpClientMissing',
        'trainingApiErrorMessage(err: unknown, unknownMessage: string)',
        'function isRecord(value: unknown)',
    ):
        assert expected in src


def test_training_i18n_files_provide_zh_cn_and_english_messages():
    zh_cn = json.loads((FRONTEND_DIR / 'i18n' / 'zh-CN.json').read_text(encoding='utf-8'))
    english = json.loads((FRONTEND_DIR / 'i18n' / 'en.json').read_text(encoding='utf-8'))
    english_us = json.loads((FRONTEND_DIR / 'i18n' / 'en-US.json').read_text(encoding='utf-8'))

    required_paths = (
        ('training_core', 'common', 'empty'),
        ('training_core', 'common', 'loading'),
        ('training_core', 'common', 'actions', 'close'),
        ('training_core', 'common', 'actions', 'save'),
        ('training_core', 'common', 'errors', 'httpClientMissing'),
        ('training_core', 'common', 'errors', 'unknown'),
        ('training_core', 'log', 'title'),
        ('training_core', 'log', 'realtime'),
        ('training_core', 'log', 'errors', 'missingContext'),
        ('training_core', 'log', 'messages', 'connectFailed'),
        ('training_core', 'nodeDetailJobs', 'title'),
        ('training_core', 'nodeDetailJobs', 'headers', 'startedAt'),
        ('training_core', 'budgetSnapshot', 'committed'),
        ('training_core', 'jobStates', 'running'),
        ('training_core', 'credField', 'actions', 'copy'),
        ('training_core', 'datasetUpload', 'title', 'create'),
        ('training_core', 'datasetUpload', 'fields', 'version'),
        ('training_core', 'datasetUpload', 'actions', 'uploadAndSubmit'),
        ('training_core', 'datasetUpload', 'status', 'uploadingChunk'),
        ('training_core', 'datasetUpload', 'errors', 'uploadFailed'),
        ('training_core', 'projects', 'title'),
        ('training_core', 'projects', 'myQuota', 'title'),
        ('training_core', 'projects', 'myQuota', 'remaining'),
        ('training_core', 'projects', 'myQuota', 'nearExhausted'),
        ('training_core', 'projects', 'empty', 'noProjectsTitle'),
        ('training_core', 'projects', 'messages', 'created'),
        ('training_core', 'projectForm', 'fields', 'quota'),
        ('training_core', 'projectForm', 'validation', 'quotaNonNegative'),
        ('training_core', 'projectDelete', 'states', 'pendingApproval'),
        ('training_core', 'projectDelete', 'result', 'defaultDescription'),
        ('training_core', 'projectDetail', 'eyebrow'),
        ('training_core', 'projectDetail', 'tabs', 'notifications'),
        ('training_core', 'projectDetail', 'notifications', 'messages', 'saved'),
        ('training_core', 'projectDetail', 'webhooks', 'messages', 'created'),
        ('training_core', 'projectDetail', 'secrets', 'messages', 'created'),
        ('training_core', 'projectDetail', 'messages', 'deleteSubmitted'),
        ('training_core', 'projectMembers', 'title'),
        ('training_core', 'projectMembers', 'roles', 'developer'),
        ('training_core', 'projectMembers', 'messages', 'roleUpdated'),
        ('training_core', 'jobDetail', 'title'),
        ('training_core', 'jobDetail', 'actions', 'retry'),
        ('training_core', 'jobDetail', 'actions', 'resolveDiagnosis'),
        ('training_core', 'jobDetail', 'actions', 'replayCleanup'),
        ('training_core', 'jobDetail', 'tabs', 'timeline'),
        ('training_core', 'jobDetail', 'timeline', 'requiresApproval'),
        ('training_core', 'jobDetail', 'timeline', 'headers', 'phase'),
        ('training_core', 'jobDetail', 'artifacts', 'headers', 'name'),
        ('training_core', 'jobDetail', 'checkpoints', 'headers', 'step'),
        ('training_core', 'jobDetail', 'details', 'checkpointConfigured'),
        ('training_core', 'jobDetail', 'timeline', 'nodeCount'),
        ('training_core', 'jobDetail', 'clone', 'title'),
        ('training_core', 'jobDetail', 'messages', 'retryCreated'),
        ('training_core', 'jobDetail', 'messages', 'diagnosisResolved'),
        ('training_core', 'jobDetail', 'messages', 'cleanupReplayPending'),
        ('training_core', 'jobDetail', 'messages', 'cleanupReplayApprovalUnavailable'),
        ('training_core', 'jobDetail', 'messages', 'cleanupReplayRequested'),
        ('training_core', 'jobDetail', 'messages', 'cleanupReplayRecorded'),
        ('training_core', 'jobDetail', 'confirm', 'resolveDiagnosis'),
        ('training_core', 'jobDetail', 'confirm', 'replayCleanup'),
        ('training_core', 'jobSubmit', 'title'),
        ('training_core', 'jobSubmit', 'fields', 'secretRefs'),
        ('training_core', 'jobSubmit', 'budget', 'projectRemaining'),
        ('training_core', 'jobSubmit', 'retry', 'infrastructure'),
        ('training_core', 'jobSubmit', 'messages', 'submitted'),
        ('training_core', 'experimentDetail', 'eyebrow'),
        ('training_core', 'experimentDetail', 'analysis', 'title'),
        ('training_core', 'experimentDetail', 'analysis', 'checkpointRecommendations'),
        ('training_core', 'experimentDetail', 'tabs', 'overview'),
        ('training_core', 'experimentDetail', 'overview', 'metrics', 'total'),
        ('training_core', 'experimentDetail', 'reports', 'description'),
        ('training_core', 'experimentDetail', 'jobs', 'headers', 'state'),
        ('training_core', 'experimentDetail', 'messages', 'deleteSubmitted'),
        ('training_core', 'experimentForm', 'hints', 'description'),
        ('training_core', 'datasetList', 'title'),
        ('training_core', 'datasetList', 'subtitle'),
        ('training_core', 'datasetList', 'searchPlaceholder'),
        ('training_core', 'datasetList', 'headers', 'createdAt'),
        ('training_core', 'datasetList', 'tooltips', 'resourceExplorer'),
        ('training_core', 'datasetList', 'empty', 'noDataTitle'),
        ('training_core', 'datasetList', 'messages', 'deleteSubmitted'),
        ('training_core', 'datasetDetail', 'title'),
        ('training_core', 'datasetUpload', 'validation', 'nameConflict'),
        ('training_core', 'datasetDetail', 'tabs', 'overview'),
        ('training_core', 'datasetDetail', 'stats', 'fileCount'),
        ('training_core', 'datasetDetail', 'stats', 'totalSize'),
        ('training_core', 'datasetDetail', 'stats', 'sampleCount'),
        ('training_core', 'datasetVersionHistory', 'title'),
        ('training_core', 'datasetVersionHistory', 'headers', 'createdBy'),
        ('training_core', 'datasetVersionHistory', 'compareDisabledHint'),
        ('training_core', 'datasetDetail', 'overview', 'filesTitle'),
        ('training_core', 'datasetDetail', 'sections', 'versions'),
        ('training_core', 'datasetResourceExplorer', 'fields', 'version'),
        ('training_core', 'datasetResourceExplorer', 'empty', 'selectFile'),
        ('training_core', 'datasetBranchSelector', 'label'),
        ('training_core', 'datasetTags', 'empty'),
        ('training_core', 'datasetMerge', 'fields', 'sourceBranch'),
        ('training_core', 'datasetMerge', 'messages', 'merged'),
        ('training_core', 'datasetFileTree', 'empty', 'root'),
        ('training_core', 'datasetFileViewer', 'errors', 's3Forbidden'),
        ('training_core', 'datasetVersions', 'headers', 'branch'),
        ('training_core', 'datasetVersions', 'tooltips', 'browseFiles'),
        ('training_core', 'datasetVersions', 'messages', 'hashCopied'),
        ('training_core', 'datasetCompare', 'title'),
        ('training_core', 'datasetVersionDiff', 'fields', 'baseVersion'),
        ('training_core', 'datasetVersionDiff', 'changeLabels', 'modified'),
        ('training_core', 'datasetVersionDiff', 'errors', 'binary'),
        ('training_core', 'envPresetList', 'title'),
        ('training_core', 'envPresetList', 'breadcrumbAria'),
        ('training_core', 'envPresetList', 'headers', 'updatedAt'),
        ('training_core', 'envPresetList', 'actions', 'more'),
        ('training_core', 'envPresetList', 'messages', 'saved'),
        ('training_core', 'envPresetEdit', 'fields', 'dockerImage'),
        ('training_core', 'envPresetEdit', 'validation', 'requirementsRequired'),
        ('training_core', 'envPresetVersions', 'aria', 'versionList'),
        ('training_core', 'envPresetVersions', 'fields', 'containerImage'),
        ('training_core', 'envPresetVersions', 'requirementsSummary'),
        ('training_core', 'envPresetVersions', 'wheelhouse', 'ready'),
        ('training_core', 'envPresetVersions', 'actions', 'more'),
        ('training_core', 'envPresetVersions', 'messages', 'buildSubmitted'),
        ('training_core', 'projectPool', 'title'),
        ('training_core', 'projectPool', 'alerts', 'rejected'),
        ('training_core', 'projectPool', 'metrics', 'reserved'),
        ('training_core', 'projectPool', 'messages', 'updated'),
        ('training_core', 'userPools', 'title'),
        ('training_core', 'userPools', 'headers', 'remaining'),
        ('training_core', 'userPools', 'edit', 'monthlyQuota'),
        ('training_core', 'userPools', 'messages', 'updated'),
        ('training_core', 'userQuota', 'title'),
        ('training_core', 'userQuota', 'summary', 'gpuCards'),
        ('training_core', 'userQuota', 'summary', 'persistentStorage'),
        ('training_core', 'userQuota', 'sections', 'gpu'),
        ('training_core', 'userQuota', 'notes', 'sourceUnavailable'),
        ('training_core', 'userQuota', 'units', 'gib'),
        ('training_core', 'queue', 'title'),
        ('training_core', 'queue', 'headers', 'estimatedWait'),
        ('training_core', 'queue', 'states', 'dispatched'),
        ('training_core', 'queue', 'messages', 'cancelled'),
        ('training_core', 'alerts', 'title'),
        ('training_core', 'alerts', 'subtitle'),
        ('training_core', 'alerts', 'filters', 'project'),
        ('training_core', 'alerts', 'listTitle'),
        ('training_core', 'alerts', 'detail', 'emptyTitle'),
        ('training_core', 'alerts', 'empty', 'noProjectsTitle'),
        ('training_core', 'alerts', 'actions', 'resetFilters'),
        ('training_core', 'alerts', 'types', 'jobDiagnosisUpdated'),
        ('training_core', 'alerts', 'messages', 'resolved'),
    )
    for messages in (zh_cn, english, english_us):
        for path in required_paths:
            value = messages
            for part in path:
                value = value[part]
            assert isinstance(value, str) and value.strip()
    assert english == english_us


def _locale_leaf_values(value: object, prefix: str = '') -> dict[str, str]:
    if isinstance(value, dict):
        leaves: dict[str, str] = {}
        for key, child in value.items():
            child_prefix = f'{prefix}.{key}' if prefix else key
            leaves.update(_locale_leaf_values(child, child_prefix))
        return leaves
    assert isinstance(value, str), f'{prefix} must be a localized string'
    return {prefix: value}


def test_training_core_locales_have_exact_non_empty_key_parity():
    locales = {
        locale: _locale_leaf_values(json.loads((FRONTEND_DIR / 'i18n' / f'{locale}.json').read_text(encoding='utf-8')))
        for locale in ('zh-CN', 'zh-TW', 'en', 'en-US', 'ja')
    }
    assert (
        locales['zh-CN'].keys()
        == locales['zh-TW'].keys()
        == locales['en'].keys()
        == locales['en-US'].keys()
        == locales['ja'].keys()
    )
    for entries in locales.values():
        assert all(value.strip() for value in entries.values())


def test_training_i18n_composable_uses_host_plugin_sdk():
    src = (FRONTEND_DIR / 'composables' / 'useTrainingI18n.ts').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        "inject<TrainingPluginSdkI18n | null>('pluginSDK', null)",
        'pluginSDK?.i18n?.(key, params)',
        'function interpolate',
    ):
        assert expected in src


def test_training_permissions_composable_fails_closed_without_host_sdk():
    src = (FRONTEND_DIR / 'composables' / 'useTrainingPermissions.ts').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        "inject<TrainingPluginSdkPermissions | null>('pluginSDK', null)",
        'pluginSDK?.hasPermission?.(permission)',
        'return false',
    ):
        assert expected in src


def test_log_tail_reuses_typed_training_http_client():
    src = _job_log_source()
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'type TrainingHttpClient',
        'inject<TrainingHttpClient | null>',
        'unwrapTrainingApiPayload',
        'useTrainingI18n',
        'training_core.log.previewTitle',
        'training_core.log.export',
        'training_core.log.errors.ticketFailed',
        'training_core.log.errors.copyFailed',
        'historyFailed',
        'accessError',
        'buffer.append',
        'buffer.snapshot',
        'exportLogs',
        "replace(/[^A-Za-z0-9._-]+/g, '-')",
    ):
        assert expected in src
    assert 'training_core.log.lineUnit' not in src


def test_common_training_widgets_use_i18n_and_precise_types():
    budget_src = (FRONTEND_DIR / 'components' / 'BudgetSnapshot.vue').read_text(encoding='utf-8')
    state_src = (FRONTEND_DIR / 'components' / 'JobStateBadge.vue').read_text(encoding='utf-8')
    cred_src = (FRONTEND_DIR / 'components' / 'CredField.vue').read_text(encoding='utf-8')
    sftp_src = (FRONTEND_DIR / 'components' / 'DatasetSftpCredentials.vue').read_text(encoding='utf-8')
    for src in (budget_src, state_src, cred_src, sftp_src):
        assert re.search(r'\bany\b', src) is None
        assert 'useTrainingI18n' in src
    for expected in (
        'interface BudgetSnapshotValue',
        'training_core.budgetSnapshot.committed',
        'function formatHours(n: number): string',
    ):
        assert expected in budget_src
    for expected in (
        'interface JobStateBadgeEntry',
        'training_core.jobStates.running',
        'fallback: props.state',
    ):
        assert expected in state_src
    for expected in (
        'training_core.credField.actions.copy',
        'function copy(): Promise<void>',
    ):
        assert expected in cred_src


def test_training_projects_list_uses_typed_i18n_contract():
    src = (FRONTEND_DIR / 'TrainingProjectsList.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface TrainingProjectListItem',
        'interface TrainingProjectCreatePayload',
        'useTrainingI18n',
        'training_core.projects.title',
        'training_core.projects.messages.created',
        'onProjectRowClick',
        'UserIdentity',
            '{ silent: true }',
            'training_core.projects.headers.name',
            'training_core.projects.headers.defaultPool',
        "hasPermission('plugin.training-core.project.write')",
        'v-if="canCreateProject"',
    ):
        assert expected in src
    # Fetch the server's quota policy for the project creation form, never infer admin from roles.
    assert 'trainingEndpoints.userPools.me()' in src
    assert 'canConfigureInitialQuota.value = result?.is_system_admin === true' in src
    assert ':can-configure-quota="canConfigureInitialQuota"' in src
    assert "canConfigureInitialQuota.value ? (form.value.pool_total_gpu_hours || '').trim() : '0'" in src
    assert '配额使用' not in src


def test_project_form_dialog_uses_i18n_and_typed_model():
    src = (FRONTEND_DIR / 'TrainingProjectFormDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface TrainingProjectFormModel',
        'useTrainingI18n',
        'training_core.projectForm.title',
        'training_core.projectForm.fields.quota',
        'training_core.projectForm.validation.quotaNonNegative',
        'training_core.projectForm.warnings.zeroQuota',
        'function updateField(key: keyof TrainingProjectFormModel, value: unknown): void',
        'function submit(): void',
    ):
        assert expected in src


def test_project_delete_dialog_uses_i18n_and_typed_result():
    src = (FRONTEND_DIR / 'TrainingProjectDeleteDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface DeleteResult',
        'useTrainingI18n',
        'training_core.projectDelete.title',
        'training_core.projectDelete.states.pendingApproval',
        'training_core.projectDelete.result.defaultDescription',
        'function handleDialogModelUpdate(value: boolean): void',
        'function confirm(): void',
    ):
        assert expected in src
    assert 'training_core.projectDelete.result.approvalId' not in src
    assert '审批 ID：' not in src


def test_experiment_form_dialog_uses_i18n_and_typed_model():
    src = (FRONTEND_DIR / 'TrainingExperimentFormDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface TrainingExperimentFormModel',
        'useTrainingI18n',
        'training_core.experimentForm.title',
        'training_core.experimentForm.fields.name',
        'training_core.experimentForm.fields.description',
        'function updateField(key: keyof TrainingExperimentFormModel, value: unknown): void',
        'function submit(): void',
    ):
        assert expected in src
    assert 'training-experiment-git-repo' not in src
    assert 'training-experiment-git-commit' not in src


def test_project_members_uses_typed_i18n_contract():
    src = (FRONTEND_DIR / 'components' / 'ProjectMembers.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface ProjectMemberItem',
        'interface UserListItem',
        'interface UserSearchOption',
        'interface AddMemberResponse',
        'interface UpdateMemberRoleResponse',
        'interface RemoveMemberResponse',
        'useTrainingI18n',
        'trainingEndpoints.projects.members',
        'trainingEndpoints.projects.addMember',
        'trainingEndpoints.projects.updateMemberRole',
        'trainingEndpoints.projects.removeMember',
        'trainingEndpoints.projects.memberCandidates',
        "watch(addDialog",
        "void loadMemberCandidates('')",
        'toUserSearchOption',
        'display_name',
        'training_core.projectMembers.title',
        'training_core.projectMembers.messages.addedCount',
        'training_core.projectMembers.messages.roleUpdated',
        'v-model:search',
        'closable-chips',
        'addForm.users',
        'userOptions',
        ':value-comparator="compareUsersById"',
        'function compareUsersById',
        'canManage?: boolean',
    ):
        assert expected in src
    assert '/api/users' not in src


def test_training_user_quota_page_wires_real_overview_contract_and_i18n():
    src = (FRONTEND_DIR / 'TrainingUserPools.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert 'v-snackbar' not in src
    for expected in (
        'parseUserQuotaCatalog',
        'parseUserQuotaOverview',
        'userQuotaParsers.ts',
        'useTrainingI18n',
        'trainingEndpoints.userPools.quotaCatalog',
        'trainingEndpoints.userPools.quotaOverview',
        'training_core.userQuota.summary.gpuCards',
        'training_core.userQuota.summary.runtimeInstances',
        'training_core.userQuota.summary.trainingConcurrency',
        'training_core.userQuota.summary.workspaceConcurrency',
        'training_core.userQuota.summary.persistentStorage',
        'training_core.userQuota.sections.gpu',
        'training_core.userQuota.sections.runtime',
        'training_core.userQuota.sections.storage',
        'training_core.userQuota.selector.userLabel',
        'training_core.userQuota.selector.projectLabel',
        'training_core.userQuota.notes.sourceUnavailable',
        'training-user-quota__summary',
        'training-user-quota__selector-controls',
        'training-user-quota__table-wrap',
        'training-user-quota__empty',
        '@media (max-width: 599px)',
    ):
        assert expected in src


def test_training_project_pool_config_matches_fail_closed_preview_contract():
    src = (FRONTEND_DIR / 'TrainingProjectPoolConfig.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for forbidden in (
        'breaks_in_flight_consistency',
        'confirm_over_commit',
        'in_flight_explanation',
    ):
        assert forbidden not in src
    for expected in (
        'interface TrainingProjectPoolProject',
        'interface ProjectPoolPreview',
        'interface ProjectPoolUpdatePayload',
        'useTrainingI18n',
        'trainingEndpoints.projects.poolPreview',
        'trainingEndpoints.projects.poolUpdate',
        'would_affect_inflight_budget_consistency',
        'would_be_rejected',
        'minimum_safe_pool_total_gpu_hours',
        'training_core.projectPool.alerts.rejected',
        'training_core.projectPool.messages.updated',
        'readOnly?: boolean',
        'v-if="!readOnly"',
    ):
        assert expected in src


def test_training_alerts_page_uses_project_scoped_alert_contract():
    src = (FRONTEND_DIR / 'TrainingAlerts.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert 'v-snackbar' not in src
    for forbidden in (
        "path('alerts'",
        'trainingEndpoints.alerts.resolve(String(item.id))',
        '/api/plugins/training-core/alerts',
    ):
        assert forbidden not in src
    for expected in (
        'interface TrainingAlertProject',
        'interface TrainingAlertItem',
        'interface AlertFilters',
        'useTrainingI18n',
        'useRoute',
        'useRouter',
        'trainingEndpoints.projects.list',
        'trainingEndpoints.alerts.list(',
        'trainingEndpoints.alerts.resolve(selectedProjectId.value',
        'selectedProjectId',
        'projectSelectItems',
        "type ProjectState = 'loading' | 'ready' | 'empty' | 'error'",
        "projectState === 'loading'",
        'training_core.alerts.filters.project',
        "training_core.alerts.filters.search",
        'training_core.alerts.listTitle',
        'training_core.alerts.detail.emptyTitle',
        'training_core.alerts.empty.noProjectsTitle',
        'training_core.alerts.messages.resolved',
        'training_core.alerts.errors.resolveFailed',
        'resolveError',
        '{ silent: true }',
    ):
        assert expected in src
    assert "training_core.alerts.actions.search" not in src


@pytest.mark.parametrize(
    'page_name',
    [
        'TrainingProjectDetail.vue',
        'TrainingProjectPoolConfig.vue',
        'TrainingProjectsList.vue',
        'components/EnvPresetEditDialog.vue',
        'components/DatasetUploadDialog.vue',
    ],
)
def test_training_pages_use_explicit_typescript_helper_imports(page_name):
    src = (FRONTEND_DIR / page_name).read_text(encoding='utf-8')
    assert "useTrainingApi.ts" in src, f'{page_name} 必须显式导入 useTrainingApi.ts'


def test_job_submit_exposes_secret_refs_selector():
    src = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface TrainingExperimentDetail',
        'interface SubmitJobPayload',
        'useTrainingI18n',
        'trainingEndpoints.projects.secrets',
        'secret_refs',
        'selectedSecretRefs',
        'secretOptions',
        'training_core.jobSubmit.credentials.label',
        'training_core.jobSubmit.messages.submitted',
        'JobResourceSelector',
        'KeyValueEditor',
        'trainingEndpoints.clusterCapacity.get(projectId.value)',
        'data-test="reference-load-error"',
        'training_core.jobSubmit.errors.referenceLoadFailed',
        'retryReferences',
        'min_memory_gb',
        'vendor: resourceSelection.value.vendor',
        'maxRuntimeSeconds',
    ):
        assert expected in src


def test_project_detail_has_no_workspace_redirect_tab():
    detail = (FRONTEND_DIR / 'TrainingProjectDetail.vue').read_text(encoding='utf-8')
    overview = (FRONTEND_DIR / 'components' / 'ProjectOverview.vue').read_text(encoding='utf-8')

    assert "hasPermission('plugin.training-workspace.workspace.write')" not in detail
    assert 'value="workspace"' not in detail
    assert "hasPermission('plugin.training-core.project.admin')" in detail
    assert "componentName: 'WorkspacePrivateEditorEntry'" not in detail
    assert "componentName: 'WorkspaceManager'" not in detail
    assert 'v-if="props.canOpenCode"' in overview


def test_project_detail_hides_unreadable_tabs_and_recovers_restricted_deep_links():
    detail = _frontend_source('TrainingProjectDetail.vue')

    for expected in (
        'v-if="canReadExperiments" value="experiments"',
        '<v-window-item v-if="canReadExperiments" value="experiments" eager :transition="false" :reverse-transition="false">',
        'v-if="canReadDatasets" value="datasets"',
        '<v-window-item v-if="canReadDatasets" value="datasets" eager :transition="false" :reverse-transition="false">',
        'v-if="canReadEnvPresets" value="env-presets"',
        '<v-window-item v-if="canReadEnvPresets" value="env-presets" eager :transition="false" :reverse-transition="false">',
        "const canReadExperiments = computed(() => hasPermission('plugin.training-core.experiment.read'))",
        "const canReadEnvPresets = computed(() => hasPermission('plugin.training-core.env.read'))",
        'function accessibleProjectTab(value: unknown): string',
        "if (tab === 'experiments' && !canReadExperiments.value) return 'overview'",
        "if (tab === 'datasets' && !canReadDatasets.value) return 'overview'",
        "if (tab === 'env-presets' && !canReadEnvPresets.value) return 'overview'",
        'const next = accessibleProjectTab(tab)',
    ):
        assert expected in detail


def test_project_detail_job_labels_never_fall_back_to_internal_ids():
    detail = _frontend_source('TrainingProjectDetail.vue')
    overview = (FRONTEND_DIR / 'components' / 'ProjectOverview.vue').read_text(encoding='utf-8')

    assert 'jobDisplayName(latestJob)' in detail
    assert 'job.entrypoint?.trim()' in detail
    assert 'function latestJobFor(experimentId: string)' in overview
    assert 'stateLabel(latestJob.state)' in overview
    assert "emit('openJob', latestJob.value.id)" in overview
    assert 'row.job.id' not in overview
    activity = (FRONTEND_DIR / 'components' / 'ProjectActivityTable.vue').read_text(encoding='utf-8')
    assert 'item.id })' not in activity


def test_experiment_detail_job_labels_never_fall_back_to_internal_ids():
    detail = _frontend_source('TrainingExperimentDetail.vue')
    chart = (FRONTEND_DIR / 'components' / 'MetricComparisonChart.vue').read_text(encoding='utf-8')

    assert 'jobDisplayName(item)' in detail
    assert 'jobLabelById' in detail
    assert 'Job ID' not in detail
    assert 'shortId(item.id)' not in detail
    assert 'shortId(item.job_id)' not in detail
    assert 'jobLabels[row.id] || shortId(row.id)' not in detail
    assert 'item.job_id.slice(0, 8)' not in chart
    assert 'training_core.experimentDetail.jobs.fallbackName' in chart


def test_training_job_ui_uses_readable_identity_actions_and_diagnostics_layout():
    """训练页面不得再展示裸用户 ID，诊断事件只应出现在诊断标签页。"""
    job_detail = '\n'.join((FRONTEND_DIR / name).read_text(encoding='utf-8') for name in (
        'TrainingJobDetail.vue', 'components/JobDetailHeader.vue', 'composables/useJobLifecycleActions.ts',
    ))
    experiment_detail = '\n'.join((FRONTEND_DIR / name).read_text(encoding='utf-8') for name in (
        'TrainingExperimentDetail.vue', 'components/ExperimentDetailHeader.vue', 'composables/useExperimentJobArchive.ts',
    ))
    project_detail = '\n'.join((FRONTEND_DIR / name).read_text(encoding='utf-8') for name in (
        'TrainingProjectDetail.vue', 'components/ProjectDetailHero.vue', 'components/ProjectActivityTable.vue',
    ))
    members = (FRONTEND_DIR / 'components' / 'ProjectMembers.vue').read_text(encoding='utf-8')
    log_tail = (FRONTEND_DIR / 'components' / 'LogTail.vue').read_text(encoding='utf-8')

    assert 'UserIdentity :user="job?.submitted_by"' in job_detail
    assert '{{ job?.submitted_by_user_id' not in job_detail
    assert 'training_core.jobDetail.actions.stop' in job_detail
    assert 'trainingEndpoints.jobs.archive' in job_detail
    assert 'training_core.jobDetail.resources.exitReason' not in job_detail
    assert 'training_core.jobDetail.cards.recentEvents' not in job_detail
    assert 'training_core.jobDetail.timeline.unifiedHelp' not in job_detail
    assert 'trainingApiErrorStatus' in job_detail
    assert 'pageLoading' in job_detail
    assert 'pageError' in job_detail
    assert 'pageErrorRetryable' in job_detail
    assert 'retryPage' in job_detail
    assert '<template v-else-if="job">' in job_detail
    log_tags = re.findall(r'<LogTail\b[^>]*:job-id="job\.id"[^>]*:finished="terminalStates.has\(job.state\)"', job_detail)
    assert len(log_tags) == 1
    assert "activeTab === 'logs'" in log_tags[0]
    assert 'training-job-detail__log-preview' not in job_detail
    window_start = job_detail.index('<v-window')
    window_end = job_detail.index('</v-window>')
    timeline_index = job_detail.index('data-test="job-stage-history"')
    diagnostic_start = job_detail.index('<v-window-item value="timeline"')
    diagnostic_end = job_detail.index('</v-window-item>', diagnostic_start)
    assert window_start < diagnostic_start < timeline_index < diagnostic_end < window_end

    assert 'UserIdentity :user="experiment.created_by"' in experiment_detail
    assert '{{ exp.created_by_id' not in experiment_detail
    assert 'ownerLabel' in project_detail
    assert ':user="item.created_by"' in project_detail
    assert '{{ project?.created_by_id' not in project_detail
    assert ':can-manage="canManageProject"' in project_detail
    assert 'ProjectOverview' in project_detail
    assert 'BudgetSnapshot' not in project_detail
    assert "hasPermission('plugin.training-core.project.admin')" in project_detail
    assert "hasPermission('plugin.training-core.secret.read')" in project_detail
    assert 'watch(activeTab' in project_detail
    assert 'MetricComparisonChart' in experiment_detail
    assert 'goJobCheckpoint' in experiment_detail
    assert 'trainingEndpoints.jobs.archive' in experiment_detail
    assert '<v-img v-if="m.user?.avatar"' not in members
    assert '<UserIdentity :user="m.user"' in members
    assert 'training-log-tail__actions' in log_tail


def test_training_user_identity_never_falls_back_to_internal_id():
    identity = (FRONTEND_DIR / 'components' / 'UserIdentity.vue').read_text(encoding='utf-8')
    members = (FRONTEND_DIR / 'components' / 'ProjectMembers.vue').read_text(encoding='utf-8')
    projects = (FRONTEND_DIR / 'TrainingProjectsList.vue').read_text(encoding='utf-8')

    assert "用户 #{id}" not in identity
    assert "用户 #{id}" not in members
    assert 'String(item.id)' not in members
    assert 'training_core.userIdentity.fallback' in members
    assert 'training_core.userIdentity.fallback' in projects


def test_training_mutation_controls_are_permission_gated():
    """只读用户不得在训练页面看到或触发写操作入口。"""
    permission_contracts = {
        'TrainingEnvPresetList.vue': (
            "hasPermission('plugin.training-core.env.write')",
            "hasPermission('plugin.training-core.project.admin')",
            'v-if="canWrite"',
            'v-if="canDelete"',
        ),
        'components/EnvPresetVersions.vue': (
            'canWrite: boolean',
            'canDelete: boolean',
            'v-if="canWrite"',
            'v-if="canDelete"',
        ),
        'TrainingDatasetList.vue': (
            "hasPermission('plugin.training-core.dataset.write')",
            'v-if="canWrite"',
        ),
        'TrainingExperimentDetail.vue': (
            "hasPermission('plugin.training-core.job.submit')",
            "hasPermission('plugin.training-core.experiment.write')",
            "hasPermission('plugin.training-core.job.read')",
            "hasPermission('plugin.training-core.tracking.read')",
            "hasPermission('plugin.training-core.report.read')",
        ),
        'TrainingJobDetail.vue': (
            "hasPermission('plugin.training-core.job.submit')",
            "hasPermission('plugin.training-core.job.cancel')",
            "hasPermission('plugin.training-core.artifact.write')",
            "hasPermission('plugin.training-core.job.delete')",
            "hasPermission('plugin.training-core.project.admin')",
        ),
        'TrainingExperimentReports.vue': (
            "hasPermission('plugin.training-core.report.write')",
        ),
        'TrainingModelRegistry.vue': (
            "hasPermission('plugin.training-core.model.write')",
            "hasPermission('plugin.training-core.model.admin')",
        ),
        'TrainingHpoStudyList.vue': (
            "hasPermission('plugin.training-core.hpo.write')",
        ),
    }

    for relative_path, expected_markers in permission_contracts.items():
        source = _frontend_source(relative_path)
        assert 'const canWrite = ref(true)' not in source
        assert 'const canAdmin = ref(true)' not in source
        for marker in expected_markers:
            assert marker in source, f'{relative_path} 缺少权限门控: {marker}'

    # An owned guarded artifact cannot be deleted standalone; deletion belongs
    # to the task-level guarded approval flow, not a hidden artifact action.
    detail = _frontend_source('TrainingJobDetail.vue')
    assert 'trainingEndpoints.artifacts.delete(' not in detail
    assert "canDeletePermission: computed(() => hasPermission('plugin.training-core.job.delete'))" in detail



def test_job_resource_selector_uses_supported_hardware_and_placement_contract():
    source = (FRONTEND_DIR / 'components' / 'JobResourceSelector.vue').read_text(encoding='utf-8')
    submit = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    for expected in (
        'free_gpus_by_vendor',
        'minMemoryGb',
        'vendorOptions',
        'vendorInventory',
        'gpuCount',
        'modelInventory',
        'devices',
    ):
        assert expected in source
    assert 'manualNodes' in source
    assert 'node_uuids: selectedNodes.value.map' in submit
    assert 'gpu_counts: Object.fromEntries' in submit
    assert 'compute: { cpu_cores:' in submit
    assert 'min_memory_gb: resourceSelection.value.minMemoryGb' in submit
    assert 'vendor: resourceSelection.value.vendor' in submit


def test_code_workspace_page_browses_branches_commits_and_tree() -> None:
    """代码页必须是「仓库 → 分支/提交 → 文件树」的只读浏览闭环。"""
    panel = _frontend_source('components/ProjectCodeWorkspace.vue')
    header = _frontend_source('components/code/CodeRepositoryHeader.vue')
    commits = _frontend_source('components/code/CodeCommitList.vue')
    files = _frontend_source('components/code/CodeFilePanel.vue')
    empty = _frontend_source('components/code/CodeEmptyState.vue')
    workspace = _frontend_source('composables/useCodeWorkspace.ts')
    actions = _frontend_source('composables/useCodeRepositoryActions.ts')
    project_source = _frontend_source('TrainingProjectDetail.vue')

    for source in (panel, header, commits, files, empty, workspace, actions):
        assert re.search(r'\bany\b', source) is None

    # 页面骨架与四态；仓库由系统自动开通，页面不得再有手动建仓入口
    for expected in (
        'CodeRepositoryHeader',
        'CodeCommitList',
        'CodeFilePanel',
        'CodeEmptyState',
        'useCodeWorkspace',
        'useCodeRepositoryActions',
        "training_core.codeWorkspace.empty.autoProvisionTitle",
        'workspace.errorMessage.value',
        'workspace.ready.value',
    ):
        assert expected in panel
    for forbidden in ('createDialog', 'submitCreate', 'actions.createRepository', 'repositoryDescription'):
        assert forbidden not in panel

    # 仓库头部只提供分支与操作，最新提交条归属文件浏览容器，不出现「快照」概念
    for expected in (
        'branches',
        'commits',
        'selectedBranch',
        'selectedCommit',
        "training_core.codeWorkspace.fields.branch",
        "training_core.codeWorkspace.actions.edit",
    ):
        assert expected in header
    assert "training_core.codeWorkspace.commit.noSubject" in panel
    # 只检查模板与脚本本身，排除由 codeDeliveryParsers 带入的 CodeSnapshot 类型名。
    header_markup = header.split('<script')[0]
    assert 'snapshot' not in header_markup.lower()

    # 提交列表与文件面板
    assert 'code-commit-list' in commits
    assert 'filteredCommits' in commits
    assert "training_core.codeWorkspace.commit.title" in commits
    assert "training_core.codeWorkspace.commit.noSubject" in commits
    assert 'CodeFilePanel' not in files or 'code' in files
    assert 'openDirectory' in files
    assert 'openFile' in files
    assert 'closeFile' in files

    # 数据层四项只读端点
    for expected in (
        'trainingEndpoints.code.repositories',
        'trainingEndpoints.code.branches',
        'trainingEndpoints.code.commits',
        'trainingEndpoints.code.tree',
        'trainingEndpoints.code.file',
        'parseCodeRepositoryList',
        'parseCodeBranchList',
        'parseCodeCommitList',
        'parseCodeTreeList',
        'parseCodeFileContent',
    ):
        assert expected in workspace

    # 管理动作不直接拼远端地址、不用裸 fetch
    for expected in (
        'listComponents',
        'loadComponent',
        'editorComponent',
        'canManage',
        'canOpenEditor',
    ):
        assert expected in actions
    assert 'router.push' not in actions
    assert ':is="actions.editorComponent.value"' in panel
    # 建仓是系统行为，前端动作层不得再提供创建入口
    assert 'managedCreate' not in actions
    assert 'createRepository' not in actions
    for source in (panel, header, commits, files, workspace, actions):
        assert 'fetch(' not in source
        assert 'XMLHttpRequest' not in source
        assert '/plugins/training-workspace/' not in source

    # 挂载点与多语言
    assert 'openCodeManager' in project_source
    assert '<v-window-item value="code" eager :transition="false" :reverse-transition="false">' in project_source

    manifest_names = {entry.get('name') for entry in _frontend_entries()}
    assert 'TrainingCodeManager' not in manifest_names

    for locale_name in ('zh-CN.json', 'en-US.json', 'en.json'):
        locale = json.loads((FRONTEND_DIR / 'i18n' / locale_name).read_text(encoding='utf-8'))
        block = locale['training_core']['codeWorkspace']
        assert block['empty']['autoProvisionTitle']
        assert block['commit']['headers']['subject']
        assert block['errors']['loadFailed']
        # 用户可见文案不再出现「代码快照」概念
        assert 'codeManager' not in locale['training_core']
        # 手动建仓文案随入口一并移除
        assert 'createRepository' not in block['actions']


def test_code_workspace_hides_internal_snapshot_concept() -> None:
    """代码页与概览卡片都不得再向用户暴露「代码快照」内部机制。"""
    for name in (
        'components/ProjectCodeWorkspace.vue',
        'components/code/CodeRepositoryHeader.vue',
        'components/code/CodeCommitList.vue',
        'components/code/CodeFilePanel.vue',
        'components/code/CodeEmptyState.vue',
    ):
        source = _frontend_source(name)
        assert 'codeManager' not in source
        assert '可复现快照' not in source
        assert '快照历史' not in source

    locale = json.loads((FRONTEND_DIR / 'i18n' / 'zh-CN.json').read_text(encoding='utf-8'))

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, str):
            assert '代码快照' not in node
            assert '可复现快照' not in node

    # The submission and preparation-log flows may explicitly name immutable code sources.
    # The repository workspace itself must not expose an internal snapshot manager.
    walk(locale['training_core']['codeWorkspace'])


def test_job_submit_exposes_auto_retry_policy_controls():
    src = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'retry_policy',
        'autoRetryEnabled',
        'autoRetryMaxAttempts',
        'autoRetryBackoffSeconds',
        'failure_types',
        'infrastructure',
        'training_core.jobSubmit.retry.infrastructure',
    ):
        assert expected in src


def test_job_submit_loads_project_scoped_env_preset_versions():
    src = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'trainingEndpoints.projects.envPresetVersions',
        "t('training_core.jobSubmit.versionLabel'",
        "t('training_core.jobSubmit.unnamedVersion'",
        'training-job-submit__runtime :deep(.v-btn-toggle > .v-btn)',
        'training-job-submit__actions > div:last-child :deep(.v-btn)',
        'if (envVersions.value.length === 1)',
        'form.value.envPresetVersionId = envVersions.value[0].id',
    ):
        assert expected in src


def test_job_submit_uses_flat_args_contract_without_budget_or_pricing_ui():
    src = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for forbidden in (
        'BudgetPreview',
        'budgetPreview',
        'budgetPrecheck',
        'project_remaining_gpu_hours',
        'user_pool_remaining_gpu_hours',
        '预估消耗',
        'Object.entries(args).map',
    ):
        assert forbidden not in src
    for expected in (
        'buildArgs(form.value.args)',
        'args.push(safeKey)',
        'if (value !== \'\') args.push(value)',
        'buildEnvVars(form.value.envVars)',
    ):
        assert expected in src


def test_env_preset_dialog_exposes_venv_isolation_fallback_control():
    src = (FRONTEND_DIR / 'components' / 'EnvPresetEditDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'(?:[:<]\s*any\b|\bas\s+any\b)', src) is None
    for expected in (
        'allow_insecure_fallback',
        'setpriv',
        'systemd-run',
        '项目管理员或所有者',
        'training_core.envPresetEdit.hints.insecureFallback',
    ):
        assert expected in src


def test_job_state_badge_has_state_map():
    src = (FRONTEND_DIR / 'components' / 'JobStateBadge.vue').read_text(encoding='utf-8')
    for state in ('queued', 'running', 'completed', 'failed', 'cancelled'):
        assert state in src, f'JobStateBadge 状态映射缺失: {state}'


def test_node_detail_host_slot_uses_jobs_endpoint():
    src = (FRONTEND_DIR / 'HostSlots' / 'NodeDetailJobsTab.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface NodeDetailHostNode',
        'interface NodeJobListItem',
        'interface ListResponse',
        'useTrainingI18n',
        'trainingEndpoints.jobs.list',
        'node_uuid',
        'training_core.nodeDetailJobs.title',
        'training_core.nodeDetailJobs.labels.job',
        'training_core.nodeDetailJobs.headers.job',
        'training_core.nodeDetailJobs.headers.startedAt',
    ):
        assert expected in src
    assert 'Job ID' not in src
    assert '.slice(0, 8)' not in src


def test_template_event_handlers_do_not_use_typescript_annotations():
    bad_files = []
    for path in FRONTEND_DIR.rglob('*.vue'):
        content = path.read_text(encoding='utf-8')
        template_match = re.search(r'<template[\s\S]*?</template>', content, re.IGNORECASE)
        if not template_match:
            continue
        template = template_match.group(0)
        if re.search(r'@[A-Za-z0-9:-]+="[^"]*:\s*any\b', template):
            bad_files.append(path.relative_to(FRONTEND_DIR).as_posix())
    assert not bad_files, f'模板事件处理器包含 TypeScript 注解: {bad_files}'


def test_env_preset_dialog_matches_runner_specs_and_image_registry_api():
    src = (FRONTEND_DIR / 'components' / 'EnvPresetEditDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'(?:[:<]\s*any\b|\bas\s+any\b)', src) is None
    assert 'hostEndpoints' not in src
    assert 'trainingEndpoints.envPresets.containerImages' in src
    assert 'limit: 100' in src
    assert '{ docker_image: image }' in src
    assert 'interface EnvPresetSummary' in src
    assert 'interface ContainerImageItem' in src
    assert 'type EnvPresetSpecJson' in src
    assert 'useTrainingI18n' in src
    assert 'training_core.envPresetEdit.fields.dockerImage' in src
    assert 'training_core.envPresetEdit.validation.imageRequired' in src
    assert 'requirements_text' in src
    assert 'v-file-input' in src
    assert 'onRequirementsFileChange' in src
    assert '.text()' in src
    assert 'architecture' in src
    assert 'platform' in src
    assert 'requirements_url' not in src
    assert 'requirements_sha256' not in src
    assert 'requirements_hash' not in src
    assert 'requirements.txt URL' not in src
    assert 'requirements.txt SHA256' not in src
    assert 'venv_archive_url' not in src
    assert 'version: form.value.version' not in src


def test_env_preset_versions_exposes_wheelhouse_build_action():
    src = _frontend_source('components/EnvPresetVersions.vue')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface EnvPresetVersionItem',
        'interface DeleteResponse',
        'interface BuildResponse',
        'useTrainingI18n',
        'trainingEndpoints.projects.envPresetVersions',
        'trainingEndpoints.envPresets.deleteVersion',
        'trainingEndpoints.envPresets.buildWheelhouse',
        'wheelhouseText',
        'kindLabel',
        'readSpecString',
        'training_core.envPresetVersions.wheelhouse.ready',
        'training_core.envPresetVersions.fields.requirements',
        'data-test="env-preset-requirements-list"',
        'training_core.envPresetVersions.actions.buildWheelhouse',
        'training_core.envPresetVersions.messages.buildSubmitted',
        'mdi-package-variant-closed',
    ):
        assert expected in src


def test_dataset_quality_rule_form_uses_typed_fields_instead_of_free_form_json():
    src = (FRONTEND_DIR / 'DatasetQualityRules.vue').read_text(encoding='utf-8')

    assert 'JSON.parse' not in src
    assert 'configText' not in src
    assert '<div class="text-caption text-medium-emphasis">{{ datasetId }}</div>' not in src
    assert 'v-model.number="config.minimumFileCount"' in src
    assert 'v-model.number="config.nullRatioThreshold"' in src
    assert 'v-model="config.column"' in src
    assert 'function ruleConfigPayload()' in src
    assert 'config_json: ruleConfigPayload()' in src
    assert 'training_core.datasetGovernance.quality.ruleTypes.rowCountMin' in src
    assert 'training_core.datasetGovernance.quality.config.customHint' in src
    assert 'training_core.datasetGovernance.quality.errors.createFailed' in src
    assert 'training_core.datasetGovernance.quality.errors.deleteFailed' in src
    assert 'training_core.datasetGovernance.quality.errors.runCheckFailed' in src
    assert 'training_core.datasetGovernance.quality.errors.loadRulesFailed' in src
    assert 'training_core.datasetGovernance.quality.errors.loadResultsFailed' in src
    assert 'training_core.datasetGovernance.quality.actions.retryRules' in src
    assert 'training_core.datasetGovernance.quality.actions.retryResults' in src
    assert 'training_core.datasetGovernance.quality.empty.resultsTitle' in src
    assert 'training_core.datasetGovernance.quality.loadingResults' in src


def test_dataset_governance_write_actions_follow_explicit_permission_prop():
    parent = (FRONTEND_DIR / 'DatasetDetail.vue').read_text(encoding='utf-8')
    assert 'const canWriteGovernance = computed(() => hasPermission(\'plugin.training-core.dataset.governance.write\'))' in parent
    assert ':can-write="canWriteGovernance"' in parent

    for filename in ('DatasetSchemaPanel.vue', 'DatasetProfilePanel.vue', 'DatasetQualityRules.vue', 'DatasetSliceManager.vue'):
        source = (FRONTEND_DIR / filename).read_text(encoding='utf-8')
        assert 'canWrite?: boolean' in source
        assert 'v-if="canWrite"' in source

    schema = (FRONTEND_DIR / 'DatasetSchemaPanel.vue').read_text(encoding='utf-8')
    assert 'training_core.datasetGovernance.schema.errors.loadFailed' in schema
    assert 'training_core.datasetGovernance.schema.errors.inferFailed' in schema
    assert 'training_core.datasetGovernance.schema.errors.setFailed' in schema
    assert 'training_core.datasetGovernance.schema.actions.retry' in schema
    profile = (FRONTEND_DIR / 'DatasetProfilePanel.vue').read_text(encoding='utf-8')
    assert 'training_core.datasetGovernance.profile.errors.loadFailed' in profile
    assert 'training_core.datasetGovernance.profile.errors.buildFailed' in profile
    assert 'training_core.datasetGovernance.profile.empty.readonlyText' in profile
    slice_source = (FRONTEND_DIR / 'DatasetSliceManager.vue').read_text(encoding='utf-8')
    assert 'training_core.datasetGovernance.slice.errors.loadFailed' in slice_source
    assert 'training_core.datasetGovernance.slice.errors.createFailed' in slice_source
    assert 'training_core.datasetGovernance.slice.errors.deleteFailed' in slice_source
    assert 'training_core.datasetGovernance.slice.empty.readonlyText' in slice_source

    assert 'deleteConfirm' in (FRONTEND_DIR / 'DatasetQualityRules.vue').read_text(encoding='utf-8')
    assert 'deleteConfirm' in (FRONTEND_DIR / 'DatasetSliceManager.vue').read_text(encoding='utf-8')


def test_dataset_detail_wires_branch_upload_tags_and_merge_views():
    src = (FRONTEND_DIR / 'DatasetDetail.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface DatasetDetailItem',
        'interface DatasetBranchSummary',
        'interface DatasetTagItem',
        'useTrainingI18n',
        'trainingEndpoints.datasets.detail',
        'DatasetUploadDialog',
        'DatasetTagList',
        'DatasetMergeDialog',
        'DatasetSchemaPanel',
        'DatasetProfilePanel',
        'DatasetQualityRules',
        'DatasetSliceManager',
        ':branch-id="selectedBranchId"',
        ':version-id="selectedVersionId"',
        '@committed="onUploadCommitted"',
        'versionsRefreshKey',
        'loadDatasetVersions',
        'detail?.default_branch?.id',
        'training_core.datasetDetail.sections.versions',
        'training_core.datasetDetail.tabs.overview',
        'training_core.datasetDetail.overview.filesTitle',
        'training_core.datasetDetail.stats.fileCount',
        'training_core.datasetDetail.stats.totalSize',
        'training_core.datasetDetail.actions.viewLineage',
        'DatasetVersionHistory',
        'formatDateTime',
        'background: rgb(var(--v-theme-surface));',
        'class="dataset-detail__tabs" density="comfortable" show-arrows',
        'const governanceTabs = [\'schema\', \'profile\', \'quality\', \'slices\'] as const',
        'const governanceComponent = computed(() =>',
        'const isGovernanceTab = computed(() =>',
        'v-window v-if="!isGovernanceTab" v-model="detailTab"',
        'formatDateTime(version.created_at)',
        '.dataset-detail__tabs :deep(.v-tab)',
        "hasPermission('plugin.training-core.dataset.write')",
        "hasPermission('plugin.training-core.dataset.governance.read')",
        'v-if="canReadGovernance"',
        'training_core.datasetDetail.errors.loadFailed',
        'training_core.datasetDetail.errors.versionsLoadFailed',
        '@branches-loaded="onBranchesLoaded"',
        'const selectedBranchHeadVersionId = computed(() =>',
        'const selectedHeadVersion = findVersion(selectedBranchHeadVersionId.value)',
        'return !selectedBranchId.value && !selectedBranch.value ? versions.value[0] || null : null',
        'watch(selectedBranchId',
    ):
        assert expected in src
    assert 'default_branch_id' not in src


def test_dataset_versions_keeps_versions_immutable_and_routes_to_supported_read_views():
    src = (FRONTEND_DIR / 'components' / 'DatasetVersions.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface DatasetVersionsDataset',
        'interface DatasetVersionItem',
        'interface DatasetBranchItem',
        'interface DatasetTagItem',
        'useTrainingI18n',
        'loadDatasetVersions',
        'trainingEndpoints.datasets.branches',
        'trainingEndpoints.datasets.tags',
        'training_core.datasetVersions.headers.branch',
        'training_core.datasetVersions.headers.contentHash',
        'training_core.datasetVersions.messages.hashCopied',
        'function browseVersion',
        'function diffVersion',
        '`/plugins/training-core/datasets/${props.dataset.id}/resources`',
        '`/plugins/training-core/datasets/${props.dataset.id}/compare`',
    ):
        assert expected in src
    assert 'trainingEndpoints.datasets.deleteVersion' not in src
    assert 'mdi-delete' not in src


def test_dataset_branch_selector_reads_backend_branch_fact_source():
    src = (FRONTEND_DIR / 'components' / 'DatasetBranchSelector.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert 'watch(() => props.projectId' in src
    assert 'loadBranches()' in src
    assert 'interface DatasetBranchItem' in src
    assert 'trainingEndpoints.datasets.branches' in src
    assert 'training_core.datasetBranchSelector.label' in src


def test_dataset_tag_list_and_merge_dialog_use_real_typed_i18n_contracts():
    tag_src = (FRONTEND_DIR / 'components' / 'DatasetTagList.vue').read_text(encoding='utf-8')
    merge_src = (FRONTEND_DIR / 'components' / 'DatasetMergeDialog.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', tag_src) is None
    assert re.search(r'\bany\b', merge_src) is None
    for expected in (
        'interface DatasetTagItem',
        'useTrainingI18n',
        'training_core.datasetTags.empty',
    ):
        assert expected in tag_src
    for expected in (
        'interface MergeBranchPayload',
        'interface MergeBranchResponse',
        'DatasetBranchSelector',
        'trainingEndpoints.datasets.mergeBranch',
        'training_core.datasetMerge.fields.sourceBranch',
        'training_core.datasetMerge.validation.branchDifferent',
        'showSuccess',
        "emit('merged')",
    ):
        assert expected in merge_src


def test_dataset_formatting_uses_browser_locale_for_time():
    src = (FRONTEND_DIR / 'composables' / 'useFormatting.ts').read_text(encoding='utf-8')
    assert "toLocaleString('zh-CN'" not in src
    assert 'toLocaleString(undefined' in src


def test_dataset_list_uses_typed_i18n_contract():
    src = _frontend_source('TrainingDatasetList.vue')
    loader_src = (FRONTEND_DIR / 'composables' / 'loadDatasetList.ts').read_text(encoding='utf-8')
    assert 'trainingEndpoints.projects.datasets' in loader_src and 'loadDatasetList' in src
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface DatasetListItem',
        'interface DeleteDatasetResponse',
        'useTrainingI18n',
        'loadDatasetList',
        'trainingEndpoints.datasets.delete',
        'training_core.datasetList.title',
        'training_core.datasetList.searchPlaceholder',
        'training_core.datasetList.actions.browseFiles',
        'approval.completed(item.id, response, current)',
        'if (!current()) return',
        'training_core.jobStates.pendingApproval',
        'training-datasets__mobile-list',
        'training-datasets__mobile-card',
        'function datasetEntryKey',
    ):
        assert expected in src


def test_dataset_list_links_to_dataset_detail_page():
    src = _frontend_source('TrainingDatasetList.vue')
    assert re.search(r'\bany\b', src) is None
    assert 'useRouter' in src
    assert 'function openDetail' in src
    assert 'dataset-name-link' in src
    assert '`/plugins/training-core/datasets/${item.id}`' in src
    # Only the dataset-name control is an internal route. A source-provider link may open externally.
    page = (FRONTEND_DIR / 'TrainingDatasetList.vue').read_text(encoding='utf-8')
    controls = re.findall(r'<button[^>]*dataset-name-link[^>]*>', page)
    assert controls and all('openDetail(item)' in control and 'target=' not in control for control in controls)


def test_dataset_list_links_to_resource_explorer_page():
    src = _frontend_source('TrainingDatasetList.vue')
    assert re.search(r'\bany\b', src) is None
    assert 'mdi-folder-open-outline' in src
    assert 'function openResourceExplorer' in src
    assert '`/plugins/training-core/datasets/${item.id}/resources`' in src
    assert 'DatasetFileTree' not in src
    assert 'DatasetFileViewer' not in src


def test_dataset_list_distinguishes_filtered_empty_state_from_unfiltered_empty_state():
    src = _frontend_source('TrainingDatasetList.vue')
    assert 'v-if="hubEntries.length || loading"' in src
    assert 'v-else-if="loadError"' in src
    assert 'v-else-if="hasActiveFilter"' in src
    assert 'StateIllustration name="no-search-results"' in src
    assert 'StateIllustration name="no-datasets"' in src
    assert 'training_core.datasetList.empty.noMatchTitle' in src


def test_pipeline_list_uses_real_permissions_router_and_localized_form_labels():
    src = _frontend_source('TrainingPipelineList.vue')
    assert "hasPermission('plugin.training-core.pipeline.write')" in src
    assert "hasPermission('plugin.training-core.pipeline.run')" in src
    assert 'interface PipelineListResponse' in src
    assert 'const rows = parsePipelineList(data)' in src
    assert 'rows.some(row => !sameUuid(row.project_id, props.projectId))' in src
    assert 'pipelines.value = rows' in src
    assert 'PipelineDetailPanel' in src
    assert 'training-pipeline-list__mobile-list' in src
    assert 'trainingEndpoints.pipelines.runs' in src
    assert 'useRouter' in src
    assert 'router.push(`/plugins/training-core/pipelines/${selectedItem.value.pipeline_id}`)' in src
    assert 'window.location.hash' not in src
    assert ":label=\"'step_key'\"" not in src
    assert ":label=\"'retry'\"" not in src
    assert 'training_core.pipelines.stepKeyInput' in src
    assert 'training_core.pipelines.retryLimit' in src


def test_pipeline_editor_uses_visual_editor_components_and_server_validation():
    src = (FRONTEND_DIR / 'TrainingPipelineEditor.vue').read_text(encoding='utf-8')
    assert 'PipelineNodeLibrary' in src
    assert 'PipelineEditorCanvas' in src
    assert 'PipelineStepConfigPanel' in src
    assert 'PipelineValidationPanel' in src
    assert 'usePipelineDraftValidation' in src
    draft_validation_src = (FRONTEND_DIR / 'composables' / 'usePipelineDraftValidation.ts').read_text(encoding='utf-8')
    assert 'trainingEndpoints.pipelines.validate' in draft_validation_src
    assert 'parsePipelineValidation' in draft_validation_src
    assert 'client.post(trainingEndpoints.pipelines.update' in src
    assert 'supportingDataWarning' in src
    assert 'retrySupportingData' in src
    assert 'v-if="referencesWarning || supportingDataWarning"' in src
    assert 'retry: {{ step.retry_limit' not in src


def test_pipeline_editor_uses_permissions_and_does_not_require_raw_schema_json():
    src = (FRONTEND_DIR / 'TrainingPipelineEditor.vue').read_text(encoding='utf-8')
    assert "hasPermission('plugin.training-core.pipeline.write')" in src
    assert "hasPermission('plugin.training-core.pipeline.run')" in src
    assert 'v-model="contractForm.schema_json"' not in src
    assert 'class="justify-center"' in src


def test_pipeline_run_detail_consumes_the_actual_run_steps_contract():
    src = (FRONTEND_DIR / 'TrainingPipelineRunDetail.vue').read_text(encoding='utf-8')
    assert 'parsePipelineRunDetail' in src
    assert 'PipelineRunEventTimeline' in src
    assert 'training-pipeline-run-detail__lifecycle' in src
    assert 'training_core.pipelines.runPage.tabs.logs' in src
    assert 'training_core.pipelines.runPage.inputs' in src
    assert 'training_core.pipelines.runPage.resources' in src
    assert 'training_core.pipelines.runPage.artifacts' in src
    assert 'training_core.pipelines.runPage.stepLifecycle' in src
    assert 'training_core.pipelines.runPage.runSummary' in src
    assert 'training_core.pipelines.runPage.pollingUnavailable' in src
    assert 'training_core.pipelines.runPage.lineageLoadFailed' in src
    assert 'training_core.pipelines.runPage.retryLineage' in src
    assert 'lineageLoading' in src
    assert 'pollingError' in src
    assert 'overview-bottom-grid' in src
    assert 'rgb(var(--v-theme-surface))' in src
    assert 'training-pipeline-run-detail__lifecycle-time' in src
    assert 'white-space: nowrap' in src
    assert 'overflow-wrap: anywhere; text-overflow: clip; white-space: normal; word-break: break-word;' in src
    assert 'text-overflow: clip' in src
    assert "hasPermission('plugin.training-core.pipeline.run')" in src
    assert 'useTrainingPolling' in src
    assert 'LogTail' in src
    assert 'training_core.pipelines.states.running' in src


def test_env_preset_list_uses_typed_i18n_contract():
    src = _frontend_source('TrainingEnvPresetList.vue')
    assert re.search(r'(?:[:<]\s*any\b|\bas\s+any\b)', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface EnvPresetListItem',
        'interface DeleteResponse',
        'useTrainingI18n',
        'trainingEndpoints.projects.envPresets',
        'trainingEndpoints.envPresets.delete',
        'type EnvPresetStatus',
        "status: options.status.value === 'all' ? undefined : options.status.value",
        "hasPermission('plugin.training-core.project.admin')",
        'training_core.envPresetList.title',
        'training_core.envPresetList.headers.updatedAt',
        'training_core.envPresetList.headers.latestVersion',
        'training_core.envPresetList.filters.searchLabel',
        'training_core.envPresetList.filters.statusLabel',
        'training_core.envPresetList.messages.saved',
        'approval.completed(item.id, response, current)',
        'if (!current()) return',
        'training_core.jobStates.pendingApproval',
    ):
        assert expected in src


def test_dataset_resource_explorer_is_declared_as_full_page():
    pages = _frontend_entries()
    resource_page = next((p for p in pages if (p or {}).get('name') == 'DatasetResourceExplorer'), None)
    assert resource_page is not None, 'manifest 缺失 DatasetResourceExplorer 页面声明'
    assert resource_page.get('entry') == 'DatasetResourceExplorer.vue'
    assert resource_page.get('route') == '/plugins/training-core/datasets/:datasetId/resources'

    src = _frontend_source('DatasetResourceExplorer.vue')
    preview_src = (FRONTEND_DIR / 'components' / 'DatasetResourcePreviewPanel.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface DatasetDetailItem',
        'interface DatasetVersionItem',
        'interface FileItem',
        'useTrainingI18n',
        'trainingEndpoints.datasets.detail',
        'trainingEndpoints.datasets.branches',
        'loadDatasetVersions',
        'DatasetFileTree',
        'DatasetResourcePreviewPanel',
        'isNarrowPhone',
        'mobilePreviewOpen',
        'resource-preview-sheet',
        'location="bottom"',
        'PluginSheetHandle',
        'sm-detail-panel__tools',
        'resource-preview-drawer',
        'desktopPreviewOpen',
        'resource-action-button--desktop',
        'sm-bottom-sheet',
        '@select-file="selectFile"',
        'selectedBranchId',
        'onBranchChange',
        'route.query.branchId',
        'selectBranchForVersion',
        'training_core.datasetResourceExplorer.fields.branch',
        'selectedVersionId',
        'training_core.datasetResourceExplorer.title',
        'currentFolderEntries',
        'parentPrefix',
        'training_core.datasetResourceExplorer.actions.parentDirectory',
        'resource-file-table__row--parent',
    ):
        assert expected in src
    assert 'grid-template-columns: minmax(0, 1fr)' in src
    assert '.resource-panel--tree { display: none; }' in src
    assert 'grid-template-columns: minmax(180px, .72fr) minmax(300px, 1.2fr)' in src
    assert 'training_core.datasetResourceExplorer.empty.selectFile' in preview_src
    assert 'training_core.datasetResourceExplorer.metadata.sha256' in preview_src


def test_training_route_param_resolves_dataset_routes_from_plugin_path():
    src = (FRONTEND_DIR / 'utils' / 'routeParams.ts').read_text(encoding='utf-8')
    assert 'datasetId:' in src
    assert '/plugins/training-core/datasets/' in src


def test_dataset_compare_resolves_project_id_from_dataset_detail_route():
    src = (FRONTEND_DIR / 'DatasetCompare.vue').read_text(encoding='utf-8')
    diff = (FRONTEND_DIR / 'components' / 'DatasetVersionDiff.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert 'datasetProjectId' in src
    assert 'effectiveProjectId' in src
    assert 'interface DatasetDetailItem' in src
    assert 'useTrainingI18n' in src
    assert 'trainingEndpoints.datasets.detail' in src
    assert 'trainingEndpoints.projects.datasetVersions' in src
    assert ':project-id="effectiveProjectId"' in src
    assert 'training_core.datasetCompare.title' in src
    assert 'resolveDatasetVersionCompareSelection' in diff
    assert 'fromVersionId.value = selection.baseVersionId' in diff
    assert 'toVersionId.value = selection.compareVersionId' in diff


def test_dataset_version_diff_uses_typed_i18n_contract():
    src = (FRONTEND_DIR / 'components' / 'DatasetVersionDiff.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface DatasetVersionPayload',
        'interface DiffPayloadFile',
        'interface DiffState',
        'interface BlobDiffPayload',
        'useTrainingI18n',
        'normalizeDiffState(resp)',
        'normalizeBlobDiffPayload(resp)',
        'toLocaleDateString(undefined)',
        'training_core.datasetVersionDiff.fields.baseVersion',
        'training_core.datasetVersionDiff.changeLabels.modified',
        'training_core.datasetVersionDiff.errors.binary',
    ):
        assert expected in src


def test_dataset_file_tree_empty_state_uses_manual_refresh_not_polling():
    src = (FRONTEND_DIR / 'components' / 'DatasetFileTree.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface FileTreeResponse',
        'useTrainingI18n',
        'training_core.datasetFileTree.empty.root',
        'training_core.datasetFileTree.summary',
        'function refresh(): void',
        'void loadAllFiles()',
    ):
        assert expected in src
    assert '@click="refresh"' in src
    assert 'setInterval' not in src
    assert 'thumbnailUrl' not in src


def test_dataset_file_viewer_uses_typed_presigned_meta_and_i18n_errors():
    src = (FRONTEND_DIR / 'components' / 'DatasetFileViewer.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    for expected in (
        'interface PresignedFileMeta',
        'proxyPresignedTarget(meta.presigned_url)',
        'useTrainingI18n',
        'normalizePresignedFileMeta(meta)',
        'extractLoadError(err: unknown)',
        'downloadBlobWithRefresh(',
        'shouldRefreshPresignedUrl(err: unknown)',
        'training_core.datasetFileViewer.errors.s3Forbidden',
        'training_core.datasetFileViewer.errors.s3RequestFailed',
    ):
        assert expected in src


def test_manifest_declares_8_pages_plus_pool_config_component_is_locally_imported():
    pages = _frontend_entries()
    page_names = {(p or {}).get('name') for p in pages}
    expected = {
        'TrainingProjectsList',
        'TrainingProjectDetail',
        'TrainingExperimentDetail',
        'TrainingJobSubmit',
        'TrainingJobDetail',
        'TrainingEnvPresetList',
        'TrainingDatasetList',
        'DatasetResourceExplorer',
    }
    missing = expected - page_names
    assert not missing, f'manifest 缺失前端页面声明: {sorted(missing)}'


def test_gpu_pool_management_ui_is_not_owned_by_training_core():
    assert not (FRONTEND_DIR / 'TrainingGpuResourcePools.vue').exists()
    endpoints = (FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts').read_text(encoding='utf-8')
    assert 'gpuPools:' not in endpoints
    assert 'clusterCapacity:' in endpoints


def test_training_queue_page_wires_scheduler_queue_admin_contract():
    src = (FRONTEND_DIR / 'TrainingQueueView.vue').read_text(encoding='utf-8')
    assert re.search(r'\bany\b', src) is None
    assert "toLocaleString('zh-CN'" not in src
    for expected in (
        'interface QueueEntryItem',
        'interface QueueSnapshotResponse',
        'useTrainingI18n',
        'trainingEndpoints.queue.list',
        'trainingEndpoints.queue.priority',
        'trainingEndpoints.queue.requeue',
        'trainingEndpoints.queue.cancel',
        'training_core.queue.headers.estimatedWait',
        'training_core.queue.messages.priorityUpdated',
        'training_core.queue.messages.invalidPriority',
        'training_core.queue.duration.hoursMinutes',
        'training_core.queue.dialogs.priority.title',
        'training_core.queue.dialogs.requeue.title',
        'training_core.queue.dialogs.cancel.title',
        'training_core.queue.errors.capacityLoadFailed',
        'retryCapacity',
        "hasPermission('plugin.training-core.training.scheduler.admin')",
        'openActionDialog',
        'confirmAction',
        'queueJobTitle',
        'queueEntryKey',
        'training-queue-view__table',
        'training-queue-view__mobile-list',
        'training-queue-view__mobile-card',
        'queue_position',
        'unscheduled_reason',
        'estimated_wait_seconds',
        'wait_seconds',
    ):
        assert expected in src
    assert '/api/plugins/training-scheduler/' not in src
    assert 'pending_reason' not in src
    assert "hasPermission('training.scheduler.admin')" not in src
    assert 'training_core.queue.jobId' not in src
    assert '<v-dialog' in src
    assert '<v-text-field' in src
    assert 'window.prompt' not in src
    assert 'window.confirm' not in src
    assert 'if (!confirm(' not in src


def test_training_frontend_uses_unified_paginated_list_contract():
    offenders = []
    for path in FRONTEND_DIR.rglob('*.vue'):
        src = path.read_text(encoding='utf-8')
        if path.name == 'ProjectDeletionProgress.vue':
            # Typed non-paginated deletion receipt items (not a list API response).
            assert 'items?: { id: string; name?: string; phase: string;' in src
            assert 'props.progress?.items?.filter(item => item.phase === key)' in src
            src = src.replace('props.progress?.items?.filter(item => item.phase === key)', 'receiptItems')
        for marker in ('?.items', 'data?.items', '.data.items', '?.results', 'page_size'):
            if marker in src:
                offenders.append(f'{path.relative_to(FRONTEND_DIR)}: {marker}')
    assert not offenders, '训练前端不得恢复旧分页读取合同: ' + ', '.join(offenders)


def test_job_submit_reuses_idempotency_key_only_for_same_payload():
    """同一训练提交载荷必须复用幂等键，载荷变化后重新生成。"""
    src = (FRONTEND_DIR / 'TrainingJobSubmit.vue').read_text(encoding='utf-8')
    assert 'idempotency_key: string' in src
    assert 'let submitIntent:' in src
    assert "const fingerprint = JSON.stringify({ expId, ...payload, idempotency_key: '' })" in src
    assert "submitIntent = { fingerprint, key: 'ui-job-' + crypto.randomUUID() }" in src
    assert 'payload.idempotency_key = submitIntent.key' in src
    assert 'if (submitting.value || dependencyBlocker.value || codeSelectionBusy.value) return' in src
