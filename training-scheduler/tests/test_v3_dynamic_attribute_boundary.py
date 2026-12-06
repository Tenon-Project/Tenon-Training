from __future__ import annotations

from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_V3_SOURCES = (
    _PLUGIN_ROOT / "backend" / "repositories.py",
    _PLUGIN_ROOT / "backend" / "rendezvous_cache.py",
    _PLUGIN_ROOT / "backend" / "services" / "inventory_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "allocation_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "fair_share_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "cancellation_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "completion_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "priority_aging_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "queue_alerts_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "gpu_alerts_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "reconciliation_v3.py",
    _PLUGIN_ROOT / "backend" / "services" / "submission_v3.py",
)
_FORBIDDEN_DYNAMIC_ATTRIBUTES = (
    "getattr(",
    "setattr(",
    "hasattr(",
    "__getattr__",
    "__setattr__",
)


@pytest.mark.parametrize("source_path", _V3_SOURCES, ids=lambda path: path.name)
def test_v3_data_paths_do_not_use_dynamic_attribute_access(source_path: Path) -> None:
    source = source_path.read_text(encoding="utf-8")

    assert not [
        token
        for token in _FORBIDDEN_DYNAMIC_ATTRIBUTES
        if token in source
    ], source_path
