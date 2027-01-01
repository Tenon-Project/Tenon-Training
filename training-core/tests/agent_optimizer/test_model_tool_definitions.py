"""训练模块工具定义投影到 Agent 模型工具的正向测试。

验证 build_module_spec 产出的操作规格经 _spec_from_operation 转换后，
在各权限模式下到达 LLM 的描述、JSON Schema、审批标记与权限码均正确。
"""
from dataclasses import asdict

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from backend.agent_optimizer.operations import build_module_spec
from src.apps.agent import agents
from src.apps.agent.tools.base import RiskLevel
from src.apps.agent.tools.modes import PermissionMode
from src.apps.agent.tools.plugin_tools import _spec_from_operation


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", sorted(PermissionMode.ALL))
async def test_declared_tools_reach_model_with_approval_and_schema(monkeypatch, mode):
    """验证声明的工具按权限模式到达模型且携带审批标记与正确 Schema。"""
    module = build_module_spec()
    specs = tuple(
        _spec_from_operation(module.module_id, module.hook_name, asdict(operation))
        for operation in module.operations
    )
    monkeypatch.setattr(agents, "all_tool_specs", lambda: specs)
    captured = {}

    def respond(messages, info):
        """模型替身：捕获到达的工具定义并返回固定文本。"""
        current = {tool.name: tool for tool in info.function_tools}
        assert "search_tools" in current
        previous = [part.content for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
        if not previous:
            assert set(current) == {"search_tools"}
        captured.update({name: tool for name, tool in current.items() if name != "search_tools"})
        page = previous[-1]["next_page"] if previous else 1
        if page:
            return ModelResponse(parts=[ToolCallPart("search_tools", {"page": page}, tool_call_id=f"training-{page}")])
        return ModelResponse(parts=[TextPart("已读取工具定义")])

    agent, profile = agents.build_agent(FunctionModel(respond), agents.AgentProfile(mode=mode))
    await agent.run("查看训练工具能力", deps=profile)

    expected = {
        spec.name: spec for spec in specs
        if mode in PermissionMode.WRITE_ALLOWED or spec.risk_level is RiskLevel.READ
    }
    assert captured.keys() == expected.keys()
    for name, spec in expected.items():
        assert captured[name].description == spec.description
        assert captured[name].parameters_json_schema == spec.parameters_schema
        assert spec.plugin_id == module.module_id
        if spec.risk_level is RiskLevel.WRITE:
            assert spec.requires_approval is True
            permission = (
                "training.scheduler.admin"
                if name in {
                    "training.requeue_job", "training.cancel_job", "training.adjust_job_priority",
                }
                else "training.agent.iterate"
            )
            assert spec.required_permission == f"plugin.training-core.{permission}"
