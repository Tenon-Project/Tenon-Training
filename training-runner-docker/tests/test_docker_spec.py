"""backend.services.docker_spec 容器运行规格构建测试。"""
from __future__ import annotations

import pytest


def test_docker_runner_does_not_export_ide_runtime_group_builder() -> None:
    """docker_spec 不得导出 IDE 运行时分组规格相关符号。"""
    from backend.services import docker_spec

    assert not hasattr(docker_spec, 'DockerRuntimeGroupSpec')
    assert not hasattr(docker_spec, 'build_docker_runtime_group_spec')

from _docker_helpers import make_allocation, make_job_spec


def test_build_spec_uses_image_digest_when_present():
    """提交时记录了镜像摘要则按摘要固定镜像。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(repro_bundle={
        "git_commit_sha": "abc",
        "image_digest_at_submit": "pytorch/pytorch@sha256:" + ("a" * 64),
    })
    spec = build_docker_run_spec(job, make_allocation())
    assert spec.image == "pytorch/pytorch@sha256:" + ("a" * 64)
    assert spec.image_pinned_by_digest is True


def test_default_workspace_and_yolo_cli_options():
    """空工作目录回退到默认工作区，YOLO 训练命令自动补齐绘图开关。"""
    from backend.services.docker_spec import _safe_working_dir, _resolve_process_argv

    for directory in (None, "", " ", "/"):
        assert _safe_working_dir(directory) == "/workspace"
        assert _safe_working_dir(directory, has_code_snapshot=True) == "/workspace/code"
    assert _safe_working_dir("/custom") == "/custom"
    assert _resolve_process_argv("yolo detect train", ("epochs=1",))[1][-1] == "plots=False"
    for option in ("plots=True", "cfg=train.yaml"):
        assert _resolve_process_argv("yolo train", (option,))[1] == ("train", option)
    assert _resolve_process_argv("yolo predict", ())[1] == ("predict",)


def test_build_spec_falls_back_to_tag_when_no_digest():
    """没有镜像摘要时回退使用标签，并标记未按摘要固定。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(repro_bundle={})
    spec = build_docker_run_spec(job, make_allocation())
    assert spec.image == "pytorch/pytorch:2.1.0-cuda12-runtime"
    assert spec.image_pinned_by_digest is False


def test_build_spec_runs_python_script_entrypoint_with_python() -> None:
    """提交页的 ``train.py`` 入口必须转换为 ``python train.py``。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(entrypoint="train.py", args=("--epochs", "1"))
    spec = build_docker_run_spec(job, make_allocation())

    assert spec.entrypoint == ("python",)
    assert spec.command == ("train.py", "--epochs", "1")


def test_build_spec_splits_quoted_command_and_keeps_separate_args() -> None:
    """入口串中的引号参数被正确切分，且与独立 args 合并保序。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(entrypoint='train.py --weights "first run.pt"', args=('--epochs', '2'))
    spec = build_docker_run_spec(job, make_allocation())

    assert spec.entrypoint == ('python',)
    assert spec.command == ('train.py', '--weights', 'first run.pt', '--epochs', '2')


def test_build_spec_rejects_bad_image_digest_format():
    """镜像摘要格式非法时拒绝构建规格。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(repro_bundle={"image_digest_at_submit": "not-a-digest"})
    with pytest.raises(ValueError, match="image_digest_at_submit"):
        build_docker_run_spec(job, make_allocation())


def test_build_spec_rejects_bad_image_tag_format():
    """镜像名含注入字符时拒绝构建规格。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "docker",
        "docker_image": "evil; rm -rf /",
    })
    with pytest.raises(ValueError, match="docker_image"):
        build_docker_run_spec(job, make_allocation())


