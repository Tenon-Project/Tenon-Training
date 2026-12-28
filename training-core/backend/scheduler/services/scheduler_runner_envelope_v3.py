"""Scheduler V3 单条任务 Runner 信封的严格本地构造边界。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from json import dumps
from math import copysign, isfinite
from re import fullmatch

from src.plugin_sdk.workload import (
    GpuAllocationForRunner,
    JobSpecForRunner,
    NodeGpuAssignment,
    SecretEnvBindingForRunner,
    ServiceEndpointForRunner,
)

from ...dtos import CORE_PLUGIN_ID
from .scheduler_tick_v3 import (
    DispatchAllocation,
    SingleEntryDispatchIntent,
)


_MAX_JSON_DEPTH = 16
_MAX_JSON_CONTAINER = 2_048
_MAX_JSON_NODES = 16_384
_MAX_JSON_STRING = 16_384
_MAX_RUNNER_TIMEOUT_SECONDS = 7 * 24 * 60 * 60
_MAX_ACTOR_USER_ID = 2**63 - 1
_ENVELOPE_SIZE = 10
_BINDING_SIZE = 5
_SENSITIVE_ENV_SEGMENTS = frozenset({
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "CREDENTIAL",
    "CREDENTIALS",
})
_SENSITIVE_ENV_COMPACT_SUFFIXES = (
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "CREDENTIAL",
    "CREDENTIALS",
    "PRIVATEKEY",
    "APIKEY",
    "ACCESSKEY",
    "ACCESSKEYID",
)


def _copy_exact_utc_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为精确 UTC datetime，并重建为规范 UTC 实例保留 fold 语义。"""
    if (
        type(value) is not datetime
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise ValueError(f"{field_name} 必须是精确 UTC datetime")
    return datetime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.microsecond,
        tzinfo=timezone.utc,
        fold=value.fold,
    )


def _strict_text(
    value: object,
    *,
    field_name: str,
    max_characters: int,
    allow_empty: bool = False,
    identity: bool = False,
) -> str:
    """严格校验文本：禁首尾空白、限长、可 UTF-8 编码，且拒绝控制字符。

    Args:
        value: 待校验的原始值。
        field_name: 字段名，用于生成错误文案。
        max_characters: 最大字符数。
        allow_empty: 是否允许空串。
        identity: 为 True 时额外禁止任何空白字符（标识类字段）。

    Returns:
        原样返回的校验通过文本。

    Raises:
        TypeError: 值不是精确 str。
        ValueError: 含首尾空白、为空、超长、非法 UTF-8、含控制字符或标识字段含空白。
    """
    if type(value) is not str:
        raise TypeError(f"{field_name} 必须是精确字符串")
    if value != value.strip():
        raise ValueError(f"{field_name} 不允许首尾空白")
    if not allow_empty and not value:
        raise ValueError(f"{field_name} 不能为空")
    if len(value) > max_characters:
        raise ValueError(f"{field_name} 过长")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} 包含控制字符")
    if identity and any(character.isspace() for character in value):
        raise ValueError(f"{field_name} 不能包含空白")
    return value


def _strict_identity(
    value: object,
    *,
    field_name: str,
    max_characters: int = 128,
    allow_empty: bool = False,
) -> str:
    """以标识字段规则校验文本：禁止空值与任何空白字符。"""
    return _strict_text(
        value,
        field_name=field_name,
        max_characters=max_characters,
        allow_empty=allow_empty,
        identity=True,
    )


def _strict_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    """校验整数值为精确 int 且落在闭区间内。"""
    if type(value) is not int:
        raise TypeError(f"{field_name} 必须是精确整数")
    if value < minimum or value > maximum:
        raise ValueError(f"{field_name} 超出范围")
    return value


def _strict_json_string(value: object, *, field_name: str) -> str:
    """校验 JSON 文本字段的类型、长度上限与 UTF-8 合法性。"""
    if type(value) is not str:
        raise TypeError(f"{field_name} 必须是精确 JSON 字符串")
    if len(value) > _MAX_JSON_STRING:
        raise ValueError(f"{field_name} JSON 字符串过长")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} JSON 字符串必须是有效 UTF-8") from exc
    return value


