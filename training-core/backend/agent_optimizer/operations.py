"""training-agent-optimizer 的 Agent 工具操作声明。

含只读操作声明与审批门控的写操作声明；分析类为只读的曲线分析与 HPO 试验建议。
"""

from __future__ import annotations

from src.plugin_sdk.system.agent_tools import (
    AgentToolModuleDeclaration,
    AgentToolOperationDeclaration,
)

from .definitions import (
    MODULE_ID,
    PHASE_1A_READONLY_OPERATIONS,
    PHASE_1B_WRITE_OPERATIONS,
    PHASE_4_ANALYSIS_OPERATIONS,
    PHASE_4_WRITE_OPERATIONS,
)


RISK_READ = "read"
RISK_WRITE = "write"
CATEGORY_TRAINING = "training"
REQUIRED_PERMISSION = "plugin.training-core.training.agent.observe"
WRITE_PERMISSION = "plugin.training-core.training.agent.iterate"
# 调度器域工具按调度器自己的读写权限门控（宿主按授予节点精确匹配）。
SCHEDULER_READ_PERMISSION = "plugin.training-core.training.scheduler.read"
# 队列管理写操作是系统级动作：请求人必须已获调度管理员权限，审批只是二次确认。
SCHEDULER_ADMIN_PERMISSION = "plugin.training-core.training.scheduler.admin"


def _op(
    operation_id: str,
    name: str,
    description: str,
    parameters_schema: dict[str, object],
    *,
    required_permission: str = REQUIRED_PERMISSION,
) -> dict[str, object]:
    """构造单条只读操作声明。"""
    return {
        "operation_id": operation_id,
        "name": name,
        "description": description,
        "parameters_schema": parameters_schema,
        "risk_level": RISK_READ,
        "required_permission": required_permission,
        "timeout_seconds": 30,
        "category": CATEGORY_TRAINING,
        "requires_approval": False,
        "requires_2fa": False,
        "source_plugin_id": MODULE_ID,
    }


def _op_write(
    operation_id: str,
    name: str,
    description: str,
    parameters_schema: dict[str, object],
    *,
    required_permission: str = WRITE_PERMISSION,
) -> dict[str, object]:
    """构造单条审批门控的写操作声明。"""
    return {
        "operation_id": operation_id,
        "name": name,
        "description": description,
        "parameters_schema": parameters_schema,
        "risk_level": RISK_WRITE,
        "required_permission": required_permission,
        "timeout_seconds": 60,
        "category": CATEGORY_TRAINING,
        "requires_approval": True,
        "requires_2fa": False,
        "source_plugin_id": MODULE_ID,
    }


def _list_projects() -> dict:
    """声明「列出训练项目」只读操作。"""
    return _op(
        operation_id="training.list_projects",
        name="列出训练项目",
        description="列出当前用户所属的训练项目，用于确认目标项目及 project_id。空列表只表示当前用户没有可见项目。",
        parameters_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    )


def _list_experiments() -> dict:
    """声明「列出实验」只读操作。"""
    return _op(
        operation_id="training.list_experiments",
        name="列出实验",
        description="列出指定项目下的实验，用于选择实验或取得 experiment_id；project_id 应来自用户明确提供或项目查询结果。",
        parameters_schema={
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID（UUID）",
                },
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    )


def _dataset_page(*, versions: bool) -> dict:
    properties = {
        "project_id": {"type": "string", "format": "uuid", "description": "项目 ID"},
        "page": {"type": "integer", "minimum": 1, "default": 1},
        "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
    }
    if versions:
        properties["dataset_id"] = {"type": "string", "format": "uuid", "description": "数据集 ID"}
    return _op(
        operation_id="training.list_dataset_versions" if versions else "training.list_datasets",
        name="查询数据集版本" if versions else "查询项目数据集",
        description=(
            "分页查询指定项目内的数据集版本、文件数、样本数和大小，返回训练所需的版本 ID。"
            if versions else "分页查询项目的数据集、最新版本、归档状态和引用次数。使用返回的数据集 ID 查询版本。"
        ),
        parameters_schema={
            "type": "object", "properties": properties, "additionalProperties": False,
            "required": ["project_id", "dataset_id"] if versions else ["project_id"],
        },
    )