def test_build_spec_requires_docker_image_when_no_digest():
    """既无摘要又缺镜像名时明确报错。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(env_preset_version_spec={"kind": "docker"})
    with pytest.raises(ValueError, match="docker_image 缺失"):
        build_docker_run_spec(job, make_allocation())


def test_build_spec_injects_sm_training_job_id_first():
    """平台系统环境变量注入在用户变量之前且顺序固定。"""
    from backend.services.docker_spec import (
        ENV_COMPAT_JOB_ID_KEY,
        ENV_JOB_ID_KEY,
        ENV_PROJECT_ID_KEY,
        ENV_WORKLOAD_ID_KEY,
        build_docker_run_spec,
    )

    job = make_job_spec(env_vars=(("USER_ENV", "value"),))
    spec = build_docker_run_spec(job, make_allocation())
    assert spec.env[0] == (ENV_JOB_ID_KEY, "job-abc-001")
    assert spec.env[1] == (ENV_WORKLOAD_ID_KEY, "job-abc-001")
    assert spec.env[2] == (ENV_COMPAT_JOB_ID_KEY, "job-abc-001")
    assert spec.env[3] == (ENV_PROJECT_ID_KEY, "proj-xyz")
    assert ("USER_ENV", "value") in spec.env


def test_build_spec_user_cannot_override_sm_system_env():
    """用户无法覆盖 SM_ 系统环境变量，敏感追踪令牌被剔除。"""
    from backend.services.docker_spec import ENV_JOB_ID_KEY, ENV_TRACKING_TOKEN_KEY, build_docker_run_spec

    job = make_job_spec(env_vars=((ENV_JOB_ID_KEY, "ATTACKER-JOB-ID"), (ENV_TRACKING_TOKEN_KEY, "evil")))
    spec = build_docker_run_spec(job, make_allocation())
    sm_values = [v for k, v in spec.env if k == ENV_JOB_ID_KEY]
    assert sm_values == ["job-abc-001"], (
        "user cannot override SM_TRAINING_JOB_ID; system value wins"
    )
    assert (ENV_TRACKING_TOKEN_KEY, "evil") not in spec.env


def test_build_spec_keeps_hpo_params():
    """调参超参数属于任务参数，不得被 SM_ 保留前缀的覆盖防护丢弃。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(env_vars=(
        ("SM_HPO_PARAM_LR", "0.01"), ("SM_HPO_PARAM_BATCH_SIZE", "32"), ("SM_OTHER", "bad"),
    ))
    spec = build_docker_run_spec(job, make_allocation())
    assert ("SM_HPO_PARAM_LR", "0.01") in spec.env
    assert ("SM_HPO_PARAM_BATCH_SIZE", "32") in spec.env
    assert ("SM_OTHER", "bad") not in spec.env


def test_build_spec_accepts_internal_tracking_system_env():
    """内部追踪系统环境变量可经预设显式注入容器。"""
    from backend.services.docker_spec import (
        ENV_RUN_ID_KEY,
        ENV_TRACKING_TOKEN_KEY,
        INTERNAL_SYSTEM_ENV_VARS_KEY,
        build_docker_run_spec,
    )

    job = make_job_spec(env_preset_version_spec={
        "kind": "docker",
        "docker_image": "img:tag",
        INTERNAL_SYSTEM_ENV_VARS_KEY: (
            (ENV_RUN_ID_KEY, "run-1"),
            (ENV_TRACKING_TOKEN_KEY, "smt_token"),
        ),
    })
    spec = build_docker_run_spec(job, make_allocation())
    assert (ENV_RUN_ID_KEY, "run-1") in spec.env
    assert (ENV_TRACKING_TOKEN_KEY, "smt_token") in spec.env


def test_build_spec_gpu_indices_formatted_correctly():
    """GPU 索引同时写入规格字段、CUDA 环境变量与节点载荷。"""
    from backend.services.docker_spec import (
        ENV_ASSIGNED_GPU_INDICES_KEY,
        build_docker_run_spec,
    )

    spec = build_docker_run_spec(
        make_job_spec(env_vars=(("CUDA_DEVICE_ORDER", "FASTEST_FIRST"),)), make_allocation(gpu_indices=(0, 2, 3)),
    )
    assert spec.gpu_indices == (0, 2, 3)
    assert [value for key, value in spec.env if key == "CUDA_DEVICE_ORDER"] == ["PCI_BUS_ID"]
    assert ('CUDA_VISIBLE_DEVICES', '0,1,2') in spec.env
    assert (ENV_ASSIGNED_GPU_INDICES_KEY, '0,2,3') in spec.env
    payload = spec.to_node_payload()
    assert payload["gpus"] == "device=0,2,3"


def test_build_spec_no_gpu_indices_yields_empty_gpus_field():
    """未分配 GPU 时不注入 CUDA 变量，节点载荷的 gpus 为空串。"""
    from backend.services.docker_spec import build_docker_run_spec

    spec = build_docker_run_spec(
        make_job_spec(), make_allocation(gpu_indices=()),
    )
    assert spec.gpu_indices == ()
    assert all(key != 'CUDA_VISIBLE_DEVICES' for key, _value in spec.env)
    assert spec.to_node_payload()["gpus"] == ""