def _freeze_json(
    value: object,
    *,
    field_name: str,
    depth: int = 0,
    counter: list[int] | None = None,
) -> tuple:
    """把 JSON 值递归冻结为带类型标签的不可变 tuple 形态。

    对象键按字典序排序去重，浮点 -0.0 归一为 0.0，同时施加深度、
    容器大小与节点总数上限，确保签名载荷可复现且不会被超大 JSON 撑爆。

    Args:
        value: 待冻结的 JSON 值。
        field_name: 字段路径前缀，用于生成错误文案。
        depth: 当前递归深度。
        counter: 跨层共享的节点计数累加器。

    Returns:
        (tag, payload...) 形式的冻结 tuple。

    Raises:
        TypeError: 含非精确 JSON 类型。
        ValueError: 超出深度/容器/节点上限，整数越界，浮点非有限或 key 重复。
    """
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > _MAX_JSON_NODES:
        raise ValueError(f"{field_name} JSON 节点过多")
    if depth > _MAX_JSON_DEPTH:
        raise ValueError(f"{field_name} JSON 深度过大")
    if value is None:
        return ("null",)
    if type(value) is bool:
        return ("bool", value)
    if type(value) is int:
        if value < -(2**63) or value > 2**63 - 1:
            raise ValueError(f"{field_name} JSON 整数超出范围")
        return ("int", value)
    if type(value) is float:
        if not isfinite(value):
            raise ValueError(f"{field_name} JSON 浮点数必须有限")
        return ("float", 0.0 if value == 0.0 else value)
    if type(value) is str:
        return ("str", _strict_json_string(value, field_name=field_name))
    if type(value) is dict:
        if len(value) > _MAX_JSON_CONTAINER:
            raise ValueError(f"{field_name} JSON 容器过大")
        pairs: list[tuple[str, tuple]] = []
        for key, item in value.items():
            exact_key = _strict_json_string(key, field_name=f"{field_name} key")
            pairs.append((
                exact_key,
                _freeze_json(
                    item,
                    field_name=f"{field_name}.{exact_key}",
                    depth=depth + 1,
                    counter=counter,
                ),
            ))
        pairs.sort(key=lambda item: item[0])
        keys = tuple(item[0] for item in pairs)
        if len(keys) != len(set(keys)):
            raise ValueError(f"{field_name} JSON key 重复")
        return ("object", tuple(pairs))
    if type(value) in {list, tuple}:
        if len(value) > _MAX_JSON_CONTAINER:
            raise ValueError(f"{field_name} JSON 容器过大")
        return (
            "array",
            tuple(
                _freeze_json(
                    item,
                    field_name=f"{field_name}[{index}]",
                    depth=depth + 1,
                    counter=counter,
                )
                for index, item in enumerate(value)
            ),
        )
    raise TypeError(f"{field_name} 包含非精确 JSON 类型")


def _thaw_json(
    frozen: object,
    *,
    field_name: str,
    depth: int = 0,
    counter: list[int] | None = None,
) -> object:
    """把冻结的 JSON 形态还原为原生值，并逐项复验 shape 与规范化约束。

    还原过程同时校验 key 严格递增（证明冻结时已排序去重）、浮点非负零、
    整数在 64 位范围内，防止签名后载荷被替换成不等价的形态。

    Args:
        frozen: _freeze_json 产出的冻结 tuple。
        field_name: 字段路径前缀，用于生成错误文案。
        depth: 当前递归深度。
        counter: 跨层共享的节点计数累加器。

    Returns:
        还原后的原生 Python 值。

    Raises:
        TypeError: 冻结形态或 tag 类型不符。
        ValueError: shape 非法、tag 未知、超限或 key 顺序/唯一性无效。
    """
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > _MAX_JSON_NODES:
        raise ValueError(f"{field_name} JSON 节点过多")
    if depth > _MAX_JSON_DEPTH:
        raise ValueError(f"{field_name} JSON 深度过大")
    if type(frozen) is not tuple or not frozen:
        raise TypeError(f"{field_name} 冻结 JSON shape 无效")
    tag = frozen[0]
    if type(tag) is not str:
        raise TypeError(f"{field_name} 冻结 JSON tag 无效")
    if tag == "null":
        if len(frozen) != 1:
            raise ValueError(f"{field_name} 冻结 JSON null shape 无效")
        return None
    if tag == "bool":
        if len(frozen) != 2 or type(frozen[1]) is not bool:
            raise ValueError(f"{field_name} 冻结 JSON bool shape 无效")
        return frozen[1]
    if tag == "int":
        if (
            len(frozen) != 2
            or type(frozen[1]) is not int
            or frozen[1] < -(2**63)
            or frozen[1] > 2**63 - 1
        ):
            raise ValueError(f"{field_name} 冻结 JSON int shape 无效")
        return frozen[1]
    if tag == "float":
        if len(frozen) != 2 or type(frozen[1]) is not float or not isfinite(frozen[1]):
            raise ValueError(f"{field_name} 冻结 JSON float shape 无效")
        if frozen[1] == 0.0 and copysign(1.0, frozen[1]) < 0.0:
            raise ValueError(f"{field_name} 冻结 JSON float 未规范化")
        return frozen[1]
    if tag == "str":
        if len(frozen) != 2:
            raise ValueError(f"{field_name} 冻结 JSON str shape 无效")
        return _strict_json_string(frozen[1], field_name=field_name)
    if tag == "array":
        if len(frozen) != 2 or type(frozen[1]) is not tuple:
            raise ValueError(f"{field_name} 冻结 JSON array shape 无效")
        if len(frozen[1]) > _MAX_JSON_CONTAINER:
            raise ValueError(f"{field_name} 冻结 JSON 容器过大")
        return [
            _thaw_json(
                item,
                field_name=f"{field_name}[{index}]",
                depth=depth + 1,
                counter=counter,
            )
            for index, item in enumerate(frozen[1])
        ]
    if tag == "object":
        if len(frozen) != 2 or type(frozen[1]) is not tuple:
            raise ValueError(f"{field_name} 冻结 JSON object shape 无效")
        if len(frozen[1]) > _MAX_JSON_CONTAINER:
            raise ValueError(f"{field_name} 冻结 JSON 容器过大")
        result: dict[str, object] = {}
        previous_key: str | None = None
        for pair in frozen[1]:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError(f"{field_name} 冻结 JSON pair shape 无效")
            key = _strict_json_string(pair[0], field_name=f"{field_name} key")
            if previous_key is not None and key <= previous_key:
                raise ValueError(f"{field_name} 冻结 JSON key 顺序或唯一性无效")
            previous_key = key
            result[key] = _thaw_json(
                pair[1],
                field_name=f"{field_name}.{key}",
                depth=depth + 1,
                counter=counter,
            )
        return result
    raise ValueError(f"{field_name} 冻结 JSON tag 未知")