def _list_jobs() -> dict:
    """声明「列出训练任务」只读操作。"""
    return _op(
        operation_id="training.list_jobs",
        name="列出训练任务",
        description="在指定项目内列出训练任务，可按实验和状态过滤。结果受 limit 限制，不代表全部任务；详情与当前状态用 training.describe_job 查询。",
        parameters_schema={
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID（UUID）",
                },
                "experiment_id": {
                    "type": "string",
                    "description": "实验 ID（UUID，可选，按实验过滤）",
                },
                "state": {
                    "type": "string",
                    "description": "任务状态过滤：queued, running, completed, failed, cancelled",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回数量上限",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                },
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    )


def _describe_job() -> dict:
    """声明「描述训练任务」只读操作。"""
    return _op(
        operation_id="training.describe_job",
        name="描述训练任务",
        description="查询已有训练任务的详情与当前状态，用于了解配置、诊断或核对提交及取消结果。job_id 来自用户或任务查询/提交结果，不要猜测。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )


def _get_job_metrics() -> dict:
    """声明「获取任务指标」只读操作。"""
    return _op(
        operation_id="training.get_job_metrics",
        name="获取任务指标",
        description="读取训练任务已上报的指标序列，可按指标名及最近条数筛选。用于比较趋势或为分析提供证据；空结果不等于指标为零或训练失败。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "metric_name": {
                    "type": "string",
                    "description": "指标名称过滤（可选）",
                },
                "last_n": {
                    "type": "integer",
                    "description": "返回最近 N 条记录",
                    "minimum": 1,
                    "maximum": 1000,
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )


def _get_job_gpu_series() -> dict:
    """声明「获取 GPU 时序数据」只读操作。"""
    return _op(
        operation_id="training.get_job_gpu_series",
        name="获取 GPU 时序数据",
        description="查询指定时间窗口内训练任务的 GPU 使用时序，用于判断资源利用情况。缺测不等于空闲；训练质量指标请用 training.get_job_metrics。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "from_ts": {
                    "type": "string",
                    "description": "起始时间戳（ISO 8601）",
                },
                "to_ts": {
                    "type": "string",
                    "description": "结束时间戳（ISO 8601）",
                },
            },
            "required": ["job_id", "from_ts", "to_ts"],
            "additionalProperties": False,
        },
    )


def _get_budget() -> dict:
    """声明「获取预算快照」只读操作。"""
    return _op(
        operation_id="training.get_budget",
        name="获取预算快照",
        description="读取指定项目相关的当前预算快照，用于评估提交或试验计划的资源成本。快照不预留预算，也不代表已获审批。",
        parameters_schema={
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID（UUID）",
                },
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    )


def _submit_job() -> dict[str, object]:
    """构建 Agent 提交训练任务的审批门控写操作声明。"""
    return _op_write(
        operation_id="training.submit_job",
        name="提交训练任务",
        description="用户要求实际训练时向指定项目提交任务，会消耗资源，必须经过宿主审批。先确认项目、配置和预算；pending_approval 表示仍待领域审批，不要重复提交或宣称已运行。获得 job_id 后用 training.describe_job 核对状态。",
        parameters_schema={
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID（UUID）",
                },
                "experiment_id": {
                    "type": "string",
                    "description": "实验 ID（UUID，可选）",
                },
                "name": {
                    "type": "string",
                    "description": "任务名称",
                    "minLength": 1,
                    "maxLength": 200,
                },
                "config": {
                    "type": "object",
                    "description": "目标项目的训练配置；使用用户提供或已有任务中核实的配置字段，不猜测镜像、入口、路径或凭据",
                },
                "estimated_gpu_hours": {
                    "type": "number",
                    "description": "预估 GPU 小时，用于预算判断；依据用户预算或历史运行估算，不代表实际结算值",
                    "minimum": 0,
                },
                "priority": {
                    "type": "string",
                    "enum": ["low", "normal", "high"],
                    "description": "优先级档位：low（最低）、normal（默认）、high（最高），缺省按 normal",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "标签列表",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "同一次提交及其重试复用同一幂等键；确实需要另建任务时才使用新键",
                },
            },
            "required": ["project_id", "name"],
            "additionalProperties": False,
        },
    )


