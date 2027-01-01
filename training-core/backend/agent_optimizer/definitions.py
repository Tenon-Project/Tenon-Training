"""Agent 工具操作定义。

只读与分析工具经宿主 Agent 工具模块注册；所有变更类工具一律审批门控，
由 core 的 guard 执行器重放。模块 ID 随并入改为 ``training-core``，
宿主按调用身份校验模块归属。
"""

MODULE_ID = "training-core"

# 只读操作：不改变任何状态，无需审批
PHASE_1A_READONLY_OPERATIONS = (
    "training.list_projects",
    "training.list_experiments",
    "training.list_datasets",
    "training.list_dataset_versions",
    "training.list_jobs",
    "training.describe_job",
    "training.get_job_metrics",
    "training.get_job_gpu_series",
    "training.get_budget",
    # 调度器域只读：队列快照、资源池、节点 GPU 库存
    "training.list_queue",
    "training.list_gpu_pools",
    "training.get_gpu_inventory",
)

# 写操作：默认需要审批，满足条件时自动放行
PHASE_1B_WRITE_OPERATIONS = (
    "training.submit_job",       # threshold-based auto-approve via project policy
    "training.kill_job",         # only if submitted_via=agent AND submitted_by=user
)

PHASE_4_WRITE_OPERATIONS = (
    "training.modify_envpreset",
    "training.delete_dataset",
    "training.delete_project",
    "training.delete_experiment",
    "training.delete_envpreset",
)

# 调度器管理写操作：一律人工审批，执行时要求管理员权限
PHASE_5_SCHEDULER_WRITE_OPERATIONS = (
    "training.requeue_job",
    "training.cancel_job",
    "training.adjust_job_priority",
)

WRITE_OPERATIONS = (
    PHASE_1B_WRITE_OPERATIONS
    + PHASE_4_WRITE_OPERATIONS
    + PHASE_5_SCHEDULER_WRITE_OPERATIONS
)

# Analysis/optimization operations (read-only suggestions; execution uses submit_job)
PHASE_4_ANALYSIS_OPERATIONS = (
    "training.analyze_curves",   # read-only: analyze training curves for issues
    "training.propose_hpo",      # read-only: propose HPO trial configurations
)

# 调度器域只读操作：走调度器服务函数与项目/节点可见性过滤
SCHEDULER_READ_OPERATIONS = (
    "training.list_queue",
    "training.list_gpu_pools",
    "training.get_gpu_inventory",
)