def _rebuild_intent(value: object) -> SingleEntryDispatchIntent:
    """按字段重建派发意图及其全部分配项，阻断跨层可变引用。

    Args:
        value: 待重建的派发意图。

    Returns:
        字段完全一致的新派发意图实例。

    Raises:
        TypeError: 意图或分配项类型不符。
        ValueError: transitioned_at 不是精确 UTC datetime。
    """
    if type(value) is not SingleEntryDispatchIntent:
        raise TypeError("intent 必须是精确 SingleEntryDispatchIntent")
    if type(value.allocations) is not tuple:
        raise TypeError("intent allocations 必须是精确 tuple")
    allocations: list[DispatchAllocation] = []
    for allocation in value.allocations:
        if type(allocation) is not DispatchAllocation:
            raise TypeError("intent allocation 必须是精确 DispatchAllocation")
        allocations.append(DispatchAllocation(
            allocation_id=allocation.allocation_id,
            gpu_device_id=allocation.gpu_device_id,
            mig_slice_id=allocation.mig_slice_id,
            state=allocation.state,
        ))
    return SingleEntryDispatchIntent(
        entry_id=value.entry_id,
        job_id=value.job_id,
        project_id=value.project_id,
        job_version=value.job_version,
        entry_version=value.entry_version,
        transitioned_at=_copy_exact_utc_datetime(
            value.transitioned_at,
            field_name="intent transitioned_at",
        ),
        runner_kind=value.runner_kind,
        runner_plugin_id=value.runner_plugin_id,
        node_uuid=value.node_uuid,
        allocations=tuple(allocations),
    )


class RunnerGpuIndexBinding(tuple):
    """一个 dispatch allocation 到非 MIG GPU index 的严格冻结绑定。"""

    __slots__ = ()

    def __new__(
        cls: type[RunnerGpuIndexBinding],
        allocation_id: str,
        gpu_device_id: str,
        mig_slice_id: str,
        node_uuid: str,
        gpu_index: int,
    ) -> RunnerGpuIndexBinding:
        """逐项严格校验五个绑定字段后创建不可变 tuple 值。

        Args:
            cls: 被实例化的类，必须是精确 RunnerGpuIndexBinding。
            allocation_id: GPU 分配 ID。
            gpu_device_id: GPU 设备 ID。
            mig_slice_id: MIG 切片标识，允许为空。
            node_uuid: 节点 UUID。
            gpu_index: 非 MIG 场景下的 GPU 索引，取值 0 到 65535。

        Returns:
            冻结后的绑定 tuple。

        Raises:
            TypeError: 尝试子类化，或字段类型不符。
            ValueError: 标识字段非法或索引越界。
        """
        if cls is not RunnerGpuIndexBinding:
            raise TypeError("RunnerGpuIndexBinding 不允许子类")
        values = (
            _strict_identity(allocation_id, field_name="binding allocation_id"),
            _strict_identity(gpu_device_id, field_name="binding gpu_device_id"),
            _strict_identity(
                mig_slice_id,
                field_name="binding mig_slice_id",
                allow_empty=True,
            ),
            _strict_identity(node_uuid, field_name="binding node_uuid", max_characters=64),
            _strict_int(
                gpu_index,
                field_name="binding gpu_index 索引",
                minimum=0,
                maximum=65_535,
            ),
        )
        return tuple.__new__(cls, values)

    @property
    def allocation_id(self) -> str:
        """返回绑定的 GPU 分配 ID。"""
        return self[0]

    @property
    def gpu_device_id(self) -> str:
        """返回绑定的 GPU 设备 ID。"""
        return self[1]

    @property
    def mig_slice_id(self) -> str:
        """返回绑定的 MIG 切片标识；非 MIG 场景为空串。"""
        return self[2]

    @property
    def node_uuid(self) -> str:
        """返回绑定所属节点 UUID。"""
        return self[3]

    @property
    def gpu_index(self) -> int:
        """返回绑定的 GPU 索引。"""
        return self[4]


def _rebuild_binding(value: object) -> RunnerGpuIndexBinding:
    """按底层 tuple 重建绑定，并复验属性访问与原始 tuple 完全一致。

    Args:
        value: 待重建的 GPU 索引绑定。

    Returns:
        校验通过的 RunnerGpuIndexBinding。

    Raises:
        TypeError: 绑定类型不符。
        ValueError: tuple 长度不符，或重建结果与原始 tuple 不一致。
    """
    if type(value) is not RunnerGpuIndexBinding:
        raise TypeError("binding 必须是精确 RunnerGpuIndexBinding")
    raw = tuple(value)
    if len(raw) != _BINDING_SIZE:
        raise ValueError("binding tuple shape 无效")
    rebuilt = RunnerGpuIndexBinding(raw[0], raw[1], raw[2], raw[3], raw[4])
    if tuple(rebuilt) != raw:
        raise ValueError("binding 字段与底层 tuple 不一致")
    return rebuilt