def _kill_job() -> dict:
    """声明「终止训练任务」审批门控写操作。"""
    return _op_write(
        operation_id="training.kill_job",
        name="终止训练任务",
        description="用户要求停止任务时申请取消指定训练任务，必须经过宿主审批；不要仅因指标波动自行取消。请求受理或 pending_approval 不代表已停止，用 training.describe_job 核对最终状态。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )


def _modify_envpreset() -> dict:
    """声明「修改环境预设」审批门控写操作。"""
    return _op_write(
        operation_id="training.modify_envpreset",
        name="修改环境预设",
        description="经审批为已有环境预设创建新的不可变版本，不覆盖旧版本。先确认 preset_id、运行器类型及完整新配置；pending_approval 不是新版本已生效。",
        parameters_schema={
            "type": "object",
            "properties": {
                "preset_id": {
                    "type": "string",
                    "description": "环境预设 ID（UUID）",
                },
                "kind": {
                    "type": "string",
                    "description": "运行器类型",
                    "enum": ["docker", "venv"],
                },
                "spec_json": {
                    "type": "object",
                    "description": "与 kind 对应的完整新版本配置；使用已核实字段并保留仍需使用的设置，不传局部补丁或明文凭据",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "本次版本创建的幂等键；重复请求复用，避免生成重复版本",
                    "minLength": 1,
                    "maxLength": 128,
                },
            },
            "required": ["preset_id", "kind", "spec_json"],
            "additionalProperties": False,
        },
    )


def _delete_dataset() -> dict:
    """声明「删除数据集」审批门控写操作。"""
    return _op_write(
        operation_id="training.delete_dataset",
        name="删除数据集",
        description="用户明确要求删除数据集时使用，须经过审批与引用检查。先确认 dataset_id 和影响范围；被引用或无权限时不要绕过限制，pending_approval 不代表已删除。",
        parameters_schema={
            "type": "object",
            "properties": {
                "dataset_id": {
                    "type": "string",
                    "description": "数据集 ID（UUID）",
                },
            },
            "required": ["dataset_id"],
            "additionalProperties": False,
        },
    )


def _delete_project() -> dict:
    """声明「删除训练项目」审批门控写操作。"""
    return _op_write(
        operation_id="training.delete_project",
        name="删除训练项目",
        description="申请删除指定训练项目及其终态任务、实验和资源记录。仅用于用户明确要求的项目删除；先确认项目及关联影响，须经过审批，pending_approval 不代表已删除。",
        parameters_schema={
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID（UUID）",
                },
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    )


def _delete_experiment() -> dict:
    """声明「删除实验」审批门控写操作。"""
    return _op_write(
        operation_id="training.delete_experiment",
        name="删除实验",
        description="申请删除指定实验及其终态任务。仅用于用户明确要求的实验删除；先确认实验归属和关联任务，须经过审批，pending_approval 不代表已删除。",
        parameters_schema={
            "type": "object",
            "properties": {
                "experiment_id": {
                    "type": "string",
                    "description": "实验 ID（UUID）",
                },
            },
            "required": ["experiment_id"],
            "additionalProperties": False,
        },
    )


def _delete_envpreset() -> dict:
    """声明「删除环境预设」审批门控写操作。"""
    return _op_write(
        operation_id="training.delete_envpreset",
        name="删除环境预设",
        description="申请删除指定环境预设及其全部版本。先确认预设与引用影响；只在用户明确要求时调用，须经过审批，pending_approval 不代表已删除。",
        parameters_schema={
            "type": "object",
            "properties": {
                "preset_id": {
                    "type": "string",
                    "description": "环境预设 ID（UUID）",
                },
            },
            "required": ["preset_id"],
            "additionalProperties": False,
        },
    )


def _analyze_curves() -> dict:
    """声明「分析训练曲线」只读分析操作。"""
    return _op(
        operation_id="training.analyze_curves",
        name="分析训练曲线",
        description="根据已记录的训练指标分析曲线并提出候选检查点建议。用于辅助判断收敛与异常；数据不足或缺少验证指标时不要作确定诊断。不会生成、恢复检查点或修改任务。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "metric_name": {
                    "type": "string",
                    "description": "指标名称（默认 loss）",
                    "default": "loss",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )


def _propose_hpo() -> dict:
    """声明「提议 HPO 试验」只读分析操作。"""
    return _op(
        operation_id="training.propose_hpo",
        name="提议 HPO 试验",
        description="根据用户目标、搜索空间和成本估算生成 Random/Grid/ASHA 候选试验，仅生成建议，不创建或运行训练任务。budget_ok 只是估算判断，不预留项目预算；建议也不保证效果改善。",
        parameters_schema={
            "type": "object",
            "properties": {
                "search_space": {
                    "type": "object",
                    "description": "搜索空间含 name 与 params。params 按参数名映射：type=int/float 使用 low、high 和可选 log（对数范围必须为正）；type=categorical 使用非空 choices。例如 params={lr:{type:float,low:0.0001,high:0.01,log:true}}",
                    "properties": {
                        "name": {"type": "string"},
                        "params": {"type": "object"},
                    },
                },
                "strategy": {
                    "type": "string",
                    "description": "搜索策略：random, grid, asha",
                    "enum": ["random", "grid", "asha"],
                    "default": "random",
                },
                "num_trials": {
                    "type": "integer",
                    "description": "随机搜索试验数量",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 100,
                },
                "num_points_per_dim": {
                    "type": "integer",
                    "description": "网格搜索每维点数",
                    "default": 5,
                    "minimum": 2,
                    "maximum": 20,
                },
                "asha_config": {
                    "type": "object",
                    "description": "ASHA 配置（strategy=asha 时必填）",
                    "properties": {
                        "min_resource": {"type": "integer", "minimum": 1},
                        "max_resource": {"type": "integer", "minimum": 1},
                        "reduction_factor": {"type": "integer", "minimum": 2},
                        "max_concurrent": {"type": "integer", "minimum": 1},
                    },
                },
                "max_total_gpu_hours": {
                    "type": "number",
                    "description": "最大总 GPU 小时预算",
                    "default": 100,
                    "minimum": 0,
                },
                "estimated_gpu_hours_per_trial": {
                    "type": "number",
                    "description": "每个试验预估 GPU 小时",
                    "default": 1.0,
                    "minimum": 0,
                },
                "seed": {
                    "type": "integer",
                    "description": "随机种子（可选，用于可复现性）",
                },
            },
            "required": ["search_space"],
            "additionalProperties": False,
        },
    )


def _list_queue() -> dict:
    """声明「查看调度队列」调度读取操作。"""
    return _op(
        operation_id="training.list_queue",
        name="查看调度队列",
        description="返回当前用户可见的等待 / 分配中 / 已派发队列快照（按项目成员关系过滤）。用于回答排队位置与等待原因；需要调度读取权限，看不到的条目不会出现。",
        parameters_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_READ_PERMISSION,
    )


def _list_gpu_pools() -> dict:
    """声明「列出 资源池」调度读取操作。"""
    return _op(
        operation_id="training.list_gpu_pools",
        name="列出 资源池",
        description="列出集群 资源池的 slug、名称、启用状态与成员摘要，用于确认项目可绑定的资源池；需要调度读取权限。",
        parameters_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_READ_PERMISSION,
    )


def _get_gpu_inventory() -> dict:
    """声明「查看节点 GPU 库存」调度读取操作。"""
    return _op(
        operation_id="training.get_gpu_inventory",
        name="查看节点 GPU 库存",
        description="返回当前用户可见节点的 GPU 库存快照（按厂商/型号/显存聚合、空闲数量与调度原因）。仅展示受权节点；需要调度读取权限。",
        parameters_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_READ_PERMISSION,
    )


def _requeue_job() -> dict:
    """声明「重新入队任务」调度管理写操作。"""
    return _op_write(
        operation_id="training.requeue_job",
        name="重新入队任务",
        description="管理员将异常队列条目重新入队并释放其活跃分配。仅用于卡在分配态且确实需要重新调度的任务；必须经过人工审批，pending_approval 不代表已入队。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "reason": {
                    "type": "string",
                    "description": "重新入队原因（可选，进入审计）",
                    "maxLength": 255,
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_ADMIN_PERMISSION,
    )


def _cancel_job_scheduler() -> dict:
    """声明「取消队列条目」调度管理写操作。"""
    return _op_write(
        operation_id="training.cancel_job",
        name="取消队列条目",
        description="管理员取消异常队列条目并释放其活跃分配，用于清理不会再执行的任务。仅用于用户明确要求的清理；必须经过人工审批，pending_approval 不代表已取消。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "reason": {
                    "type": "string",
                    "description": "取消原因（可选，进入审计）",
                    "maxLength": 255,
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_ADMIN_PERMISSION,
    )


def _adjust_job_priority() -> dict:
    """声明「调整队列优先级」调度管理写操作。"""
    return _op_write(
        operation_id="training.adjust_job_priority",
        name="调整队列优先级",
        description="管理员调整队列条目优先级（-1000..1000，越大越先调度）。仅用于用户明确要求的调序；必须经过人工审批，pending_approval 不代表已生效。",
        parameters_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "训练任务 ID（UUID）",
                },
                "priority": {
                    "type": "integer",
                    "description": "新的优先级（-1000..1000）",
                    "minimum": -1000,
                    "maximum": 1000,
                },
            },
            "required": ["job_id", "priority"],
            "additionalProperties": False,
        },
        required_permission=SCHEDULER_ADMIN_PERMISSION,
    )


