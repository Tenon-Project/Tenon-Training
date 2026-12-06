"""Shared test factories for training-runner-docker (importable separately).

Keep separate from ``conftest.py`` to avoid clashing with the project-root
conftest (pytest imports the nearest conftest by name, but other tests
``from conftest import …`` would shadow the wrong module).
"""
from __future__ import annotations


def make_job_spec(**overrides):
    from src.apps.plugin.ports.workload_runner import JobSpecForRunner

    defaults = dict(
        job_id="job-abc-001",
        project_id="proj-xyz",
        env_preset_version_spec={
            "kind": "docker",
            "docker_image": "pytorch/pytorch:2.1.0-cuda12-runtime",
            "memory_limit_bytes": 8 * 1024 ** 3,
            "cpu_limit_cores": 4.0,
        },
        entrypoint="python",
        args=("-m", "train", "--epochs", "10"),
        env_vars=(("FOO", "bar"), ("PYTHONUNBUFFERED", "1")),
        working_dir="/workspace",
        timeout_seconds=3600,
        repro_bundle={"git_commit_sha": "abc123"},
        dataset_version_refs=(),
    )
    defaults.update(overrides)
    return JobSpecForRunner(**defaults)


def make_allocation(**overrides):
    from src.apps.plugin.ports.workload_runner import (
        GpuAllocationForRunner,
        NodeGpuAssignment,
    )

    assignment = NodeGpuAssignment(
        node_uuid=overrides.pop("node_uuid", "node-uuid-1"),
        gpu_indices=overrides.pop("gpu_indices", (0,)),
        rendezvous=None,
    )
    return GpuAllocationForRunner(
        job_id=overrides.pop("job_id", "job-abc-001"),
        assignments=(assignment,),
    )