def _rebuild_bindings(
    values: object,
    *,
    intent: SingleEntryDispatchIntent,
) -> tuple[RunnerGpuIndexBinding, ...]:
    """重建全部绑定并与派发意图的分配项逐一对齐。

    校验数量一致、身份与顺序匹配、节点归属一致、GPU 索引不重复，
    并拒绝 MIG 绑定（当前 Runner 信封不支持 MIG）。

    Args:
        values: 待重建的绑定元组。
        intent: 对应的派发意图。

    Returns:
        与 intent.allocations 顺序一致的绑定元组。

    Raises:
        TypeError: 绑定容器或单个绑定类型不符。
        ValueError: 数量、身份、顺序、节点或索引校验失败。
    """
    if type(values) is not tuple:
        raise TypeError("bindings 必须是精确 tuple")
    if len(values) != len(intent.allocations):
        raise ValueError("binding 数量与 allocation 数量不一致")
    rebuilt = tuple(_rebuild_binding(value) for value in values)
    indices: list[int] = []
    for allocation, binding in zip(intent.allocations, rebuilt, strict=True):
        if (
            binding.allocation_id != allocation.allocation_id
            or binding.gpu_device_id != allocation.gpu_device_id
            or binding.mig_slice_id != allocation.mig_slice_id
        ):
            raise ValueError("binding 与 allocation 身份或顺序不匹配")
        if binding.node_uuid != intent.node_uuid:
            raise ValueError("binding node 与 intent 不匹配")
        if allocation.mig_slice_id or binding.mig_slice_id:
            raise ValueError("当前 Runner 信封不支持 MIG")
        indices.append(binding.gpu_index)
    if len(indices) != len(set(indices)):
        raise ValueError("binding GPU index 重复")
    return rebuilt


