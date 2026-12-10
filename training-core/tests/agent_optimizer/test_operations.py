"""Tests for operation specs — validates shape, immutability, and completeness."""

import pytest

from backend.agent_optimizer.definitions import (
    PHASE_1A_READONLY_OPERATIONS,
    PHASE_1B_WRITE_OPERATIONS,
    PHASE_4_ANALYSIS_OPERATIONS,
    PHASE_4_WRITE_OPERATIONS,
    PHASE_5_SCHEDULER_WRITE_OPERATIONS,
)
from backend.agent_optimizer.operations import (
    ALL_PHASE_1A_SPECS,
    ALL_PHASE_1B_SPECS,
    ALL_PHASE_4_ANALYSIS_SPECS,
    ALL_PHASE_4_WRITE_SPECS,
    ALL_SPECS,
    build_module_spec,
    get_spec,
)


class TestOperationSpecShape:
    @pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["operation_id"])
    def test_has_operation_id(self, spec):
        assert isinstance(spec["operation_id"], str)
        assert spec["operation_id"].strip()

    @pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["operation_id"])
    def test_has_name(self, spec):
        assert isinstance(spec["name"], str)
        assert spec["name"].strip()

    @pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["operation_id"])
    def test_has_description(self, spec):
        assert isinstance(spec["description"], str)
        assert spec["description"].strip()

    @pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["operation_id"])
    def test_has_parameters_schema(self, spec):
        schema = spec["parameters_schema"]
        assert isinstance(schema, dict)
        assert schema.get("type") == "object"

    @pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["operation_id"])
    def test_has_source_plugin_id(self, spec):
        assert spec["source_plugin_id"] == "training-core"


