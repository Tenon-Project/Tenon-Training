"""SDK V3 调度周期的宿主侧回调适配器。"""
from __future__ import annotations

from .pool_scope import PoolScope, node_key, pool_scope, project_pool_scope
from ...resource_pool_bindings import scoped_pool_slugs

from collections.abc import Callable, Mapping

from src.plugin_sdk.errors import PluginConflictError, PluginUnavailableError, PluginRateLimitError
from src.plugin_sdk.workload import (
    JobSpecForRunner,
)

from ..compute_policy import apply_compute_limits, resolve_compute
from ...cpu_identity import legacy_cpu_architecture, normalize_cpu_architecture
from ..compute_resources import ComputeCapacityUnavailable, ComputePlacement, ComputeResources
from ..repositories import SchedulerDataRepository, GpuAllocationSelection
from .fair_share_v3 import JobFairShareIdentity
from .scheduler_ordering_v3 import CandidateFairShareIdentity
from .scheduler_runner_envelope_v3 import (
    RunnerGpuIndexBinding,
    build_single_entry_runner_envelope,
)
from .scheduler_tick_v3 import (
    AuthoritativeSingleNodeJob,
    RetryableDispatchResolutionError,
    GpuIndexPendingError,
    RunnerSelection,
    SingleEntryDispatchIntent,
)