def _strict_job_spec(
    value: object,
    *,
    expected_job_id: str,
    expected_project_id: str,
    expected_runner_kind: str,
) -> tuple:
    """严格校验 Runner 任务规格，确认其与派发意图的任务身份完全一致。

    覆盖任务与项目身份、env 预设的 JSON 冻结往返、runner kind 匹配、
    entrypoint 与 args 的限长有界校验，以及后续 GPU、密钥、服务端点等字段。

    Args:
        value: 待校验的 JobSpecForRunner。
        expected_job_id: 期望的任务 ID。
        expected_project_id: 期望的项目 ID。
        expected_runner_kind: 期望的 runner 类型。

    Returns:
        校验通过的任务规格对象。

    Raises:
        TypeError: 规格或子字段类型不符。
        ValueError: 身份不匹配、字段超限或含非法内容。
    """
    if type(value) is not JobSpecForRunner:
        raise TypeError("job_spec 必须是精确 JobSpecForRunner")
    job_id = _strict_identity(value.job_id, field_name="job_spec job_id", max_characters=64)
    if job_id != expected_job_id:
        raise ValueError("job_spec 任务身份不匹配")
    project_id = _strict_identity(
        value.project_id,
        field_name="job_spec project_id",
        max_characters=64,
    )
    if project_id != expected_project_id:
        raise ValueError("job_spec 项目身份与 intent 不匹配")
    if type(value.env_preset_version_spec) is not dict:
        raise TypeError("job_spec env 必须是精确 JSON object")
    env_frozen = _freeze_json(
        value.env_preset_version_spec,
        field_name="job_spec env",
    )
    env_plain = _thaw_json(env_frozen, field_name="job_spec env")
    if type(env_plain) is not dict:
        raise TypeError("job_spec env 必须是 JSON object")
    env_kind = _strict_identity(
        env_plain.get("kind"),
        field_name="job_spec env runner kind",
        max_characters=32,
    )
    if env_kind != expected_runner_kind:
        raise ValueError("job_spec env runner kind 与 intent 不匹配")
    entrypoint = _strict_text(
        value.entrypoint,
        field_name="job_spec entrypoint",
        max_characters=500,
    )
    if type(value.args) is not tuple or len(value.args) > 256:
        raise TypeError("job_spec args 必须是有界精确 tuple")
    args: list[str] = []
    for item in value.args:
        if type(item) is not str:
            raise TypeError("job_spec args 元素必须是精确字符串")
        args.append(_strict_json_string(item, field_name="job_spec arg"))
    if type(value.env_vars) is not tuple or len(value.env_vars) > 512:
        raise TypeError("job_spec env_vars 必须是有界精确 tuple")
    env_vars: list[tuple[str, str]] = []
    env_names: list[str] = []
    for item in value.env_vars:
        if type(item) is not tuple or len(item) != 2:
            raise TypeError("job_spec env_vars item 必须是精确二元 tuple")
        name = _strict_identity(item[0], field_name="job_spec env name", max_characters=256)
        if fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
            raise ValueError("job_spec env name 无效")
        upper_name = name.upper()
        if (
            any(
                segment in _SENSITIVE_ENV_SEGMENTS
                for segment in upper_name.split("_")
            )
            or upper_name.replace("_", "").endswith(
                _SENSITIVE_ENV_COMPACT_SUFFIXES
            )
        ):
            raise ValueError("job_spec 敏感 env 必须通过 secret binding 声明")
        env_value = _strict_json_string(item[1], field_name="job_spec env value")
        env_names.append(name)
        env_vars.append((name, env_value))
    if len(env_names) != len(set(env_names)):
        raise ValueError("job_spec env 重复")
    working_dir = _strict_text(
        value.working_dir,
        field_name="job_spec working_dir",
        max_characters=500,
    )
    if not working_dir.startswith("/") or ".." in working_dir.split("/"):
        raise ValueError("job_spec working_dir 必须是安全绝对路径")
    timeout = _strict_int(
        value.timeout_seconds,
        field_name="job_spec timeout_seconds",
        minimum=0,
        maximum=_MAX_RUNNER_TIMEOUT_SECONDS,
    )
    if type(value.repro_bundle) is not dict:
        raise TypeError("job_spec repro_bundle 必须是精确 JSON object")
    repro = _freeze_json(value.repro_bundle, field_name="job_spec repro_bundle")
    if type(value.dataset_version_refs) is not tuple or len(value.dataset_version_refs) > 500:
        raise TypeError("job_spec dataset_version_refs 必须是有界精确 tuple")
    dataset_refs: list[object] = []
    for index, item in enumerate(value.dataset_version_refs):
        if type(item) is not dict or not item:
            raise TypeError("job_spec dataset ref 必须是非空精确 JSON object")
        frozen_ref = _freeze_json(item, field_name=f"job_spec dataset ref {index}")
        dataset_refs.append(_thaw_json(frozen_ref, field_name=f"job_spec dataset ref {index}"))
    if type(value.secret_refs) is not tuple or len(value.secret_refs) > 256:
        raise TypeError("job_spec secret_refs 必须是有界精确 tuple")
    secret_refs = tuple(
        _strict_identity(item, field_name="job_spec secret ref", max_characters=500)
        for item in value.secret_refs
    )
    if len(secret_refs) != len(set(secret_refs)):
        raise ValueError("job_spec secret ref 重复")
    if type(value.secret_bindings) is not tuple or len(value.secret_bindings) > 256:
        raise TypeError("job_spec secret_bindings 必须是有界精确 tuple")
    secret_bindings: list[dict[str, str]] = []
    binding_names: list[str] = []
    for item in value.secret_bindings:
        if type(item) is not SecretEnvBindingForRunner:
            raise TypeError("job_spec secret binding 必须是精确公开 DTO")
        env_name = _strict_identity(
            item.env_name,
            field_name="job_spec secret binding env_name",
            max_characters=256,
        )
        secret_ref = _strict_identity(
            item.secret_ref,
            field_name="job_spec secret binding secret_ref",
            max_characters=500,
        )
        rebuilt_binding = SecretEnvBindingForRunner(env_name=env_name, secret_ref=secret_ref)
        if rebuilt_binding != item:
            raise ValueError("job_spec secret binding 字段不一致")
        if secret_ref not in secret_refs:
            raise ValueError("job_spec secret binding 引用了未声明 secret")
        binding_names.append(env_name)
        secret_bindings.append({"env_name": env_name, "secret_ref": secret_ref})
    if len(binding_names) != len(set(binding_names)):
        raise ValueError("job_spec secret binding env 重复")
    # 0 表示旧调度器或系统任务；Runner 据此回退到按任务隔离，不建平台用户。
    submitted_by = _strict_int(
        value.submitted_by_user_id,
        field_name="job_spec submitted_by_user_id",
        minimum=0,
        maximum=2**63 - 1,
    )
    if type(value.code_repo_ref) is not dict:
        raise TypeError("job_spec code_repo_ref 必须是精确 JSON object")
    code_repo: dict[str, str] = {}
    for key, item in value.code_repo_ref.items():
        code_key = _strict_identity(key, field_name="job_spec code key", max_characters=256)
        code_repo[code_key] = _strict_json_string(item, field_name="job_spec code value")
    if type(value.service_endpoints) is not tuple or len(value.service_endpoints) > 128:
        raise TypeError("job_spec service_endpoints 必须是有界精确 tuple")
    endpoints: list[dict[str, object]] = []
    endpoint_names: list[str] = []
    endpoint_ports: list[int] = []
    for item in value.service_endpoints:
        if type(item) is not ServiceEndpointForRunner:
            raise TypeError("job_spec service endpoint 必须是精确公开 DTO")
        name = _strict_identity(item.name, field_name="job_spec service endpoint name")
        protocol = _strict_identity(
            item.protocol,
            field_name="job_spec service endpoint protocol",
            max_characters=16,
        )
        port = _strict_int(
            item.container_port,
            field_name="job_spec service endpoint port",
            minimum=1,
            maximum=65_535,
        )
        base_path = _strict_text(
            item.base_path,
            field_name="job_spec service endpoint path",
            max_characters=1_024,
        )
        rebuilt_endpoint = ServiceEndpointForRunner(name, protocol, port, base_path)
        if rebuilt_endpoint != item:
            raise ValueError("job_spec service endpoint 字段不一致")
        endpoint_names.append(name)
        endpoint_ports.append(port)
        endpoints.append({
            "name": name,
            "protocol": protocol,
            "container_port": port,
            "base_path": base_path,
        })
    if (
        len(endpoint_names) != len(set(endpoint_names))
        or len(endpoint_ports) != len(set(endpoint_ports))
    ):
        raise ValueError("job_spec service endpoint 重复")
    plain = {
        "job_id": job_id,
        "project_id": project_id,
        "env_preset_version_spec": env_plain,
        "entrypoint": entrypoint,
        "args": args,
        "env_vars": [list(item) for item in env_vars],
        "working_dir": working_dir,
        "timeout_seconds": timeout,
        "repro_bundle": _thaw_json(repro, field_name="job_spec repro_bundle"),
        "dataset_version_refs": dataset_refs,
        "secret_refs": list(secret_refs),
        "secret_bindings": secret_bindings,
        "code_repo_ref": code_repo,
        "service_endpoints": endpoints,
        # 提交人进入 job_spec 而非仅 actor_context：Runner 需要它派生节点侧
        # 的持久用户身份，而 actor_context 只用于宿主侧授权。
        "submitted_by_user_id": submitted_by,
    }
    frozen = _freeze_json(plain, field_name="job_spec payload")
    if _thaw_json(frozen, field_name="job_spec payload") != plain:
        raise ValueError("job_spec payload 冻结重建不一致")
    return frozen


