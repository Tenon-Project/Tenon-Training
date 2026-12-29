"""docker_spec — 从 JobSpecForRunner + GpuAllocationForRunner 构建 Docker 运行规格。

输出 ``DockerRunSpec``（frozen dataclass）描述节点端 docker create / start 所需
的全部字段；不实际执行 docker 命令。lifecycle 层将该 spec 序列化为节点
``docker:request`` payload。

字段约定：
- 镜像优先用 ``repro_bundle['image_digest_at_submit']``（content-addressable）；
  若空则回退 ``env_preset_version_spec['docker_image']`` 标签形式，并 log warning。
- 注入 ``SM_TRAINING_JOB_ID=<job_id>``、``SM_WORKLOAD_ID``、``SM_JOB_ID``、
  ``SM_PROJECT_ID``，
  per-process GPU collector 通过
  ``/proc/<pid>/environ`` 读取归因。
- GPU 指派以 ``--gpus device=<index,index>`` 字段形式记录在 spec 中，节点端
  转换为 docker `--gpus` 选项。
- checkpoint 挂载点仅声明托管工作区相对源 ``checkpoints``，由节点解析本地
  绝对路径后挂载到 ``/workspace/checkpoints``。
- labels：``sm.training.job_id`` / ``sm.training.project_id`` /
  ``sm.training.plugin``。

安全约束（security test 覆盖）：
- 任何字符串值都用字面量注入（labels/env），不做 shell escape；
  节点端 docker SDK 直接读字典，没有 shell 注入面。
- 镜像名/digest 必须通过 ``_validate_image_ref`` 限制字符集。
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Mapping, Optional, Tuple

from src.plugin_sdk import Log


CHECKPOINT_CONTAINER_PATH = "/workspace/checkpoints"
INPUT_CONTAINER_PATH = "/workspace/inputs"
OUTPUT_CONTAINER_PATH = "/workspace/outputs"
CODE_CONTAINER_PATH = "/workspace/code"
DATASET_CONTAINER_PATH = "/workspace/datasets"
WORKSPACE_CONTAINER_PATH = "/workspace"

LABEL_JOB_ID = "sm.training.job_id"
LABEL_PROJECT_ID = "sm.training.project_id"
LABEL_PLUGIN = "sm.training.plugin"
LABEL_PLUGIN_VALUE = "training-runner-docker"

ENV_JOB_ID_KEY = "SM_TRAINING_JOB_ID"
ENV_WORKLOAD_ID_KEY = "SM_WORKLOAD_ID"
ENV_COMPAT_JOB_ID_KEY = "SM_JOB_ID"
ENV_PROJECT_ID_KEY = "SM_PROJECT_ID"
ENV_TRACKING_URI_KEY = "SM_TRACKING_URI"
ENV_RUN_ID_KEY = "SM_RUN_ID"
ENV_ATTEMPT_ID_KEY = "SM_ATTEMPT_ID"
ENV_TRACKING_TOKEN_KEY = "SM_TRACKING_TOKEN"
ENV_ASSIGNED_GPU_INDICES_KEY = "SM_ASSIGNED_GPU_INDICES"
ENV_CUDA_VISIBLE_DEVICES_KEY = "CUDA_VISIBLE_DEVICES"
ENV_WORKSPACE_ROOT_KEY = "SM_WORKSPACE_ROOT"
# 调参试验的超参数由平台控制器按该前缀经任务环境变量下发，属于任务参数而非
# 系统变量，不参与 SM_ 保留前缀的覆盖防护。
ENV_HPO_PARAM_PREFIX = "SM_HPO_PARAM_"
INTERNAL_SYSTEM_ENV_VARS_KEY = "_tenon_system_env_vars"
INTERNAL_SYSTEM_ENV_KEYS = frozenset({
    ENV_TRACKING_URI_KEY,
    ENV_RUN_ID_KEY,
    ENV_ATTEMPT_ID_KEY,
    ENV_TRACKING_TOKEN_KEY,
})

# Docker image reference 字符集合规：
#   registry[:port]/path/component[:tag] 或 ...@sha256:<hex64>
# 谨慎集合，避免 shell metachar；punycode 不在 phase 1a 范围。
_IMAGE_REPOSITORY = r"(?:[A-Za-z0-9._-]+:[0-9]{1,5}/)?[A-Za-z0-9._\-/]+"
_IMAGE_REF_RE = re.compile(
    rf"^{_IMAGE_REPOSITORY}(:[A-Za-z0-9._\-]+)?(@sha256:[a-f0-9]{{64}})?$"
)
_IMAGE_DIGEST_RE = re.compile(rf"^{_IMAGE_REPOSITORY}@sha256:[a-f0-9]{{64}}$")


@dataclass(frozen=True)
class DockerRunSpec:
    """节点端 docker create / start 所需的全部字段。"""

    job_id: str
    project_id: str
    node_uuid: str
    image: str
    image_pinned_by_digest: bool
    entrypoint: Tuple[str, ...]
    command: Tuple[str, ...]
    env: Tuple[Tuple[str, str], ...]
    working_dir: str
    gpu_indices: Tuple[int, ...]
    mounts: Tuple[Tuple[str, str], ...]   # (managed_source, container_path)
    labels: Tuple[Tuple[str, str], ...]
    memory_limit_bytes: Optional[int]
    cpu_limit_cores: Optional[float]
    container_name: str
    timeout_seconds: int  # 0 表示无超时；节点端用于强制终止超时容器
    # 容器硬化字段（H13）：默认以非 root 运行、丢弃所有 Linux capabilities、
    # 禁止特权提升。节点端 docker executor 消费这些字段。
    user: str = "nobody"
    cap_drop: Tuple[str, ...] = ("ALL",)
    security_opt: Tuple[str, ...] = ("no-new-privileges:true",)
    code_repo_ref: Mapping[str, str] = field(default_factory=dict)
    dataset_version_refs: tuple = ()
    service_endpoints: tuple = ()
    input_file_refs: tuple = ()
    guarded_input_refs: tuple = ()
    network: str = ""
    gang_id: str = ""

    def to_node_payload(self) -> dict:
        """序列化为 node ``docker:container:create`` payload。

        节点端 docker SDK 读取 dict 字段；shell metachar 不参与字符串拼接。
        """
        gpus_spec = ""
        if self.gpu_indices:
            gpus_spec = "device=" + ",".join(str(i) for i in self.gpu_indices)
        return {
            "image": self.image,
            "name": self.container_name,
            **({"network": self.network} if self.network else {}),
            "entrypoint": list(self.entrypoint),
            "command": list(self.command),
            "env": [{"key": k, "value": v} for k, v in self.env],
            "working_dir": self.working_dir,
            "gpus": gpus_spec,
            "mounts": [
                {
                    "source": managed_source,
                    "target": container_path,
                    "type": "managed_workspace",
                    "mode": "ro" if container_path in {CODE_CONTAINER_PATH, DATASET_CONTAINER_PATH, INPUT_CONTAINER_PATH} else "rw",
                }
                for managed_source, container_path in self.mounts
            ],
            "labels": dict(self.labels),
            "memory": self.memory_limit_bytes,
            "cpu_limit": self.cpu_limit_cores,
            "image_pinned_by_digest": self.image_pinned_by_digest,
            "timeout_seconds": self.timeout_seconds,
            # 容器硬化（H13）
            "user": self.user,
            "cap_drop": list(self.cap_drop),
            "security_opt": list(self.security_opt),
            "ports": {
                f"{endpoint.container_port}/tcp": None
                for endpoint in self.service_endpoints
            },
            "service_endpoints": [
                {
                    "name": endpoint.name,
                    "protocol": endpoint.protocol,
                    "container_port": endpoint.container_port,
                    "base_path": endpoint.base_path,
                }
                for endpoint in self.service_endpoints
            ],
            "code_repo_ref": dict(self.code_repo_ref),
            "dataset_version_refs": [dict(item) for item in self.dataset_version_refs],
            **({"input_file_refs": list(self.input_file_refs)} if self.input_file_refs else {}),
            **({"guarded_input_refs": list(self.guarded_input_refs)} if self.guarded_input_refs else {}),
            "managed_workspace": {
                "workspace_id": workspace_id(self.job_id, self.gang_id, self.node_uuid),
                # 空串表示工作区根（挂到 /workspace），必须可写：镜像内该目录
                # 归 root，容器以 nobody 运行时无法在其中创建 outputs 等子目录。
                "writable_directories": [source for source, target in self.mounts
                                         if target in {WORKSPACE_CONTAINER_PATH,
                                                       CHECKPOINT_CONTAINER_PATH,
                                                       OUTPUT_CONTAINER_PATH}],
            },
        }


def build_docker_run_spec(job, allocation) -> DockerRunSpec:
    """构建 DockerRunSpec。

    - ``job`` 是 ``JobSpecForRunner``（frozen dataclass）；
    - ``allocation`` 是 ``GpuAllocationForRunner`` 且 ``len(assignments) == 1``
      （仅支持单节点）。
    """
    if len(allocation.assignments) != 1:
        raise ValueError(
            f"仅支持单节点分配 (assignments={len(allocation.assignments)}); "
            "多节点 gang 尚未支持"
        )
    assignment = allocation.assignments[0]
    image, pinned = _resolve_image(job)
    gpu_indices = tuple(assignment.gpu_indices)
    env = dict(_build_env(job, gpu_indices))
    # 容器工作目录是只读代码挂载点（/workspace/code），而多数训练框架会把缓存、
    # 权重和临时文件写到 HOME/TMPDIR 或当前目录。镜像内这些路径归 root 且不可写，
    # 容器以非 root 运行时会直接失败：
    #     OSError: [Errno 30] Read-only file system: '.yolov8n.pt.<hash>.part'
    # 统一把 HOME/TMPDIR 指到工作区根（节点保证该目录可写并 chown 给容器用户）。
    env.setdefault("HOME", WORKSPACE_CONTAINER_PATH)
    env.setdefault("TMPDIR", WORKSPACE_CONTAINER_PATH)
    repro = job.repro_bundle or {}
    inputs = tuple(repro.get("input_file_refs") or ())
    guarded_inputs = tuple(repro.get("guarded_input_refs") or ())
    if inputs or guarded_inputs:
        env["SM_INPUT_DIR"] = INPUT_CONTAINER_PATH
    if repro.get("artifact_outputs"):
        env["SM_OUTPUT_DIR"] = OUTPUT_CONTAINER_PATH
    labels = _build_labels(job)
    mounts = _build_mounts(job)
    container_name = _container_name(job.job_id)
    rendezvous = assignment.rendezvous
    network = ""
    if rendezvous is not None:
        from uuid import UUID
        try:
            gang_id = str(UUID(rendezvous.gang_id))
        except ValueError as exc:
            raise ValueError("rendezvous.gang_id 无效") from exc
        network = f"sm-training-{gang_id}"
        if rendezvous.master_addr != f"{network}-0":
            raise ValueError("分布式任务的主节点地址与任务网络不匹配")
        container_name = f"{network}-{rendezvous.node_rank}"
        env.update({
            "MASTER_ADDR": rendezvous.master_addr, "MASTER_PORT": str(rendezvous.master_port),
            "WORLD_SIZE": str(rendezvous.world_size), "RANK": str(rendezvous.rank),
            "LOCAL_WORLD_SIZE": str(len(gpu_indices)), "GROUP_RANK": str(rendezvous.node_rank),
        })

    env_spec = job.env_preset_version_spec or {}
    memory_limit = _coerce_memory(env_spec.get("memory_limit_bytes"))
    cpu_limit = _coerce_cpu(env_spec.get("cpu_limit_cores"))

    entrypoint, command = _resolve_process_argv(
        str(job.entrypoint or ''),
        tuple(
            str(value).replace("${SM_WORKSPACE_ROOT}", WORKSPACE_CONTAINER_PATH)
            for value in job.args
        ),
        dataset_version_ids=tuple(str(ref.get("version_id") or "") for ref in job.dataset_version_refs),
    )

    return DockerRunSpec(
        job_id=job.job_id,
        project_id=job.project_id,
        node_uuid=assignment.node_uuid,
        image=image,
        image_pinned_by_digest=pinned,
        entrypoint=entrypoint,
        command=command,
        env=tuple(env.items()),
        working_dir=_safe_working_dir(
            job.working_dir,
            has_code_snapshot=bool(job.code_repo_ref),
        ),
        gpu_indices=gpu_indices,
        mounts=mounts,
        labels=labels,
        memory_limit_bytes=memory_limit,
        cpu_limit_cores=cpu_limit,
        container_name=container_name,
        timeout_seconds=job.timeout_seconds or 0,
        code_repo_ref={str(key): str(value) for key, value in dict(job.code_repo_ref or {}).items()},
        dataset_version_refs=tuple(dict(value) for value in job.dataset_version_refs),
        service_endpoints=tuple(job.service_endpoints or ()),
        input_file_refs=inputs,
        guarded_input_refs=guarded_inputs,
        network=network,
        gang_id=rendezvous.gang_id if rendezvous else "",
    )



_DATASET_BOUND_RE = re.compile(
    r"([A-Za-z0-9_.-]+=)?\{@d:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\}(.*)"
)


def _resolve_dataset_argument(token: str, allowed_ids, resolve_path) -> str:
    """解析 argv 元素中绑定的数据集引用。

    引用形如 ``{@d:<version_id>}/relative/path``；未绑定（``{dataset``）
    或版本不在本任务已准备集合内时拒绝。

    Args:
        token: 单个 argv 元素。
        allowed_ids: 本任务允许的数据集版本 ID 集合。
        resolve_path: 按 (version_id, suffix) 解析容器内路径的回调。

    Returns:
        解析后的路径（可带前缀）。

    Raises:
        ValueError: 引用未绑定、格式非法、版本未准备或相对路径非法时。
    """
    if "{dataset" in token:
        raise ValueError("unbound dataset reference")
    if "{@d" not in token:
        return token
    match = _DATASET_BOUND_RE.fullmatch(token)
    if not match:
        raise ValueError("invalid bound dataset reference")
    prefix, version_id, suffix = match.groups()
    if version_id not in allowed_ids:
        raise ValueError("dataset version was not prepared for this job")
    if suffix and (not suffix.startswith("/") or any(
        part in ("", ".", "..") or part.endswith((" ", ".")) or any(
            ord(character) < 32 or ord(character) == 127 or character in "\\{}$:"
            for character in part
        ) for part in suffix[1:].split("/")
    )):
        raise ValueError("invalid dataset relative path")
    return (prefix or "") + resolve_path(version_id, suffix)


def _resolve_process_argv(
    entrypoint: str,
    args: Tuple[str, ...],
    *,
    dataset_version_ids: Tuple[str, ...] = (),
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """把任务入口转换为 Docker ``Entrypoint`` 与 ``Cmd``。

    训练平台把 ``*.py`` 入口定义为 Python 脚本路径；Docker SDK 则会把
    ``Entrypoint`` 的首项直接当作可执行文件。这里显式注入 ``python``，避免
    要求用户代码包为脚本设置可执行位，同时保留原有可执行入口语义。
    """
    command = shlex.split(str(entrypoint or ''))
    def resolve(token: str) -> str:
        """把参数中的数据集引用占位符解析为容器内路径。"""
        return _resolve_dataset_argument(
            token, dataset_version_ids,
            lambda version_id, suffix: f"{DATASET_CONTAINER_PATH}/{version_id}{suffix}",
        )
    normalized_args = tuple(resolve(str(value)) for value in args)
    if not command:
        return (), normalized_args
    executable, *command_args = command
    if "{dataset" in executable or "{@d" in executable:
        raise ValueError("dataset reference cannot be an executable")
    command_args = [resolve(token) for token in command_args]
    if executable.lower().endswith('.py'):
        return ('python',), (executable, *command_args, *normalized_args)
    argv = (*command_args, *normalized_args)
    if executable.rsplit("/", 1)[-1] == "yolo" and any(
        arg in {"train", "mode=train"} for arg in argv
    ) and not any(arg.split("=", 1)[0].strip() in {"plots", "cfg"} for arg in argv):
        argv += ("plots=False",)
    return (executable,), argv

def _resolve_image(job) -> Tuple[str, bool]:
    """解析任务镜像引用：优先 content-addressable digest，回退标签并告警。

    Args:
        job: JobSpecForRunner。

    Returns:
        (镜像引用, 是否按 digest 固定) 二元组。

    Raises:
        ValueError: digest 或标签格式非法、两者皆缺失时。
    """
    repro = job.repro_bundle or {}
    digest = str(repro.get("image_digest_at_submit") or "").strip()
    if digest:
        if not _IMAGE_DIGEST_RE.match(digest):
            raise ValueError(f"image_digest_at_submit 格式非法: {digest!r}")
        return digest, True

    env_spec = job.env_preset_version_spec or {}
    image_tag = str(env_spec.get("docker_image") or "").strip()
    if not image_tag:
        raise ValueError("env_preset_version_spec.docker_image 缺失")
    if not _IMAGE_REF_RE.match(image_tag):
        raise ValueError(f"docker_image 格式非法: {image_tag!r}")
    Log.warning(
        f"[training-runner-docker] job {job.job_id} 未携带 image_digest_at_submit; "
        f"回退到 tag {image_tag!r}（建议在提交时记录 digest）"
    )
    return image_tag, False


def _build_env(job, gpu_indices: Tuple[int, ...]) -> Tuple[Tuple[str, str], ...]:
    """构造容器环境并固定物理分配与容器内逻辑 GPU 编号。"""
    out = []
    seen = set()
    # 先注入系统受控变量；之后用户 env 不允许覆盖任何 SM_* 系统变量。
    for key, value in (
        (ENV_JOB_ID_KEY, job.job_id),
        (ENV_WORKLOAD_ID_KEY, job.job_id),
        (ENV_COMPAT_JOB_ID_KEY, job.job_id),
        (ENV_PROJECT_ID_KEY, job.project_id),
        (ENV_WORKSPACE_ROOT_KEY, WORKSPACE_CONTAINER_PATH),
    ):
        out.append((key, value))
        seen.add(key)

    if gpu_indices:
        logical_indices = ','.join(str(index) for index in range(len(gpu_indices)))
        assigned_indices = ','.join(str(index) for index in gpu_indices)
        out.append(("CUDA_DEVICE_ORDER", "PCI_BUS_ID"))
        seen.add("CUDA_DEVICE_ORDER")
        out.append((ENV_CUDA_VISIBLE_DEVICES_KEY, logical_indices))
        out.append((ENV_ASSIGNED_GPU_INDICES_KEY, assigned_indices))
        seen.add(ENV_CUDA_VISIBLE_DEVICES_KEY)
        seen.add(ENV_ASSIGNED_GPU_INDICES_KEY)

    for key, value in _internal_system_env_vars(job):
        if key in seen:
            continue
        out.append((key, value))
        seen.add(key)

    for key, value in job.env_vars:
        key_s = str(key)
        if key_s.startswith("SM_") and not key_s.startswith(ENV_HPO_PARAM_PREFIX):
            Log.warning(
                f"[training-runner-docker] job {job.job_id} env_vars 试图覆盖 "
                f"系统变量 {key_s}；忽略用户值"
            )
            continue
        if key_s in seen:
            continue
        out.append((key_s, str(value)))
        seen.add(key_s)
    return tuple(out)


def _internal_system_env_vars(job) -> Tuple[Tuple[str, str], ...]:
    """读取事件层注入的内部系统环境变量。"""
    env_spec = job.env_preset_version_spec or {}
    raw_items = env_spec.get(INTERNAL_SYSTEM_ENV_VARS_KEY) or ()
    out: list[tuple[str, str]] = []
    for item in raw_items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        key = str(item[0])
        value = str(item[1])
        if key not in INTERNAL_SYSTEM_ENV_KEYS or value == "":
            continue
        out.append((key, value))
    return tuple(out)


def _build_labels(job) -> Tuple[Tuple[str, str], ...]:
    """构造容器标签（job_id/project_id/plugin 三项）。"""
    return (
        (LABEL_JOB_ID, job.job_id),
        (LABEL_PROJECT_ID, job.project_id),
        (LABEL_PLUGIN, LABEL_PLUGIN_VALUE),
    )


def _build_mounts(job) -> Tuple[Tuple[str, str], ...]:
    """声明节点托管工作区内的相对挂载，不泄露或假定宿主路径。

    首项把工作区根挂到 ``/workspace``：镜像自带的 ``/workspace`` 是 root:root
    755，而容器以 ``user``（默认 nobody）运行，未覆盖该路径时训练进程连
    ``/workspace/outputs`` 都建不出来（``Permission denied``）。节点会按
    ``managed_workspace.writable_directories`` 把该目录 chown 给容器用户。
    """
    mounts: list[tuple[str, str]] = [("", WORKSPACE_CONTAINER_PATH)]
    mounts.append(("checkpoints", CHECKPOINT_CONTAINER_PATH))
    if (job.repro_bundle or {}).get("artifact_outputs"):
        mounts.append(("outputs", OUTPUT_CONTAINER_PATH))
    if ((job.repro_bundle or {}).get("input_file_refs") or (job.repro_bundle or {}).get("guarded_input_refs")):
        mounts.append(("inputs", INPUT_CONTAINER_PATH))
    if job.code_repo_ref:
        mounts.append(("code", CODE_CONTAINER_PATH))
    if job.dataset_version_refs:
        mounts.append(("datasets", DATASET_CONTAINER_PATH))
    return tuple(mounts)


def _container_name(job_id: str) -> str:
    """由任务 id 生成 Docker 容器名（净化字符并截断到 63 位上限）。"""
    # docker 容器名只允许 [a-zA-Z0-9][a-zA-Z0-9_.-]*；job_id 来自 uuid，受控但
    # 加固一道 sanitize 以防意外。
    sanitized = sanitize_workspace_id(job_id)
    return f"sm-train-{sanitized}"[:63]  # docker 容器名长度上限


def sanitize_workspace_id(job_id: str) -> str:
    """把任务标识规范化为节点受控工作区允许的安全标识。"""
    sanitized = re.sub(r"[^A-Za-z0-9_.\-]", "-", str(job_id))
    sanitized = re.sub(r"\.{2,}", "-", sanitized)
    if not sanitized or sanitized in {".", ".."}:
        raise ValueError(f"job_id sanitize 后为空或非法: {job_id!r}")
    return sanitized


def workspace_id(job_id: str, gang_id: str, node_uuid: str) -> str:
    """计算节点托管工作区标识：Gang 成员用 gang_id+node_uuid，否则用 job_id。"""
    return sanitize_workspace_id(f"{gang_id}-{node_uuid}" if gang_id else job_id)


def _coerce_memory(value) -> Optional[int]:
    """归一化内存限制字节数：非法或非正数返回 None（不限）。"""
    if value is None or value == "":
        return None
    try:
        i = int(value)
    except (TypeError, ValueError):
        return None
    return i if i > 0 else None


def _coerce_cpu(value) -> Optional[float]:
    """归一化 CPU 核数限制：非法或非正数返回 None（不限）。"""
    if value is None or value == "":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _safe_working_dir(
    working_dir: Optional[str],
    *,
    has_code_snapshot: bool = False,
) -> str:
    """校验容器工作目录，防止路径穿越。

    C6 修复：虽然容器隔离降低了风险，但配合 user=nobody + bind mount，
    恶意 working_dir 如 /workspace/checkpoints/../../../etc 仍可能指向敏感路径。
    调度契约用 ``/`` 表示未指定目录；有代码快照时应从只读代码挂载点启动。
    """
    raw = str(working_dir or "")
    if raw.strip() in {"", "/"}:
        return CODE_CONTAINER_PATH if has_code_snapshot else WORKSPACE_CONTAINER_PATH
    if "\0" in raw:
        raise ValueError("working_dir 包含空字节")
    if ".." in raw.split("/"):
        raise ValueError(f"working_dir 包含路径穿越字符 '..': {raw!r}")
    return raw


__all__ = [
    "DockerRunSpec",
    "build_docker_run_spec",
    "CHECKPOINT_CONTAINER_PATH",
    "CODE_CONTAINER_PATH",
    "DATASET_CONTAINER_PATH",
    "LABEL_JOB_ID",
    "LABEL_PROJECT_ID",
    "LABEL_PLUGIN",
    "LABEL_PLUGIN_VALUE",
    "ENV_JOB_ID_KEY",
    "ENV_WORKLOAD_ID_KEY",
    "ENV_COMPAT_JOB_ID_KEY",
    "ENV_PROJECT_ID_KEY",
    "ENV_TRACKING_URI_KEY",
    "ENV_RUN_ID_KEY",
    "ENV_ATTEMPT_ID_KEY",
    "ENV_TRACKING_TOKEN_KEY",
    "ENV_WORKSPACE_ROOT_KEY",
    "INTERNAL_SYSTEM_ENV_VARS_KEY",
]
