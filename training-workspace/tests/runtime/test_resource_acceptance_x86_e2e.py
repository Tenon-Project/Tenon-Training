from src.tests.plugin_modules import plugin_paths_for
from pathlib import Path


PLUGIN_ROOT = plugin_paths_for(__file__).root


def test_x86_resource_acceptance_harness_uses_production_executors_and_scoped_cleanup():
    source = (
        PLUGIN_ROOT / "tests/e2e/test_resource_acceptance_x86_e2e.py"
    ).read_text(encoding="utf-8")

    for identifier in ("R40", "R41", "R42", "R44", "R45"):
        assert f'"{identifier}"' in source
    assert "resource_acceptance.py" in source
    assert "resource_acceptance_executor.py" in source
    assert 'f"label=sm.maintenance.id={self.maintenance_id}"' in source
    assert "snapshot-before.json" in source
    assert "snapshot-after.json" in source
    assert "snapshot-comparison.json" in source
    assert "CgroupV2MemoryHighController" in source
    assert "docker system prune" not in source
    assert "docker volume prune" not in source
    assert "docker network prune" not in source
    assert "shell=True" not in source