def _text(
    value: object,
    *,
    field_name: str,
    maximum: int,
    allow_empty: bool = False,
) -> str:
    """校验字符串字段：非空、有界、无控制字符且为有效 UTF-8。"""
    if (
        type(value) is not str
        or value != value.strip()
        or (not allow_empty and not value)
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    return value


def _exact_int(value: object, *, field_name: str, minimum: int, maximum: int) -> int:
    """校验整数类型与取值范围，非法时抛 ValueError。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def gpu_min_memory_bytes(gpu_request: Mapping[str, object]) -> int:
    """把 training-core 公开的 GiB 约束换算为调度器使用的字节数。"""
    minimum_gib = _exact_int(
        gpu_request.get("min_memory_gb", 0),
        field_name="minimum gpu memory",
        minimum=0,
        maximum=1_000_000,
    )
    return minimum_gib * 1024**3


def _string_tuple(value: object, *, field_name: str, maximum: int = 256) -> tuple[str, ...]:
    """校验有界字符串数组并逐项做文本校验。"""
    if type(value) not in {list, tuple} or len(value) > maximum:
        raise TypeError(f"{field_name} 必须是有界字符串数组")
    return tuple(
        _text(item, field_name=f"{field_name}[]", maximum=500, allow_empty=True)
        for item in value
    )


class SchedulerHostAdapterV3:
    """把稳定的宿主端口翻译为严格的调度周期回调。"""

    __slots__ = (
        "_plugin", "_repository", "_call_training_core", "_jobs", "_identity_jobs", "_gpu_indices_by_node",
        "_gpu_snapshot_indices_by_node", "_gpu_collect_requested",
    )

    def __init__(
        self,
        plugin: object,
        repository: SchedulerDataRepository,
        *,
        call_training_core: Callable[..., object],
    ) -> None:
        """绑定插件实例、调度数据仓储与 training-core 调用入口。"""
        if type(repository) is not SchedulerDataRepository:
            raise TypeError("repository 必须是精确 SchedulerDataRepository")
        if not callable(call_training_core):
            raise TypeError("call_training_core 必须可调用")
        self._plugin = plugin
        self._repository = repository
        self._call_training_core = call_training_core
        self._jobs: dict[str, dict[str, object]] = {}
        self._identity_jobs: dict[str, dict[str, object]] = {}
        self._gpu_indices_by_node: dict[str, dict[str, int]] = {}
        self._gpu_snapshot_indices_by_node: dict[str, dict[str, int]] = {}
        self._gpu_collect_requested: set[str] = set()

    def _job_payload(self, job_id: str, *, include_dataset_refs: bool = True) -> dict[str, object] | None:
        """拉取任务 payload 并按周期缓存；代码镜像未就绪时返回 None。"""
        job_text = _text(job_id, field_name="job_id", maximum=64)
        if job_text in self._jobs:
            return dict(self._jobs[job_text])
        if not include_dataset_refs and job_text in self._identity_jobs:
            return dict(self._identity_jobs[job_text])
        kwargs = {"job_id": job_text}
        if not include_dataset_refs:
            kwargs["include_dataset_refs"] = False
        else:
            kwargs["require_ready_archives"] = True
        value = self._call_training_core("training.job.get", **kwargs)
        if value is None:
            return None
        if type(value) is not dict:
            raise TypeError("training.job.get 必须返回精确 dict")
        payload = dict(value)
        if payload.get("id") != job_text:
            raise ValueError("training.job.get 任务身份不匹配")
        if payload.get("code_snapshot_pending") is True:
            # 代码镜像仍在物化：本轮无法派发，也不能当作任务消失或失败。
            # 镜像就绪后 training-core 会重投队列，届时可正常解析。
            return None
        cache = self._jobs if include_dataset_refs else self._identity_jobs
        cache[job_text] = payload
        return dict(payload)

    def _online_nodes(self) -> tuple[str, ...]:
        """返回排序后的在线节点 UUID 列表。"""
        return tuple(sorted(self._online_catalog()))

    def _online_catalog(self) -> dict:
        """构建在线节点目录（UUID 到节点对象的映射）。"""
        raw_nodes = self._plugin.get_inventory_nodes()
        if type(raw_nodes) not in {tuple, list}:
            raise TypeError("Host node catalog 必须返回 list 或 tuple")
        return {
            _text(node.node_id, field_name="online node uuid", maximum=64): node
            for node in raw_nodes
            if node.status == "online"
        }

    def _env_spec(self, payload: Mapping[str, object]) -> dict[str, object]:
        """解析任务的环境规格：优先用预置快照，否则调 training.env.resolve。"""
        raw = payload.get("env_preset_version_spec")
        if type(raw) is dict and raw:
            result = dict(raw)
        else:
            env_id = _text(
                payload.get("env_preset_version_id"),
                field_name="env_preset_version_id",
                maximum=64,
            )
            resolved = self._call_training_core(
                "training.env.resolve",
                env_preset_version_id=env_id,
            )
            if type(resolved) is not dict:
                raise TypeError("training.env.resolve 必须返回精确 dict")
            spec_json = resolved.get("spec_json", {})
            if type(spec_json) is not dict:
                raise TypeError("training.env.resolve spec_json 必须是精确 dict")
            result = {"kind": resolved.get("kind"), **dict(spec_json)}
        _text(result.get("kind"), field_name="environment kind", maximum=32)
        return result

    @staticmethod
    def _gpu_request(payload: Mapping[str, object]) -> dict[str, object]:
        """提取任务的 GPU 资源请求并校验为精确 dict。"""
        value = payload.get("gpu_request_json", payload.get("gpu_request"))
        if type(value) is not dict:
            raise TypeError("gpu_request 必须是精确 dict")
        return dict(value)

    @staticmethod
    def _working_dir(payload: Mapping[str, object]) -> str:
        """把工作目录归一为绝对路径（空值回退根目录，相对路径挂到 /workspace）。"""
        value = payload.get("working_dir", "")
        if value == "":
            return "/"
        text = _text(value, field_name="working_dir", maximum=500)
        if text.startswith("/"):
            return text
        if text == "workspace" or text.startswith("workspace/"):
            return f"/{text}"
        return f"/workspace/{text}"

    @staticmethod
    def _node_constraint(payload: Mapping[str, object]) -> tuple[str, ...]:
        """提取节点约束列表：排序、去重校验并返回。"""
        value = payload.get("node_constraint_json", payload.get("node_constraint", {}))
        if type(value) is not dict:
            raise TypeError("node_constraint 必须是精确 dict")
        nodes = value.get("node_uuids", [])
        if type(nodes) is not list:
            raise TypeError("node_constraint.node_uuids 必须是精确 list")
        normalized = tuple(sorted(
            _text(node, field_name="node_constraint node", maximum=64)
            for node in nodes
        ))
        if len(normalized) != len(set(normalized)):
            raise ValueError("node_constraint.node_uuids 重复")
        return normalized

    def _project_online_nodes(
        self,
        payload: Mapping[str, object],
        constrained_nodes: tuple[str, ...],
        catalog: dict | None = None,
    ) -> tuple[tuple[str, ...], PoolScope | None]:
        """按项目资源池范围过滤在线节点；无可用节点或约束越界时抛不可派发错误。"""
        scope = None
        online_nodes = self._online_nodes() if catalog is None else tuple(sorted(catalog))
        slugs = scoped_pool_slugs(payload.get("default_resource_pool_slugs"), payload.get("default_resource_pool_slug", ""))
        if slugs:
            scope = project_pool_scope(self._repository, slugs)
            pool_nodes = scope.nodes
            if not pool_nodes:
                from .scheduler_preparation_v3 import JobNotDispatchableError
                raise JobNotDispatchableError("项目绑定的资源池已失效、停用或没有可用成员")
            online_nodes = tuple(node for node in online_nodes if node_key(node) in pool_nodes)
            if not online_nodes:
                from .scheduler_preparation_v3 import JobNotDispatchableError

                raise JobNotDispatchableError("项目已绑定资源池没有在线节点可用")
            if any(node_key(node) not in pool_nodes for node in constrained_nodes):
                from .scheduler_preparation_v3 import JobNotDispatchableError

                raise JobNotDispatchableError("节点约束不属于项目已绑定资源池")
        return online_nodes, scope

    @staticmethod
    def _require_constrained_online(
        constrained: tuple[str, ...], online: tuple[str, ...]
    ) -> None:
        """任务被钉在离线节点上时给出可恢复的跳过语义。

        ``AuthoritativeSingleNodeJob.__post_init__`` 对「约束节点不在在线集合」
        抛裸 ``ValueError``，会被派发准备的通用 except 打成失败并累计 attempts
        （每个 tick 一次），最终只是把「重试中（第 N 次）」刷到一个无意义的大数。
        与零在线节点、型号过滤为空一样，这里属于「等待节点上线」而非数据非法。
        """
        missing = set(constrained) - set(online)
        if not missing:
            return
        from .scheduler_preparation_v3 import JobNotDispatchableError

        raise JobNotDispatchableError(
            f"任务指定的节点当前不在线: {','.join(sorted(missing))}"
        )

    @staticmethod
    def _compute_request(payload: Mapping[str, object]) -> tuple[ComputeResources | None, str, str] | None:
        """从节点约束中提取计算资源请求（核数/内存/CPU 型号/架构）。"""
        constraint = payload.get("node_constraint_json", payload.get("node_constraint", {}))
        if type(constraint) is not dict:
            raise TypeError("node_constraint 必须是精确 dict")
        if "compute" not in constraint:
            return None
        compute = constraint["compute"]
        if type(compute) is not dict or set(compute) - {"cpu_cores", "memory_gib", "cpu_model", "cpu_architecture", "storage_gib", "storage_gb"}:
            raise TypeError("compute 资源规格无效")
        model = _text(compute.get("cpu_model", ""), field_name="cpu_model", maximum=256, allow_empty=True)
        arch = normalize_cpu_architecture(_text(compute.get("cpu_architecture", ""), field_name="cpu_architecture", maximum=64, allow_empty=True))
        if "cpu_cores" not in compute and "memory_gib" not in compute and (model or arch or "storage_gib" in compute or "storage_gb" in compute):
            return None, model, arch
        return (
            ComputeResources(
                _exact_int(compute.get("cpu_cores"), field_name="cpu_cores", minimum=1, maximum=65536),
                _exact_int(compute.get("memory_gib"), field_name="memory_gib", minimum=1, maximum=1048576) * 1024**3,
            ),
            model,
            arch,
        )

    @staticmethod
    def _normalize_arch(value: object) -> str:
        """归一化 CPU 架构标识。"""
        return normalize_cpu_architecture(value)

    @staticmethod
    def _normalize_platform(value: object) -> str:
        """归一化操作系统平台标识（linux/darwin/windows）。"""
        raw = str(value or "").strip().lower()
        if raw.startswith("linux"):
            return "linux"
        if raw in {"darwin", "macos", "osx"} or raw.startswith("darwin") or raw.startswith("mac"):
            return "darwin"
        if raw.startswith("win"):
            return "windows"
        return raw

    def _filter_venv_compatible_nodes(
        self,
        online: tuple[str, ...],
        catalog: Mapping[str, object],
        env_spec: Mapping[str, object] | None,
    ) -> tuple[str, ...]:
        """按环境架构与平台过滤在线节点；无匹配时抛不可派发错误。"""
        if not env_spec or env_spec.get("kind") != "venv":
            return online
        target_arch = self._normalize_arch(env_spec.get("architecture") or env_spec.get("arch"))
        target_platform = self._normalize_platform(env_spec.get("platform"))
        filtered = list(online)
        if target_arch and target_arch != "any":
            matched_arch = [
                node_id for node_id in filtered
                if not catalog[node_id].architecture
                or self._normalize_arch(catalog[node_id].architecture) == target_arch
            ]
            if not matched_arch:
                from .scheduler_preparation_v3 import JobNotDispatchableError

                raise JobNotDispatchableError(f"没有匹配环境架构 ({target_arch}) 的在线节点")
            filtered = matched_arch
        if target_platform and target_platform != "any":
            matched_platform = [
                node_id for node_id in filtered
                if not catalog[node_id].os_family
                or self._normalize_platform(catalog[node_id].os_family) == target_platform
            ]
            if not matched_platform:
                from .scheduler_preparation_v3 import JobNotDispatchableError

                raise JobNotDispatchableError(f"没有匹配环境平台 ({target_platform}) 的在线节点")
            filtered = matched_platform
        return tuple(filtered)

    def _placement(
        self,
        payload: Mapping[str, object],
        constrained: tuple[str, ...],
        *,
        env_spec: Mapping[str, object] | None = None,
    ) -> tuple[tuple[str, ...], ComputePlacement | None, PoolScope | None]:
        """计算派发放置方案：在线节点、计算资源约束与资源池范围。"""
        compute = self._compute_request(payload)
        catalog = self._online_catalog()
        online, scope = self._project_online_nodes(payload, constrained, catalog)
        if not online:
            from .scheduler_preparation_v3 import JobNotDispatchableError

            raise JobNotDispatchableError("当前没有在线节点可供派发")
        job_id = str(payload["id"])
        reserved = self._repository.reserved_compute(job_id)
        queue_entry = self._repository.get_queue_entry_by_job(job_id)
        legacy_replay = compute is None and not reserved and (
            payload.get("state") == "allocating" or (queue_entry is not None and queue_entry.state == "allocating")
        )
        if legacy_replay:
            online = self._filter_venv_compatible_nodes(online, catalog, env_spec)
            self._require_constrained_online(constrained, online)
            return online, None, scope
        try:
            explicit, model, arch = compute if compute is not None else (None, "", "")
            legacy_arch = legacy_cpu_architecture(model)
            if legacy_arch:
                if arch and arch != legacy_arch:
                    raise ComputeCapacityUnavailable("CPU 架构约束互相冲突")
                arch, model = legacy_arch, ""
            if reserved:
                values = set(reserved.values())
                if len(values) != 1:
                    raise ComputeCapacityUnavailable("同一任务已有预留规格不一致")
                request = next(iter(values))
            else:
                pool = payload.get("compute_pool_limits")
                if type(pool) is not dict or set(pool) - {"storage_gib_limit"} != {"cpu_cores_limit", "memory_gib_limit", "cpu_model"}:
                    raise ComputeCapacityUnavailable("项目资源池计算规格不可用")
                pool_model = str(pool["cpu_model"] or "")
                pool_arch = legacy_cpu_architecture(pool_model)
                if pool_arch:
                    if arch and arch != pool_arch:
                        raise ComputeCapacityUnavailable("CPU 架构不符合用户资源池限制")
                    arch, pool_model = pool_arch, ""
                constraints = payload.get("node_constraint_json", payload.get("node_constraint", {}))
                spec = {**constraints, **constraints.get("compute", {})}
                request, model = resolve_compute(
                    env_spec or self._env_spec(payload), explicit, model,
                    cpu_limit=pool["cpu_cores_limit"], memory_gib_limit=pool["memory_gib_limit"],
                    cpu_model_limit=pool_model,
                    storage_gib=spec.get("storage_gib", spec.get("storage_gb", 20)),
                    storage_gib_limit=pool.get("storage_gib_limit"),
                )
        except ComputeCapacityUnavailable as exc:
            from .scheduler_preparation_v3 import JobNotDispatchableError

            raise JobNotDispatchableError(str(exc)) from exc
        online = self._filter_venv_compatible_nodes(online, catalog, env_spec)
        self._require_constrained_online(constrained, online)
        limits = tuple(
            (node_id, ComputeResources(catalog[node_id].cpu_count, catalog[node_id].memory_bytes,
                                       catalog[node_id].storage_total_bytes, catalog[node_id].storage_free_bytes))
            for node_id in online
            if (not model or catalog[node_id].cpu_model.casefold() == model.casefold())
            and (not arch or self._normalize_arch(catalog[node_id].architecture) == arch)
            and (not constrained or node_id in constrained)
        )
        if limits and request.storage_bytes and not reserved and not any(cap.storage_bytes and cap.storage_free_bytes for _, cap in limits):
            from .scheduler_preparation_v3 import JobNotDispatchableError
            raise JobNotDispatchableError("节点未上报可用存储空间或磁盘已满")
        if not limits:
            # compute 型号/节点约束过滤后没有可放置节点：这是「暂时无容量」而不是
            # 数据非法。必须在这里给出可恢复的跳过语义，否则空 tuple 会一路传到
            # AuthoritativeSingleNodeJob 变成 TypeError，被打成通用失败累计
            # attempts 后永久静默（不再进入候选、也不再记日志）。
            from .scheduler_preparation_v3 import JobNotDispatchableError

            raise JobNotDispatchableError("没有满足 CPU 架构、型号与节点约束的在线节点")
        return online, ComputePlacement(request, limits), scope

    def resolve_job(self, job_id: str) -> AuthoritativeSingleNodeJob | None:
        """把任务 payload 解析为权威单节点派发对象；不可派发状态抛专用异常。"""
        payload = self._job_payload(job_id)
        if payload is None:
            return None
        if payload.get("dataset_archive_pending") is True:
            from .scheduler_preparation_v3 import DatasetPreparationPendingError
            raise DatasetPreparationPendingError("正在准备数据集归档")
        from ...repositories.dispatch_ledger import block_ordinary_replay
        current_handle=payload.get('runner_exec_handle')
        if payload.get('state')=='allocating' and block_ordinary_replay(self._plugin.ctx.data,current_handle):
            from .scheduler_preparation_v3 import JobNotDispatchableError
            raise JobNotDispatchableError('派发已发出，等待精确节点恢复证明')
        if payload.get("cancel_requested") is True:
            from .scheduler_preparation_v3 import JobNotDispatchableError
            raise JobNotDispatchableError("任务正在停止，等待节点清理")
        gpu = self._gpu_request(payload)
        resolved_job_id = _text(payload.get("id"), field_name="job id", maximum=64)
        project_id = _text(payload.get("project_id"), field_name="project id", maximum=64)
        job_version = _exact_int(
            payload.get("version"),
            field_name="job version",
            minimum=0,
            maximum=2**63 - 1,
        )
        state = payload.get("state")
        if type(state) is not str or state not in {"queued", "allocating"}:
            from .scheduler_preparation_v3 import JobNotDispatchableError

            # blocked_no_runner 等挂起态是 core 对账器的合法中间态：
            # Runner 上线后会被转回 queued。用专用异常让调用方跳过本 tick
            # 并降级日志，而不是按通用失败重试刷屏。
            raise JobNotDispatchableError(
                f"job state {state} 不可派发（等待 core 对账器恢复）"
            )        # Core ensure 会先把 queued/vN 原子推进为 allocating/vN+1，Runner
        # 不确定或进程重启后本地 QueueEntry 仍处于 allocating。重放必须重建
        # ensure 前的逻辑快照，后续 Core ensure 会再次校验完整派发绑定。
        if state == "allocating":
            if job_version < 1:
                raise ValueError("allocating job version 无效")
            job_version -= 1
        gpu_count = _exact_int(
            gpu.get("count"),
            field_name="gpu count",
            minimum=1,
            maximum=500,
        )
        gpu_vendor = _text(
            gpu.get("vendor"),
            field_name="gpu vendor",
            maximum=32,
        )
        minimum_memory = gpu_min_memory_bytes(gpu)
        constrained_nodes = self._node_constraint(payload)
        if len(constrained_nodes) > 1:
            raise RetryableDispatchResolutionError(
                "多节点任务必须由 gang 调度协调器处理",
            )
        mig_profile = _text(
            gpu.get("mig_profile", ""),
            field_name="mig profile",
            maximum=32,
            allow_empty=True,
        )
        gpu_request_kind = gpu.get("kind") or "gpu"
        if gpu_request_kind not in ("gpu", "cpu"):
            raise RetryableDispatchResolutionError(
                "任务资源请求 kind 只支持 gpu 或 cpu",
            )
        if gpu_request_kind == "cpu":
            if gpu_count != 1 or gpu_vendor != "cpu" or minimum_memory != 0 or mig_profile:
                raise RetryableDispatchResolutionError(
                    "CPU 任务资源请求形态无效",
                )
        env = self._env_spec(payload)
        runner_kind = payload.get("runner_kind") or env["kind"]
        online_nodes, compute, scope = self._placement(payload, constrained_nodes, env_spec=env)
        return AuthoritativeSingleNodeJob(
            job_id=resolved_job_id,
            project_id=project_id,
            job_version=job_version,
            state="queued",
            runner_kind=runner_kind,
            gpu_count=gpu_count,
            gpu_vendor=gpu_vendor,
            min_gpu_memory_bytes=minimum_memory,
            online_node_uuids=online_nodes,
            scope=scope,
            node_uuids=constrained_nodes,
            mig_profile=mig_profile,
            gpu_request_kind=gpu_request_kind,
            gpu_model=_text(gpu.get("model", ""), field_name="GPU 型号", maximum=256, allow_empty=True),
            compute=compute,
        )

    def resolve_runner(self, job: AuthoritativeSingleNodeJob) -> RunnerSelection | None:
        """按 runner_kind 解析 Runner 插件选择；无匹配返回 None。"""
        if type(job) is not AuthoritativeSingleNodeJob:
            raise TypeError("job 必须是精确 AuthoritativeSingleNodeJob")
        plugin_id = self._plugin.host_resolve_runner(job.runner_kind)
        if not plugin_id:
            return None
        return RunnerSelection(
            job_id=job.job_id,
            runner_kind=job.runner_kind,
            runner_plugin_id=_text(plugin_id, field_name="runner plugin id", maximum=128),
        )

    def resolve_fair_share_identity(self, job_id: str) -> JobFairShareIdentity | None:
        """解析公平份额身份（仅身份字段，不做数据集引用解析）。"""
        # Planning needs only identity. Dataset storage and manifest errors
        # belong to per-job preparation, never the global fair-share pass.
        payload = self._job_payload(job_id, include_dataset_refs=False)
        if payload is None:
            return None
        return JobFairShareIdentity(
            job_id=job_id,
            submitted_by_user_id=_exact_int(
                payload.get("submitted_by_user_id"),
                field_name="submitted_by_user_id",
                minimum=1,
                maximum=2**63 - 1,
            ),
            project_id=_text(payload.get("project_id"), field_name="project_id", maximum=64),
        )

    def resolve_candidate_identity(self, job_id: str) -> CandidateFairShareIdentity | None:
        """把公平份额身份投影为候选公平份额身份。"""
        identity = self.resolve_fair_share_identity(job_id)
        if identity is None:
            return None
        return CandidateFairShareIdentity(
            job_id=identity.job_id,
            submitted_by_user_id=identity.submitted_by_user_id,
            project_id=identity.project_id,
        )

    @staticmethod
    def _gpu_index(accelerator_id: str) -> int:
        """把整卡 accelerator_id（gpu-N 或十进制）映射为 GPU index。"""
        raw = _text(accelerator_id, field_name="accelerator_id", maximum=128)
        suffix = raw[4:] if raw.lower().startswith("gpu-") else raw
        if not suffix.isdecimal():
            raise ValueError("whole GPU accelerator_id 不能映射为 GPU index")
        return _exact_int(int(suffix), field_name="gpu index", minimum=0, maximum=65_535)

    def _physical_gpu_index(
        self, node_uuid: str, accelerator_id: str, *, vendor: str = "", mig_slice: bool = False,
    ) -> int:
        """解析物理索引，整卡 NVIDIA UUID 使用可信实时快照，不依赖历史时序数据库。"""
        try:
            return self._gpu_index(accelerator_id)
        except ValueError:
            pass
        from .inventory_live_v3 import is_nvidia_gpu_uuid

        if vendor.casefold() == "nvidia" and not mig_slice and is_nvidia_gpu_uuid(accelerator_id):
            if node_uuid not in self._gpu_snapshot_indices_by_node:
                try:
                    snapshot = self._plugin.ctx.nodes.get_inventory_gpu_indices(node_id=node_uuid)
                except (PluginUnavailableError, PluginRateLimitError):
                    snapshot = None
                if snapshot is not None and snapshot.node_id != node_uuid:
                    raise ValueError("宿主 GPU 快照节点不匹配")
                indices = {}
                for item in snapshot.devices if snapshot is not None else ():
                    if (not is_nvidia_gpu_uuid(item.accelerator_id) or type(item.index) is not int
                            or not 0 <= item.index <= 65_535 or item.accelerator_id in indices
                            or item.index in indices.values()):
                        raise ValueError("宿主 GPU 快照索引无效或冲突")
                    indices[item.accelerator_id] = item.index
                self._gpu_snapshot_indices_by_node[node_uuid] = indices
            probed = self._gpu_snapshot_indices_by_node[node_uuid]
            if accelerator_id in probed:
                return probed[accelerator_id]
            # 无可信索引时仅投递后台受控采集，普通调度周期不等待节点RPC。
            if node_uuid not in self._gpu_collect_requested:
                self._gpu_collect_requested.add(node_uuid)
                try:
                    result = self._plugin.ctx.nodes.collect_inventory_gpu_indices(node_id=node_uuid)
                    if result.node_id != node_uuid:
                        raise ValueError("宿主 GPU 采集节点不匹配")
                except (PluginConflictError, PluginUnavailableError, PluginRateLimitError):
                    pass
            raise GpuIndexPendingError("等待节点可信 GPU 索引采集")
        if node_uuid not in self._gpu_indices_by_node:
            from .. import _query_node_accelerator_telemetry
            from .inventory_live_v3 import telemetry_rows_to_gpu_indices

            rows = _query_node_accelerator_telemetry(self._plugin, node_uuid)
            self._gpu_indices_by_node[node_uuid] = telemetry_rows_to_gpu_indices(rows)
        indices = self._gpu_indices_by_node[node_uuid]
        if accelerator_id in indices:
            return indices[accelerator_id]
        raise ValueError("whole GPU accelerator_id 缺少可信物理 GPU index")

    def verify_gpu_selection(self, node_uuid: str, selections: tuple[GpuAllocationSelection, ...]) -> None:
        """在领取队列和预留GPU前完成可信物理索引校验。"""
        from .inventory_live_v3 import is_nvidia_gpu_uuid
        for selection in selections:
            device = self._repository.get_gpu_device(selection.gpu_device_id)
            if device is None or device.node_uuid != node_uuid or device.version != selection.expected_device_version:
                raise GpuIndexPendingError("等待 GPU 设备库存更新")
            if (device.vendor.casefold() == "nvidia" and not (selection.mig_slice_id or device.mig_parent_id or device.mig_enabled)
                    and is_nvidia_gpu_uuid(device.accelerator_id)):
                self._physical_gpu_index(node_uuid, device.accelerator_id, vendor=device.vendor)

    def build_envelope(self, intent: SingleEntryDispatchIntent):
        """为单条派发意图构建 Runner 信封：校验 payload 并组装 JobSpec 与 GPU 绑定。"""
        if type(intent) is not SingleEntryDispatchIntent:
            raise TypeError("intent 必须是精确 SingleEntryDispatchIntent")
        payload = self._job_payload(intent.job_id)
        if payload is None:
            raise LookupError("构建 Runner 信封时任务不存在")
        if payload.get("dataset_archive_pending") is True:
            from .scheduler_preparation_v3 import DatasetPreparationPendingError
            raise DatasetPreparationPendingError("正在准备数据集归档")
        env_spec = self._env_spec(payload)
        compute = self._compute_request(payload)
        reserved = self._repository.reserved_compute(intent.job_id).get(intent.node_uuid)
        if reserved is not None:
            apply_compute_limits(env_spec, reserved, explicit=compute is not None and compute[0] is not None)
        elif compute is not None:
            raise ComputeCapacityUnavailable("显式任务缺少计算资源预留")
        env_vars = payload.get("env_vars", {})
        if type(env_vars) is not dict:
            raise TypeError("env_vars 必须是精确 dict")
        dataset_refs = payload.get("dataset_version_refs", [])
        if type(dataset_refs) is not list or any(type(item) is not dict for item in dataset_refs):
            raise TypeError("dataset_version_refs 必须是 dict list")
        secret_bindings = payload.get("secret_bindings", [])
        service_endpoints = payload.get("service_endpoints", [])
        if type(secret_bindings) is not list or any(type(item) is not dict for item in secret_bindings):
            raise TypeError("secret_bindings 必须是 dict list")
        if type(service_endpoints) is not list or any(type(item) is not dict for item in service_endpoints):
            raise TypeError("service_endpoints 必须是 dict list")
        timeout_seconds = _exact_int(
            payload.get("timeout_seconds", 0),
            field_name="timeout_seconds",
            minimum=0,
            maximum=7 * 24 * 3600,
        )
        max_runtime_seconds = _exact_int(
            payload.get("max_runtime_seconds", 0),
            field_name="max_runtime_seconds",
            minimum=0,
            maximum=7 * 24 * 3600,
        )
        effective_timeout = min((s for s in (timeout_seconds, max_runtime_seconds) if s), default=7 * 24 * 3600)
        # 提交人既进 job_spec（Runner 据此派生节点侧持久用户），也进信封的
        # actor_context（宿主侧授权）。只解析一次，保证两处同源。
        actor_user_id = _exact_int(
            payload.get("submitted_by_user_id"),
            field_name="submitted_by_user_id",
            minimum=1,
            maximum=2**63 - 1,
        )
        job_spec = JobSpecForRunner(
            job_id=intent.job_id,
            project_id=intent.project_id,
            env_preset_version_spec=env_spec,
            entrypoint=_text(payload.get("runner_entrypoint", payload.get("entrypoint")),
                             field_name="entrypoint", maximum=500),
            args=_string_tuple(payload.get("runner_args", payload.get("args", [])), field_name="args"),
            env_vars=tuple(sorted(
                (
                    _text(key, field_name="env key", maximum=128),
                    _text(value, field_name="env value", maximum=4096, allow_empty=True),
                )
                for key, value in env_vars.items()
            )),
            working_dir=self._working_dir(payload),
            timeout_seconds=effective_timeout,
            repro_bundle=dict(payload.get("repro_bundle") or {}),
            dataset_version_refs=tuple(dict(item) for item in dataset_refs),
            secret_refs=_string_tuple(payload.get("secret_refs", []), field_name="secret_refs"),
            secret_bindings=tuple(dict(item) for item in secret_bindings),
            code_repo_ref=dict(payload.get("code_repo_ref") or {}),
            service_endpoints=tuple(dict(item) for item in service_endpoints),
            submitted_by_user_id=actor_user_id,
        )
        gpu = self._gpu_request(payload)
        expected = 0 if gpu.get("kind") == "cpu" else gpu["count"]
        if len(intent.allocations) != expected:
            raise ValueError("Runner GPU 分配数与任务请求不一致")
        bindings: list[RunnerGpuIndexBinding] = []
        for allocation in intent.allocations:
            device = self._repository.get_gpu_device(allocation.gpu_device_id)
            if device is None or device.node_uuid != intent.node_uuid:
                raise ValueError("Runner 信封 GPU 设备不存在或节点不匹配")
            bindings.append(RunnerGpuIndexBinding(
                allocation.allocation_id,
                allocation.gpu_device_id,
                allocation.mig_slice_id,
                intent.node_uuid,
                self._physical_gpu_index(
                    device.node_uuid, device.accelerator_id, vendor=device.vendor,
                    mig_slice=bool(allocation.mig_slice_id or device.mig_parent_id or device.mig_enabled),
                ),
            ))
        return build_single_entry_runner_envelope(
            intent,
            job_spec,
            tuple(bindings),
            actor_user_id,
        )

    def deliver_core(self, api_name: str, payload: dict[str, object]) -> object:
        """向 training-core 投递 API 调用（状态/结算类保持 kwargs 形态）。"""
        if api_name in {"training.job.update_state", "training.budget.settle"}:
            return self._call_training_core(api_name, **payload)
        return self._call_training_core(api_name, dict(payload))

    def deliver_runner(
        self,
        plugin_id: str,
        api_name: str,
        delegation_reference: str,
        payload: dict[str, object],
    ) -> object:
        """经插件委托通道向 Runner 插件投递派发请求；不确定错误先记诊断再上抛。"""
        try:
            return self._plugin.call_plugin_api_delegated(
                plugin_id,
                api_name,
                delegation_reference,
                f"training-dispatch:{payload.get('dispatch_id', '')}",
                dict(payload),
            )
        except Exception as exc:
            try:
                raw_error_type = exc.error_type
            except AttributeError:
                raw_error_type = None
            error_type = raw_error_type if isinstance(raw_error_type, str) and raw_error_type else type(exc).__name__
            if error_type == "RunnerDispatchUncertainError":
                job_spec = payload.get("job_spec")
                project_id = str(job_spec.get("project_id") or "") if isinstance(job_spec, dict) else ""
                job_id = str(payload.get("job_id") or "")
                dispatch_id = str(payload.get("dispatch_id") or "")
                if job_id and project_id:
                    try:
                        from ...services.timeline import record_dispatch_uncertain_diagnosis
                        record_dispatch_uncertain_diagnosis(
                            job_id=job_id,
                            project_id=project_id,
                            dispatch_id=dispatch_id,
                            reason=str(exc),
                        )
                    except Exception:
                        pass
            raise


__all__ = ("SchedulerHostAdapterV3",)