def _job_from_payload(value: object, *, expected_job_id: str) -> JobSpecForRunner:
    """从冻结还原出的 payload dict 重建 JobSpecForRunner 公开 DTO。

    要求字段集合精确匹配（未知字段一律拒绝），嵌套容器逐项重建为
    类型化 DTO，并确认任务身份与期望值一致。

    Args:
        value: 待重建的 job_spec payload dict。
        expected_job_id: 期望的任务 ID。

    Returns:
        重建后的 JobSpecForRunner。

    Raises:
        TypeError: payload 或嵌套容器类型不符。
        ValueError: 字段集合不精确、嵌套项 shape 非法或任务身份不匹配。
    """
    if type(value) is not dict:
        raise TypeError("job_spec payload 必须是精确 dict")
    expected_fields = {
        "job_id",
        "project_id",
        "env_preset_version_spec",
        "entrypoint",
        "args",
        "env_vars",
        "working_dir",
        "timeout_seconds",
        "repro_bundle",
        "dataset_version_refs",
        "secret_refs",
        "secret_bindings",
        "code_repo_ref",
        "service_endpoints",
        "submitted_by_user_id",
    }
    if set(value) != expected_fields:
        raise ValueError("job_spec payload 字段集合无效")
    bindings_raw = value["secret_bindings"]
    endpoints_raw = value["service_endpoints"]
    if type(bindings_raw) is not list or type(endpoints_raw) is not list:
        raise TypeError("job_spec payload 嵌套容器无效")
    bindings: list[SecretEnvBindingForRunner] = []
    for item in bindings_raw:
        if type(item) is not dict or set(item) != {"env_name", "secret_ref"}:
            raise ValueError("job_spec payload secret binding 无效")
        bindings.append(SecretEnvBindingForRunner(
            env_name=item["env_name"],
            secret_ref=item["secret_ref"],
        ))
    endpoints: list[ServiceEndpointForRunner] = []
    for item in endpoints_raw:
        if type(item) is not dict or set(item) != {
            "name",
            "protocol",
            "container_port",
            "base_path",
        }:
            raise ValueError("job_spec payload service endpoint 无效")
        endpoints.append(ServiceEndpointForRunner(
            name=item["name"],
            protocol=item["protocol"],
            container_port=item["container_port"],
            base_path=item["base_path"],
        ))
    args = value["args"]
    env_vars = value["env_vars"]
    dataset_refs = value["dataset_version_refs"]
    secret_refs = value["secret_refs"]
    if not all(type(item) is list and len(item) == 2 for item in env_vars):
        raise TypeError("job_spec payload env_vars 无效")
    job = JobSpecForRunner(
        job_id=value["job_id"],
        project_id=value["project_id"],
        env_preset_version_spec=value["env_preset_version_spec"],
        entrypoint=value["entrypoint"],
        args=tuple(args),
        env_vars=tuple((item[0], item[1]) for item in env_vars),
        working_dir=value["working_dir"],
        timeout_seconds=value["timeout_seconds"],
        repro_bundle=value["repro_bundle"],
        dataset_version_refs=tuple(dataset_refs),
        secret_refs=tuple(secret_refs),
        secret_bindings=tuple(bindings),
        code_repo_ref=value["code_repo_ref"],
        service_endpoints=tuple(endpoints),
        submitted_by_user_id=value["submitted_by_user_id"],
    )
    if job.job_id != expected_job_id:
        raise ValueError("job_spec payload 任务身份不匹配")
    return job


# job_spec 可能携带短时有效的凭据（数据集 presigned_url、venv 依赖预签名地址、
# Runner 注入的 tracking token 等）。派发身份摘要必须只覆盖逻辑内容：同一意图
# 在不同 tick 重新签名 URL / 重新签发 token 不应产生新的 dispatch_id，否则
# ensure 的幂等重放永远匹配不上既有派发绑定，任务会卡在 allocating。
_EPHEMERAL_JOB_SPEC_FIELDS = frozenset({
    'presigned_url', 'expires_at', 'expires_in',
    'requirements_url', 'requirements_presigned_url',
    'wheelhouse_url', 'wheelhouse_presigned_url',
})
# Runner 每个 tick 重新签发、以 `(name, value)` 对注入训练进程的内部环境变量。
# 变量名参与摘要（承载能力差异），值必须抹成固定占位符。
_EPHEMERAL_ENV_NAMES = frozenset({'SM_TRACKING_TOKEN'})
_EPHEMERAL_PLACEHOLDER = '[ephemeral]'