class TestPhase1aSecurityProperties:
    @pytest.mark.parametrize("spec", ALL_PHASE_1A_SPECS, ids=lambda s: s["operation_id"])
    def test_risk_level_is_read(self, spec):
        assert spec["risk_level"] == "read"

    @pytest.mark.parametrize("spec", ALL_PHASE_1A_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_approval_is_false(self, spec):
        assert spec["requires_approval"] is False

    @pytest.mark.parametrize("spec", ALL_PHASE_1A_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_2fa_is_false(self, spec):
        assert spec["requires_2fa"] is False

    @pytest.mark.parametrize("spec", ALL_PHASE_1A_SPECS, ids=lambda s: s["operation_id"])
    def test_required_permission_is_observe(self, spec):
        # 调度器域只读工具按调度读取权限门控，其余只读工具用 agent.observe
        if spec["operation_id"] in {
            "training.list_queue",
            "training.list_gpu_pools",
            "training.get_gpu_inventory",
        }:
            assert spec["required_permission"] == "plugin.training-core.training.scheduler.read"
        else:
            assert spec["required_permission"] == "plugin.training-core.training.agent.observe"


class TestPhase1bSecurityProperties:
    @pytest.mark.parametrize("spec", ALL_PHASE_1B_SPECS, ids=lambda s: s["operation_id"])
    def test_risk_level_is_write(self, spec):
        assert spec["risk_level"] == "write"

    @pytest.mark.parametrize("spec", ALL_PHASE_1B_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_approval_is_true(self, spec):
        assert spec["requires_approval"] is True

    @pytest.mark.parametrize("spec", ALL_PHASE_1B_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_2fa_is_false(self, spec):
        assert spec["requires_2fa"] is False

    @pytest.mark.parametrize("spec", ALL_PHASE_1B_SPECS, ids=lambda s: s["operation_id"])
    def test_required_permission_is_iterate(self, spec):
        assert spec["required_permission"] == "plugin.training-core.training.agent.iterate"


class TestPhase4AnalysisSecurityProperties:
    @pytest.mark.parametrize("spec", ALL_PHASE_4_ANALYSIS_SPECS, ids=lambda s: s["operation_id"])
    def test_risk_level_is_read(self, spec):
        assert spec["risk_level"] == "read"

    @pytest.mark.parametrize("spec", ALL_PHASE_4_ANALYSIS_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_approval_is_false(self, spec):
        assert spec["requires_approval"] is False

    @pytest.mark.parametrize("spec", ALL_PHASE_4_ANALYSIS_SPECS, ids=lambda s: s["operation_id"])
    def test_required_permission_is_observe(self, spec):
        assert spec["required_permission"] == "plugin.training-core.training.agent.observe"


class TestPhase4WriteSecurityProperties:
    @pytest.mark.parametrize("spec", ALL_PHASE_4_WRITE_SPECS, ids=lambda s: s["operation_id"])
    def test_risk_level_is_write(self, spec):
        assert spec["risk_level"] == "write"

    @pytest.mark.parametrize("spec", ALL_PHASE_4_WRITE_SPECS, ids=lambda s: s["operation_id"])
    def test_requires_approval_is_true(self, spec):
        assert spec["requires_approval"] is True

    @pytest.mark.parametrize("spec", ALL_PHASE_4_WRITE_SPECS, ids=lambda s: s["operation_id"])
    def test_required_permission_is_iterate(self, spec):
        assert spec["required_permission"] == "plugin.training-core.training.agent.iterate"


class TestSpecCompleteness:
    def test_phase1a_count_matches_definitions(self):
        assert len(ALL_PHASE_1A_SPECS) == len(PHASE_1A_READONLY_OPERATIONS)

    def test_all_phase1a_ids_present(self):
        spec_ids = {s["operation_id"] for s in ALL_PHASE_1A_SPECS}
        assert spec_ids == set(PHASE_1A_READONLY_OPERATIONS)

    def test_phase1b_count_matches_definitions(self):
        assert len(ALL_PHASE_1B_SPECS) == len(PHASE_1B_WRITE_OPERATIONS)

    def test_all_phase1b_ids_present(self):
        spec_ids = {s["operation_id"] for s in ALL_PHASE_1B_SPECS}
        assert spec_ids == set(PHASE_1B_WRITE_OPERATIONS)

    def test_phase4_write_count_matches_definitions(self):
        assert len(ALL_PHASE_4_WRITE_SPECS) == len(PHASE_4_WRITE_OPERATIONS)

    def test_all_phase4_write_ids_present(self):
        spec_ids = {s["operation_id"] for s in ALL_PHASE_4_WRITE_SPECS}
        assert spec_ids == set(PHASE_4_WRITE_OPERATIONS)

class TestGetSpec:
    def test_returns_spec_for_known_read_id(self):
        spec = get_spec("training.list_projects")
        assert spec is not None
        assert spec["operation_id"] == "training.list_projects"

    def test_returns_spec_for_phase1b_id(self):
        spec = get_spec("training.submit_job")
        assert spec is not None
        assert spec["operation_id"] == "training.submit_job"

    def test_returns_spec_for_kill_job(self):
        spec = get_spec("training.kill_job")
        assert spec is not None
        assert spec["operation_id"] == "training.kill_job"

    def test_returns_spec_for_analyze_curves(self):
        spec = get_spec("training.analyze_curves")
        assert spec is not None
        assert spec["operation_id"] == "training.analyze_curves"

    def test_returns_spec_for_propose_hpo(self):
        spec = get_spec("training.propose_hpo")
        assert spec is not None
        assert spec["operation_id"] == "training.propose_hpo"

    def test_returns_spec_for_phase4_write(self):
        spec = get_spec("training.delete_project")
        assert spec is not None
        assert spec["operation_id"] == "training.delete_project"

    def test_returns_none_for_unknown_id(self):
        assert get_spec("training.nonexistent") is None

class TestBuildModuleSpec:
    def test_returns_declaration(self):
        """返回 SDK 的冻结声明对象（跨进程契约必须不可变）。"""
        from src.plugin_sdk.system.agent_tools import AgentToolModuleDeclaration

        assert isinstance(build_module_spec(), AgentToolModuleDeclaration)

    def test_has_module_id(self):
        spec = build_module_spec()
        assert spec.module_id == "training-core"

    def test_has_display_name(self):
        spec = build_module_spec()
        assert spec.display_name == "Training Core"

    def test_has_description(self):
        spec = build_module_spec()
        assert isinstance(spec.description, str)

    def test_declares_invoke_operation_hook(self):
        """执行经 Hook 回到插件，hook_name 必须与 plugin.yaml 声明一致。"""
        assert build_module_spec().hook_name == "invoke_operation"

    def test_has_operations(self):
        spec = build_module_spec()
        assert isinstance(spec.operations, tuple)
        assert len(spec.operations) == len(ALL_SPECS)

    def test_operations_match_all_specs(self):
        spec = build_module_spec()
        op_ids = {op.operation_id for op in spec.operations}
        expected = (
            set(PHASE_1A_READONLY_OPERATIONS)
            | set(PHASE_1B_WRITE_OPERATIONS)
            | set(PHASE_4_WRITE_OPERATIONS)
            | set(PHASE_4_ANALYSIS_OPERATIONS)
            | set(PHASE_5_SCHEDULER_WRITE_OPERATIONS)
        )
        assert op_ids == expected

    def test_each_operation_has_required_fields(self):
        allowed_risk = {"read", "write", "danger", "system"}
        for op in build_module_spec().operations:
            assert op.operation_id
            assert isinstance(op.parameters_schema, dict)
            assert op.risk_level in allowed_risk
            assert op.timeout_seconds >= 1