def test_build_spec_mounts_use_managed_workspace_relative_sources() -> None:
    """Runner 插件不得声明或推断节点宿主机绝对路径。"""
    from backend.services.docker_spec import (
        CHECKPOINT_CONTAINER_PATH,
        WORKSPACE_CONTAINER_PATH,
        build_docker_run_spec,
    )

    spec = build_docker_run_spec(make_job_spec(job_id="job-1"), make_allocation(job_id="job-1"))
    # 首项是工作区根（挂到 /workspace），其后是 checkpoints。
    root_source, root_container = spec.mounts[0]
    assert root_source == ""
    assert root_container == WORKSPACE_CONTAINER_PATH
    source, container = spec.mounts[1]
    assert source == "checkpoints"
    assert container == CHECKPOINT_CONTAINER_PATH
    for payload_mount in spec.to_node_payload()["mounts"]:
        assert payload_mount["type"] == "managed_workspace"
        assert not payload_mount["source"].startswith("/")


def test_to_node_payload_declares_generic_managed_workspace():
    """Runner 只能通过节点通用工作区契约准备可写目录。

    ``""`` 表示工作区根本身：它被挂到容器 ``/workspace``，而镜像内该路径归
    root，容器以 nobody 运行时无法在其中创建 outputs 等子目录。因此工作区根
    必须与 checkpoints 一起声明为可写目录，由节点 chown 给容器用户。
    """
    from backend.services.docker_spec import build_docker_run_spec

    payload = build_docker_run_spec(
        make_job_spec(job_id="job-workspace-1"),
        make_allocation(job_id="job-workspace-1"),
    ).to_node_payload()

    assert payload["managed_workspace"] == {
        "workspace_id": "job-workspace-1",
        "writable_directories": ["", "checkpoints"],
    }


def test_workspace_root_is_mounted_over_the_image_path():
    """工作区根必须覆盖镜像自带 /workspace，否则非 root 容器无法写产物。

    回归背景：镜像内 ``/workspace`` 是 ``root:root 755``，容器以 ``user``
    （默认 nobody）运行。仅挂载 ``/workspace/<sub>`` 时 ``/workspace`` 仍是镜像
    里的 root 目录，训练进程连 ``/workspace/outputs`` 都建不出来：

        $ docker run --rm --user nobody <image> sh -c 'mkdir -p /workspace/outputs'
        mkdir: cannot create directory '/workspace/outputs': Permission denied
    """
    from backend.services.docker_spec import (
        WORKSPACE_CONTAINER_PATH,
        build_docker_run_spec,
    )

    spec = build_docker_run_spec(make_job_spec(job_id="job-1"), make_allocation(job_id="job-1"))
    targets = [target for _source, target in spec.mounts]

    assert WORKSPACE_CONTAINER_PATH in targets
    # 工作区根必须排在其子目录之前，否则子挂载会先占位。
    assert targets.index(WORKSPACE_CONTAINER_PATH) == 0


def test_build_spec_materializes_declared_datasets_and_expands_workspace_placeholder():
    """数据集挂载被物化，命令中的工作区占位符展开为容器路径。"""
    from backend.services.docker_spec import (
        DATASET_CONTAINER_PATH,
        ENV_WORKSPACE_ROOT_KEY,
        build_docker_run_spec,
    )

    dataset_refs = ({
        "version_id": "version-1",
        "content_hash": "a" * 64,
        "files": [{
            "path": "data.yaml",
            "sha256": "b" * 64,
            "size_bytes": 12,
            "presigned_url": "https://objects.invalid/data.yaml?signature=secret",
        }],
    },)
    spec = build_docker_run_spec(
        make_job_spec(
            dataset_version_refs=dataset_refs,
            args=("data=${SM_WORKSPACE_ROOT}/datasets/version-1/data.yaml",),
        ),
        make_allocation(),
    )
    payload = spec.to_node_payload()

    assert ("datasets", DATASET_CONTAINER_PATH) in spec.mounts
    assert spec.command == ("data=/workspace/datasets/version-1/data.yaml",)
    assert (ENV_WORKSPACE_ROOT_KEY, "/workspace") in spec.env
    assert payload["dataset_version_refs"] == list(dataset_refs)
    dataset_mount = next(item for item in payload["mounts"] if item["source"] == "datasets")
    assert dataset_mount == {
        "source": "datasets",
        "target": "/workspace/datasets",
        "type": "managed_workspace",
        "mode": "ro",
    }