ALL_PHASE_1A_SPECS: list[dict] = [
    _list_projects(),
    _list_experiments(),
    _dataset_page(versions=False),
    _dataset_page(versions=True),
    _list_jobs(),
    _describe_job(),
    _get_job_metrics(),
    _get_job_gpu_series(),
    _get_budget(),
    _list_queue(),
    _list_gpu_pools(),
    _get_gpu_inventory(),
]

ALL_PHASE_1B_SPECS: list[dict] = [
    _submit_job(),
    _kill_job(),
]

ALL_PHASE_4_WRITE_SPECS: list[dict] = [
    _modify_envpreset(),
    _delete_dataset(),
    _delete_project(),
    _delete_experiment(),
    _delete_envpreset(),
]

ALL_PHASE_4_ANALYSIS_SPECS: list[dict] = [
    _analyze_curves(),
    _propose_hpo(),
]

# 调度器管理写操作：一律人工审批，执行时要求调度管理员权限
ALL_PHASE_5_WRITE_SPECS: list[dict] = [
    _requeue_job(),
    _cancel_job_scheduler(),
    _adjust_job_priority(),
]

ALL_SPECS: list[dict] = (
    ALL_PHASE_1A_SPECS
    + ALL_PHASE_1B_SPECS
    + ALL_PHASE_4_WRITE_SPECS
    + ALL_PHASE_4_ANALYSIS_SPECS
    + ALL_PHASE_5_WRITE_SPECS
)

