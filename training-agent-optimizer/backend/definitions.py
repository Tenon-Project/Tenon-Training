"""Operation definitions for training-agent-optimizer.

Read-only tools and analysis tools are registered through agent-core.
All mutating tools are approval-gated and delegated to training-core.
"""

MODULE_ID = "training-agent-optimizer"

# 只读操作：不改变任何状态，无需审批
PHASE_1A_READONLY_OPERATIONS = (
    "training.list_projects",
    "training.list_experiments",
    "training.list_jobs",
    "training.describe_job",
    "training.get_job_metrics",
    "training.get_job_gpu_series",
    "training.get_budget",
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

WRITE_OPERATIONS = PHASE_1B_WRITE_OPERATIONS + PHASE_4_WRITE_OPERATIONS

# Analysis/optimization operations (read-only suggestions; execution uses submit_job)
PHASE_4_ANALYSIS_OPERATIONS = (
    "training.analyze_curves",   # read-only: analyze training curves for issues
    "training.propose_hpo",      # read-only: propose HPO trial configurations
)