def test_build_spec_mounts_verified_code_snapshot_and_forwards_reference():
    """代码快照必须挂载到容器工作目录并原样交给 Node 校验下载。"""
    from backend.services.docker_spec import (
        CHECKPOINT_CONTAINER_PATH,
        CODE_CONTAINER_PATH,
        build_docker_run_spec,
    )

    code_ref = {
        'snapshot_id': 'snapshot-123',
        'object_key': 'code-snapshots/project/snapshot-123/source.tar.gz',
        'content_hash': 'a' * 64,
        'archive_format': 'tar.gz',
        'presigned_url': 'https://s3.test/download',
    }
    spec = build_docker_run_spec(
        make_job_spec(job_id='job-code-1', code_repo_ref=code_ref),
        make_allocation(job_id='job-code-1'),
    )

    assert ('code', CODE_CONTAINER_PATH) in spec.mounts
    payload = spec.to_node_payload()
    assert payload['code_repo_ref'] == code_ref
    mount_modes = {item['target']: item['mode'] for item in payload['mounts']}
    assert mount_modes[CODE_CONTAINER_PATH] == 'ro'
    assert mount_modes[CHECKPOINT_CONTAINER_PATH] == 'rw'
    assert all(item['type'] == 'managed_workspace' for item in payload['mounts'])
    assert all(not item['source'].startswith('/') for item in payload['mounts'])


def test_build_spec_code_snapshot_defaults_working_dir_to_code_mount() -> None:
    """携带代码快照且未指定工作目录时必须从代码挂载目录启动。"""
    from backend.services.docker_spec import CODE_CONTAINER_PATH, build_docker_run_spec

    code_ref = {
        'snapshot_id': 'snapshot-default-cwd',
        'object_key': 'code-snapshots/project/source.tar.gz',
        'content_hash': 'b' * 64,
        'archive_format': 'tar.gz',
        'presigned_url': 'https://s3.test/download',
    }
    spec = build_docker_run_spec(
        make_job_spec(working_dir='/', code_repo_ref=code_ref),
        make_allocation(),
    )

    assert spec.working_dir == CODE_CONTAINER_PATH


def test_build_spec_labels_set_for_audit():
    """容器标签写入任务、项目与插件归属，供审计追溯。"""
    from backend.services.docker_spec import (
        LABEL_JOB_ID,
        LABEL_PLUGIN,
        LABEL_PLUGIN_VALUE,
        LABEL_PROJECT_ID,
        build_docker_run_spec,
    )

    spec = build_docker_run_spec(make_job_spec(), make_allocation())
    labels = dict(spec.labels)
    assert labels[LABEL_JOB_ID] == "job-abc-001"
    assert labels[LABEL_PROJECT_ID] == "proj-xyz"
    assert labels[LABEL_PLUGIN] == LABEL_PLUGIN_VALUE