_SPECS_BY_ID: dict[str, dict] = {
    spec["operation_id"]: spec for spec in ALL_SPECS
}


def get_spec(operation_id: str) -> dict | None:
    """按操作 ID 查找已注册的操作声明。

    Args:
        operation_id: Agent 工具操作 ID。

    Returns:
        对应的操作声明 dict；未注册时返回 ``None``。
    """
    return _SPECS_BY_ID.get(operation_id)


def build_module_spec() -> AgentToolModuleDeclaration:
    """构造向宿主 Agent 注册的工具模块声明。

    内部操作清单仍是 dict（便于单测与按 id 查找），这里转成 SDK 的
    冻结声明对象——跨进程契约必须是不可变 DTO。

    Returns:
        模块声明；工具执行经 ``invoke_operation`` Hook 回到本插件。
    """
    return AgentToolModuleDeclaration(
        module_id=MODULE_ID,
        display_name="Training Core",
        description="训练项目、实验、环境、数据、任务与调度队列的观察及审批门控写入工具",
        hook_name="invoke_operation",
        operations=tuple(
            AgentToolOperationDeclaration(
                operation_id=str(spec["operation_id"]),
                name=str(spec.get("name") or ""),
                description=str(spec.get("description") or ""),
                parameters_schema=dict(spec.get("parameters_schema") or {}),
                risk_level=str(spec.get("risk_level") or "read"),
                required_permission=str(spec.get("required_permission") or ""),
                category=str(spec.get("category") or "training"),
                timeout_seconds=int(spec.get("timeout_seconds") or 60),
                requires_approval=bool(spec.get("requires_approval", False)),
                requires_2fa=bool(spec.get("requires_2fa", False)),
            )
            for spec in ALL_SPECS
        ),
    )
