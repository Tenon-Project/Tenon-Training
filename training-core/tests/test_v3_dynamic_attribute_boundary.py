from __future__ import annotations

import ast
from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_V3_SOURCES = (
    _PLUGIN_ROOT / "backend" / "repositories" / "archive_materialization.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "code_snapshot_materialization.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "code_snapshot_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "comparison_sets.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "dataset_version_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "env_preset_version_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "experiment_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "experiment_reports.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "project_access.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "project_authorization.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "reconciler.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "log_ingest.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "run_comparison_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "saved_views.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "settlement.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "tracking_run_reads.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "tensorboard_ingest.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "tensorboard_sessions.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "unified_timeline.py",
    _PLUGIN_ROOT / "backend" / "repositories" / "training_job_states.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_comparison_sets.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_experiment_reports.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_run_comparison.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_saved_views.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_scheduler_job_state.py",
    _PLUGIN_ROOT / "backend" / "services" / "code_snapshot_worker_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "archival_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "reconciler_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "log_ingest_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "tensorboard_ingest_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "tensorboard_session_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "tensorboard_prepare_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "workers_live_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "tensorboard_http_live_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "unified_timeline.py",
    _PLUGIN_ROOT / "backend" / "services" / "settlement_v3.py",
)
_FORBIDDEN_DYNAMIC_ATTRIBUTES = (
    "getattr(",
    "setattr(",
    "hasattr(",
    "__getattr__",
    "__setattr__",
    "__getattribute__",
)
_DISPATCH_STATE_SOURCES = (
    _PLUGIN_ROOT / "backend" / "repositories" / "training_job_states.py",
    _PLUGIN_ROOT / "backend" / "services" / "v3_scheduler_job_state.py",
)
_ALLOWED_DISPATCH_STATE_IMPORTS = {
    "training_job_states.py": {
        "__future__",
        "datetime",
        "types",
        "unicodedata",
        "src.plugin_sdk.data",
        "src.plugin_sdk.errors",
        "src.plugin_sdk.time",
        "..models",
        "..scheduler.repositories",
        ".cancellation_fence",
        ".dispatch_ledger",
    },
    "v3_scheduler_job_state.py": {
        "__future__",
        "src.plugin_sdk.data",
        "..repositories.training_job_states",
    },
}
_REMOVED_GENERIC_STATE_SURFACE = (
    "SchedulerJobStateTransition",
    "TrainingJobStateRecord",
    "TrainingJobStateRepository",
    "transition_for_project",
)


@pytest.mark.parametrize("source_path", _V3_SOURCES, ids=lambda path: path.name)
def test_v3_data_paths_do_not_use_dynamic_attribute_access(source_path: Path) -> None:
    source = source_path.read_text(encoding="utf-8")

    assert not [
        token
        for token in _FORBIDDEN_DYNAMIC_ATTRIBUTES
        if token in source
    ], source_path


@pytest.mark.parametrize(
    "source_path",
    _DISPATCH_STATE_SOURCES,
    ids=lambda path: path.name,
)
def test_dispatch_state_v3_uses_only_exact_public_and_local_imports(
    source_path: Path,
) -> None:
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add(f"{'.' * node.level}{node.module or ''}")

    assert imports == _ALLOWED_DISPATCH_STATE_IMPORTS[source_path.name]
    if source_path.name == "training_job_states.py":
        # The only new local dependencies are the durable dispatch and cancel
        # fences, and the allocation-guard repository. Exact names only.
        imports_by_module = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                key = f"{'.' * node.level}{node.module or ''}"
                imports_by_module.setdefault(key, set()).update(alias.name for alias in node.names)
        assert imports_by_module[".dispatch_ledger"] == {"active", "before_commit", "set_phase"}
        assert imports_by_module[".cancellation_fence"] == {"pending_fence"}
        assert imports_by_module["..scheduler.repositories"] == {
            "SchedulerDataRepository", "CANCEL_CLEANUP_PENDING_MARKER",
        }


def test_dispatch_state_v3_has_no_removed_generic_transition_surface() -> None:
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            *_DISPATCH_STATE_SOURCES,
            _PLUGIN_ROOT / "backend" / "repositories" / "__init__.py",
        )
    )

    assert not [
        name
        for name in _REMOVED_GENERIC_STATE_SURFACE
        if name in source
    ]


def test_legacy_tensorboard_session_service_is_removed() -> None:
    assert not (_PLUGIN_ROOT / "backend" / "services" / "tensorboard_session.py").exists()
