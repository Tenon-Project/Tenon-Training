from __future__ import annotations


def make_job_spec(**overrides):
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