def test_build_spec_memory_and_cpu_limits_pulled_from_env_preset():
    """内存与 CPU 限额取自环境预设版本规格。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "docker",
        "docker_image": "img:tag",
        "memory_limit_bytes": 16 * 1024 ** 3,
        "cpu_limit_cores": 8,
    })
    spec = build_docker_run_spec(job, make_allocation())
    assert spec.memory_limit_bytes == 16 * 1024 ** 3
    assert spec.cpu_limit_cores == 8.0


def test_build_spec_memory_cpu_optional():
    """预设未声明限额时内存与 CPU 字段为 None。"""
    from backend.services.docker_spec import build_docker_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "docker",
        "docker_image": "img:tag",
    })
    spec = build_docker_run_spec(job, make_allocation())
    assert spec.memory_limit_bytes is None
    assert spec.cpu_limit_cores is None


def test_build_spec_rejects_multi_assignment_phase_1a():
    """单节点阶段拒绝多节点 GPU 分配。"""
    from backend.services.docker_spec import build_docker_run_spec
    from src.apps.plugin.ports.workload_runner import (
        GpuAllocationForRunner,
        NodeGpuAssignment,
    )

    alloc = GpuAllocationForRunner(
        job_id="job-abc-001",
        assignments=(
            NodeGpuAssignment(node_uuid="n1", gpu_indices=(0,)),
            NodeGpuAssignment(node_uuid="n2", gpu_indices=(1,)),
        ),
    )
    with pytest.raises(ValueError, match="仅支持单节点"):
        build_docker_run_spec(make_job_spec(), alloc)


def test_build_spec_rejects_rendezvous_phase_1a():
    """单节点阶段拒绝携带 rendezvous 的分配。"""
    from backend.services.docker_spec import build_docker_run_spec
    from src.apps.plugin.ports.workload_runner import (
        GpuAllocationForRunner,
        NodeGpuAssignment,
        RendezvousSpec,
    )

    rdzv = RendezvousSpec(
        master_addr="10.0.0.1",
        master_port=29500,
        world_size=2,
        rank=0,
        node_rank=0,
        rdzv_secret="topsecret",
    )
    alloc = GpuAllocationForRunner(
        job_id="job-abc-001",
        assignments=(NodeGpuAssignment(
            node_uuid="n1", gpu_indices=(0,), rendezvous=rdzv,
        ),),
    )
    with pytest.raises(ValueError, match="rendezvous"):
        build_docker_run_spec(make_job_spec(), alloc)


def test_build_spec_container_name_sanitizes_unsafe_chars():
    """容器名中的不安全字符被替换，拼接进 shell 字符串仍安全。"""
    from backend.services.docker_spec import build_docker_run_spec

    # 尽管 job_id 本应是 UUID4，这里仍防御上游缺陷
    job = make_job_spec(job_id="job;rm-1")
    alloc = make_allocation(job_id="job;rm-1")
    spec = build_docker_run_spec(job, alloc)
    # 容器名中不含分号，即使被拼进 shell 字符串也安全
    assert ";" not in spec.container_name
    # 不安全字符被替换为短横线
    assert "rm-1" in spec.container_name


def test_to_node_payload_round_trip_keys():
    """节点载荷包含全部必需键，env 为键值对列表。"""
    from backend.services.docker_spec import build_docker_run_spec

    spec = build_docker_run_spec(make_job_spec(), make_allocation())
    payload = spec.to_node_payload()
    for k in ("image", "name", "entrypoint", "command", "env", "working_dir",
              "gpus", "mounts", "labels", "memory", "cpu_limit",
              "image_pinned_by_digest"):
        assert k in payload, f"missing key {k!r} in node payload"
    assert isinstance(payload["env"], list)
    assert {"key", "value"} <= set(payload["env"][0].keys())


def test_container_home_and_tmpdir_point_at_writable_workspace():
    """HOME/TMPDIR 必须落在可写工作区。

    容器工作目录是只读代码挂载点 ``/workspace/code``，镜像内 ``$HOME`` 与
    ``/tmp`` 对非 root 用户不可写。训练框架往这些位置落缓存/临时文件时直接失败：

        OSError: [Errno 30] Read-only file system: '.yolov8n.pt.<hash>.part'
    """
    from backend.services.docker_spec import (
        WORKSPACE_CONTAINER_PATH,
        build_docker_run_spec,
    )

    spec = build_docker_run_spec(make_job_spec(), make_allocation())
    env = dict(spec.env)

    assert env["HOME"] == WORKSPACE_CONTAINER_PATH
    assert env["TMPDIR"] == WORKSPACE_CONTAINER_PATH


def test_job_declared_home_wins_over_the_default():
    """任务显式声明的 HOME 必须保留，平台只补默认值。"""
    from backend.services.docker_spec import WORKSPACE_CONTAINER_PATH, build_docker_run_spec

    job = make_job_spec(env_vars=(("HOME", "/custom/home"),))
    spec = build_docker_run_spec(job, make_allocation())
    env = dict(spec.env)

    assert env["HOME"] == "/custom/home"
    assert env["TMPDIR"] == WORKSPACE_CONTAINER_PATH


def test_to_node_payload_includes_container_hardening():
    """H13: 容器规格含 user/cap_drop/security_opt 硬化字段。"""
    from backend.services.docker_spec import build_docker_run_spec

    spec = build_docker_run_spec(make_job_spec(), make_allocation())
    payload = spec.to_node_payload()
    assert payload["user"] == "nobody"
    assert payload["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in payload["security_opt"]