def _dispatch_identity_projection(value: object) -> object:
    """返回 job_spec 的稳定幂等投影（递归抹平短时凭据）。

    Args:
        value: ``_thaw_json`` 之后的 job_spec 树。

    Returns:
        同结构副本：签名地址字段的值替换为占位符，``(name, value)`` 形式的
        短时内部环境变量同样只保留变量名。
    """
    if isinstance(value, dict):
        return {
            str(key): (
                _EPHEMERAL_PLACEHOLDER
                if str(key) in _EPHEMERAL_JOB_SPEC_FIELDS
                else _dispatch_identity_projection(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        if (
            len(value) == 2
            and isinstance(value[0], str)
            and value[0] in _EPHEMERAL_ENV_NAMES
        ):
            return [value[0], _EPHEMERAL_PLACEHOLDER]
        return [_dispatch_identity_projection(item) for item in value]
    return value


def _dispatch_id(
    intent: SingleEntryDispatchIntent,
    bindings: tuple[RunnerGpuIndexBinding, ...],
    actor_user_id: int,
    frozen_job: tuple,
) -> str:
    """按意图、绑定、调用者与 job_spec 计算确定性的 dispatch_id。

    各字段以长度前缀喂入 SHA-256 以避免拼接歧义；job_spec 先做幂等投影
    （抹平短时凭据）再按 key 排序规范化序列化，保证同一派发意图在重签名
    URL 或重签 token 后仍得到相同的 dispatch_id。

    Args:
        intent: 派发意图。
        bindings: 与意图分配项对齐的 GPU 索引绑定。
        actor_user_id: 触发派发的最终用户 ID。
        frozen_job: 冻结后的 job_spec。

    Returns:
        64 位十六进制的 dispatch_id。
    """
    digest = sha256()
    values: list[str] = [
        intent.entry_id,
        str(intent.entry_version),
        intent.job_id,
        intent.project_id,
        str(intent.job_version),
        intent.transitioned_at.isoformat(),
        intent.runner_kind,
        intent.runner_plugin_id,
        intent.node_uuid,
        str(actor_user_id),
        "false",
        CORE_PLUGIN_ID,
    ]
    for allocation, binding in zip(intent.allocations, bindings, strict=True):
        values.extend((
            allocation.allocation_id,
            allocation.gpu_device_id,
            allocation.mig_slice_id,
            allocation.state,
            binding.node_uuid,
            str(binding.gpu_index),
        ))
    for value in values:
        encoded = value.encode("utf-8")
        digest.update(str(len(encoded)).encode("ascii"))
        digest.update(b":")
        digest.update(encoded)
    canonical_job = dumps(
        _dispatch_identity_projection(_thaw_json(frozen_job, field_name="dispatch job_spec")),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest.update(str(len(canonical_job)).encode("ascii"))
    digest.update(b":")
    digest.update(canonical_job)
    return digest.hexdigest()


class RunnerDispatchEnvelope(tuple):
    """可重复生成新鲜公开载荷的严格冻结 Runner 信封。"""

    __slots__ = ()

    def __new__(
        cls: type[RunnerDispatchEnvelope],
        intent: SingleEntryDispatchIntent,
        bindings: tuple[RunnerGpuIndexBinding, ...],
        actor_user_id: int,
        frozen_job: tuple,
    ) -> RunnerDispatchEnvelope:
        """重建意图、绑定与 job_spec 后创建冻结信封并派生 dispatch_id。

        Args:
            cls: 被实例化的类，必须是精确 RunnerDispatchEnvelope。
            intent: 派发意图。
            bindings: GPU 索引绑定元组。
            actor_user_id: 触发派发的最终用户 ID。
            frozen_job: 冻结后的 job_spec。

        Returns:
            含 dispatch_id 与全部公开载荷字段的不可变信封。

        Raises:
            TypeError: 尝试子类化，或入参类型不符。
            ValueError: 绑定与意图不匹配、job_spec 冻结值不一致或身份校验失败。
        """
        if cls is not RunnerDispatchEnvelope:
            raise TypeError("RunnerDispatchEnvelope 不允许子类")
        current_intent = _rebuild_intent(intent)
        current_bindings = _rebuild_bindings(bindings, intent=current_intent)
        actor = _strict_int(
            actor_user_id,
            field_name="actor_user_id",
            minimum=1,
            maximum=_MAX_ACTOR_USER_ID,
        )
        plain_job = _thaw_json(frozen_job, field_name="envelope job_spec")
        job = _job_from_payload(plain_job, expected_job_id=current_intent.job_id)
        rebuilt_job = _strict_job_spec(
            job,
            expected_job_id=current_intent.job_id,
            expected_project_id=current_intent.project_id,
            expected_runner_kind=current_intent.runner_kind,
        )
        if rebuilt_job != frozen_job:
            raise ValueError("envelope job_spec 冻结值不一致")
        dispatch_id = _dispatch_id(
            current_intent,
            current_bindings,
            actor,
            rebuilt_job,
        )
        return tuple.__new__(cls, (
            dispatch_id,
            current_intent.entry_id,
            current_intent.entry_version,
            current_intent.job_id,
            current_intent.runner_kind,
            current_intent.runner_plugin_id,
            actor,
            current_bindings,
            current_intent,
            rebuilt_job,
        ))

    @property
    def dispatch_id(self) -> str:
        """返回本次派发的确定性 ID。"""
        return self[0]

    @property
    def entry_id(self) -> str:
        """返回队列条目 ID。"""
        return self[1]

    @property
    def entry_version(self) -> int:
        """返回派发所依据的队列条目版本。"""
        return self[2]

    @property
    def job_id(self) -> str:
        """返回训练任务 ID。"""
        return self[3]

    @property
    def project_id(self) -> str:
        """返回任务所属项目 ID（从冻结意图重建）。"""
        return _rebuild_intent(self[8]).project_id

    @property
    def job_version(self) -> int:
        """返回任务版本（从冻结意图重建）。"""
        return _rebuild_intent(self[8]).job_version

    @property
    def runner_kind(self) -> str:
        """返回 runner 类型（docker / venv）。"""
        return self[4]

    @property
    def runner_plugin_id(self) -> str:
        """返回承接派发的 runner 插件 ID。"""
        return self[5]

    @property
    def actor_user_id(self) -> int:
        """返回触发派发的最终用户 ID。"""
        return self[6]

    @property
    def bindings(self) -> tuple[RunnerGpuIndexBinding, ...]:
        """返回 GPU 索引绑定元组。"""
        return self[7]

    def to_event_payload(self) -> dict[str, object]:
        """每次重新验证信封并返回一个全新的 JSON 载荷。

        逐字段复验 dispatch_id 格式、信封与意图一致性、job_spec 是否被篡改，
        再重算 dispatch_id 比对，全部通过后才组装对外事件载荷。

        Returns:
            可直接发布给 Runner 的公开载荷字典。

        Raises:
            TypeError: 信封不是精确类型，或公开 DTO 重建失败。
            ValueError: shape 非法、字段不一致、job_spec 被篡改或 ID 不匹配。
        """

        if type(self) is not RunnerDispatchEnvelope:
            raise TypeError("envelope 必须是精确 RunnerDispatchEnvelope")
        raw = tuple(self)
        if len(raw) != _ENVELOPE_SIZE:
            raise ValueError("envelope tuple shape 无效")
        stored_dispatch_id = _strict_identity(
            raw[0],
            field_name="envelope dispatch_id",
            max_characters=64,
        )
        if fullmatch(r"[0-9a-f]{64}", stored_dispatch_id) is None:
            raise ValueError("envelope dispatch_id 无效")
        entry_id = _strict_identity(raw[1], field_name="envelope entry_id")
        entry_version = _strict_int(
            raw[2],
            field_name="envelope entry version",
            minimum=1,
            maximum=2**63 - 1,
        )
        job_id = _strict_identity(raw[3], field_name="envelope job_id", max_characters=64)
        runner_kind = _strict_identity(raw[4], field_name="envelope runner_kind", max_characters=32)
        runner_plugin_id = _strict_identity(
            raw[5],
            field_name="envelope runner_plugin_id",
        )
        actor_user_id = _strict_int(
            raw[6],
            field_name="envelope actor_user_id",
            minimum=1,
            maximum=_MAX_ACTOR_USER_ID,
        )
        intent = _rebuild_intent(raw[8])
        if (
            intent.entry_id != entry_id
            or intent.entry_version != entry_version
            or intent.job_id != job_id
            or intent.runner_kind != runner_kind
            or intent.runner_plugin_id != runner_plugin_id
        ):
            raise ValueError("envelope 字段与 intent 不一致")
        bindings = _rebuild_bindings(raw[7], intent=intent)
        plain_job = _thaw_json(raw[9], field_name="envelope job_spec")
        job = _job_from_payload(plain_job, expected_job_id=job_id)
        rebuilt_job = _strict_job_spec(
            job,
            expected_job_id=job_id,
            expected_project_id=intent.project_id,
            expected_runner_kind=runner_kind,
        )
        if rebuilt_job != raw[9]:
            raise ValueError("envelope job_spec 被篡改")
        current_dispatch_id = _dispatch_id(
            intent,
            bindings,
            actor_user_id,
            rebuilt_job,
        )
        if stored_dispatch_id != current_dispatch_id:
            raise ValueError("envelope dispatch_id 与完整派发载荷不一致")
        assignment = NodeGpuAssignment(
            node_uuid=intent.node_uuid,
            gpu_indices=tuple(binding.gpu_index for binding in bindings),
            rendezvous=None,
        )
        allocation = GpuAllocationForRunner(
            job_id=job_id,
            assignments=(assignment,),
        )
        if type(allocation) is not GpuAllocationForRunner:
            raise TypeError("envelope allocation 公开 DTO 无效")
        return {
            "dispatch_id": stored_dispatch_id,
            "queue_entry_id": entry_id,
            "queue_entry_version": entry_version,
            "job_id": job_id,
            "runner_kind": runner_kind,
            "runner_plugin_id": runner_plugin_id,
            "job_spec": plain_job,
            "allocation": {
                "job_id": allocation.job_id,
                "assignments": [{
                    "node_uuid": assignment.node_uuid,
                    "gpu_indices": list(assignment.gpu_indices),
                    "rendezvous": None,
                }],
            },
            "actor_context": {
                "user_id": actor_user_id,
                "is_superuser": False,
                "service_caller_plugin_id": CORE_PLUGIN_ID,
            },
        }


def build_single_entry_runner_envelope(
    intent: SingleEntryDispatchIntent,
    job_spec: JobSpecForRunner,
    bindings: tuple[RunnerGpuIndexBinding, ...],
    actor_user_id: int,
) -> RunnerDispatchEnvelope:
    """从准备 intent 和公开 Runner DTO 构造纯本地可重放信封。

    Args:
        intent: 已提交的派发意图。
        job_spec: Runner 可见的任务规格公开 DTO。
        bindings: 与意图分配项对齐的 GPU 索引绑定。
        actor_user_id: 触发派发的最终用户 ID。

    Returns:
        可重复生成新鲜公开载荷的冻结信封。

    Raises:
        TypeError: 入参类型不符。
        ValueError: 绑定与意图不匹配、job_spec 身份校验失败或冻结值不一致。
    """

    current_intent = _rebuild_intent(intent)
    current_bindings = _rebuild_bindings(bindings, intent=current_intent)
    actor = _strict_int(
        actor_user_id,
        field_name="actor_user_id",
        minimum=1,
        maximum=_MAX_ACTOR_USER_ID,
    )
    frozen_job = _strict_job_spec(
        job_spec,
        expected_job_id=current_intent.job_id,
        expected_project_id=current_intent.project_id,
        expected_runner_kind=current_intent.runner_kind,
    )
    return RunnerDispatchEnvelope(
        current_intent,
        current_bindings,
        actor,
        frozen_job,
    )


__all__ = (
    "RunnerDispatchEnvelope",
    "RunnerGpuIndexBinding",
    "build_single_entry_runner_envelope",
)
