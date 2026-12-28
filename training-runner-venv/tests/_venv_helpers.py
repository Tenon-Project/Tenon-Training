"""training-runner-venv 测试共享的工厂函数（可被单独导入）。

刻意与 ``conftest.py`` 分开存放：pytest 会按名称就近导入 conftest，
但其它测试 ``from conftest import …`` 会遮蔽到错误的模块。
"""
from __future__ import annotations


def make_job_spec(**overrides):
    """构造一个默认的 venv 作业规格，并应用关键字覆盖。

    Args:
        overrides: 需要覆盖默认值的 JobSpecForRunner 字段。

    Returns:
        JobSpecForRunner: 填充好默认 venv 预设的作业规格对象。
    """
    from src.apps.plugin.ports.workload_runner import JobSpecForRunner

    defaults = dict(
        job_id="job-abc-001",
        project_id="proj-xyz",
        env_preset_version_spec={
            "kind": "venv",
            "python_version": "3.11",
            "requirements_url": "https://s3.test/requirements.txt?sig=abc",
            "requirements_sha256": "a" * 64,
            "wheelhouse_url": "https://s3.test/wheelhouse.tar.gz?sig=abc",
            "wheelhouse_sha256": "b" * 64,
        },
        entrypoint="python",
        args=("-m", "train", "--epochs", "10"),
        env_vars=(("FOO", "bar"), ("PYTHONUNBUFFERED", "1")),
        working_dir="workspace",
        timeout_seconds=3600,
        repro_bundle={"git_commit_sha": "abc123"},
        dataset_version_refs=(),
    )
    defaults.update(overrides)
    return JobSpecForRunner(**defaults)


def make_allocation(**overrides):
    """构造一个默认的 GPU 分配对象，并应用关键字覆盖。

    Args:
        overrides: 需要覆盖默认值的 node_uuid、gpu_indices、job_id 字段。

    Returns:
        GpuAllocationForRunner: 包含单节点 GPU 分配的作业分配对象。
    """
    from src.apps.plugin.ports.workload_runner import GpuAllocationForRunner, NodeGpuAssignment

    assignment = NodeGpuAssignment(
        node_uuid=overrides.pop("node_uuid", "node-uuid-1"),
        gpu_indices=overrides.pop("gpu_indices", (0,)),
        rendezvous=None,
    )
    return GpuAllocationForRunner(
        job_id=overrides.pop("job_id", "job-abc-001"),
        assignments=(assignment,),
    )
