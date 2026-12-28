"""分布式（Gang）任务执行登记：成员派发、网络预检与终态回执。"""
from hashlib import sha256
from re import fullmatch
from time import time
from uuid import UUID

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, UpdateRecord
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_context

from ..exceptions import Conflict, Forbidden, NotFound, ValidationError
from ..repositories.job_queries import JobQueryRepository


MODEL = "TrainingGangExecution"
RUNNER = "training-runner-docker"
ACTIVE_STATES = frozenset({"allocating", "dispatching", "running"})


def _uuid(value):
    """校验规范 UUID 文本并原样返回。"""
    if type(value) is not str or str(UUID(value)) != value:
        raise ValidationError("分布式任务标识无效")
    return value


def _root_handle(gang_id):
    """由 gang ID 派生根派发 handle。"""
    digest = sha256(f"training-scheduler:gang:{gang_id}".encode("ascii")).hexdigest()
    return f"dispatch-{digest}"


def _matches_job(record, job):
    """判断成员记录与作业派发的身份、runner 与节点约束是否匹配。"""
    return (
        job is not None and str(job.id) == str(record.fields["job_id"])
        and job.runner_kind == "docker" and job.runner_exec_handle == record.fields["root_handle"]
        and str(record.fields["node_uuid"]) in job.node_constraint_json.get("node_uuids", ())
    )


def ensure_members(payload):
    """登记分布式成员并签发 Runner 派发/网络委托凭证。

    仅训练调度器核心进程可调用。成员集合必须与作业的节点约束完全
    一致，派发标识唯一；登记幂等，重放时校验字段一致。

    Args:
        payload: 含 ``job_id``、``gang_id`` 与 ``members``（node_uuid +
            dispatch_id 列表，2-8 个）的字典。

    Returns:
        各成员派发委托引用与网络预检委托引用。

    Raises:
        Forbidden: 调用方不是训练调度器。
        ValidationError: 字段、UUID 或派发标识非法。
        Conflict: 成员与任务派发不匹配或重放冲突。
    """
    from ..dtos import is_core_process_caller
    if not is_core_process_caller(get_caller_plugin_id()):
        raise Forbidden("只有训练调度器可登记分布式成员")
    if type(payload) is not dict or set(payload) != {"job_id", "gang_id", "members"}:
        raise ValidationError("分布式成员请求字段无效")
    job_id, gang_id = _uuid(payload["job_id"]), _uuid(payload["gang_id"])
    items = payload["members"]
    if type(items) is not list or not 2 <= len(items) <= 8:
        raise ValidationError("分布式节点数无效")
    members = {}
    for member in items:
        if type(member) is not dict or set(member) != {"node_uuid", "dispatch_id"}:
            raise ValidationError("分布式成员字段无效")
        node_id, dispatch_id = _uuid(member["node_uuid"]), member["dispatch_id"]
        if node_id in members or type(dispatch_id) is not str or not fullmatch("[0-9a-f]{64}", dispatch_id):
            raise ValidationError("分布式成员身份无效")
        members[node_id] = dispatch_id
    if len(set(members.values())) != len(members):
        raise ValidationError("分布式成员派发标识重复")

    data = get_context().data
    job = JobQueryRepository(data).get(job_id)
    root_handle = _root_handle(gang_id)
    if (
        job is None or job.runner_kind != "docker" or job.runner_exec_handle != root_handle
        or job.state not in ACTIVE_STATES or job.submitted_by_user_id <= 0
        or set(members) != set(job.node_constraint_json.get("node_uuids", ()))
    ):
        raise Conflict("分布式成员与任务派发不匹配")

    with data.transaction() as transaction:
        repository = transaction.repository(MODEL)
        for node_id, dispatch_id in sorted(members.items()):
            values = {
                "job_id": job_id, "gang_id": gang_id, "root_handle": root_handle,
                "node_uuid": node_id, "handle": f"dispatch-{dispatch_id}",
            }
            row = repository.create(CreateRecord(values), idempotency_key=f"{gang_id}:{node_id}")
            if any(str(row.fields[key]) != value for key, value in values.items()):
                raise Conflict("分布式成员重放发生冲突")

    from .. import _require_plugin
    from ..dtos import CORE_PLUGIN_ID
    plugin = _require_plugin()
    # 委托凭证以宿主校验用的加载插件身份（training-core）签发：registry 的
    # 委托验证将 caller 与实际发起 call_plugin_api_delegated 的插件 ID 比对，
    # 调度器并入 core 后该身份即 training-core。
    references = {
        dispatch_id: plugin.host_issue_invocation_delegation(
            caller_plugin_id=CORE_PLUGIN_ID, target_plugin_id=RUNNER, api_name="training.runner.dispatch.v3",
            final_user_id=job.submitted_by_user_id, project_ids=(str(job.project_id),),
            purpose=f"training-dispatch:{dispatch_id}", expires_at=int(time()) + 300,
        ).reference
        for dispatch_id in members.values()
    }
    network_lease = plugin.host_issue_invocation_delegation(
        caller_plugin_id=CORE_PLUGIN_ID, target_plugin_id=RUNNER, api_name="training.runner.gang.network.prepare",
        final_user_id=job.submitted_by_user_id, project_ids=(str(job.project_id),),
        purpose=f"training-network:{gang_id}", expires_at=int(time()) + 300,
    )
    return {
        "members": references, "network": network_lease.reference,
        "network_previously_ready": bool((_read_network_report(data, job) or {}).get("ever_ready")),
    }


def _member(repository, job_id, handle):
    """按作业与 handle 查找成员记录。"""
    page = repository.list(DataQuery(
        filters=(DataFilter("job_id", "eq", job_id), DataFilter("handle", "eq", handle)),
        page_size=1,
    ))
    return page.records[0] if page.records else None


def _job_members(data, job):
    """读取作业的全部成员记录并过滤匹配当前派发的行。"""
    result = data.repository(MODEL).list(DataQuery(
        filters=(DataFilter("job_id", "eq", str(job.id)),), page_size=500,
    ))
    return tuple(row for row in result.records if _matches_job(row, job))


def network_members(*, job_id, gang_id):
    """供 Docker Runner 读取分布式网络预检的节点范围。

    调用方必须是该作业的提交用户，且作业处于活跃状态并绑定当前
    gang 根 handle；成员节点集合必须与派发计划一致。

    Args:
        job_id: 作业 UUID。
        gang_id: gang UUID。

    Returns:
        排序后的节点 UUID 列表。

    Raises:
        Forbidden: 调用方不是 Docker Runner 或身份校验失败。
        Conflict: 网络范围未登记。
    """
    if get_caller_plugin_id() != RUNNER:
        raise Forbidden("只有 Docker Runner 可读取分布式网络范围")
    data = get_context().data
    job = JobQueryRepository(data).get(_uuid(job_id))
    if (job is None or job.submitted_by_user_id != get_actor_user_id(default=None)
            or job.state not in ACTIVE_STATES or job.runner_exec_handle != _root_handle(_uuid(gang_id))):
        raise Forbidden("分布式网络预检身份无效")
    members = _job_members(data, job)
    nodes = sorted(str(row.fields["node_uuid"]) for row in members)
    if tuple(nodes) != tuple(sorted(job.node_constraint_json.get("node_uuids", ()))):
        raise Conflict("分布式网络范围未登记")
    return nodes


def record_network(*, job_id, gang_id, report):
    """记录分布式网络预检结果并持久化到 leader 成员行。

    仅训练调度器核心进程可调用。校验链路方向完整、数值合法后写入；
    ``ever_ready`` 与 ``cleanup_owner`` 跨轮次累积保留。

    Args:
        job_id: 作业 UUID。
        gang_id: gang UUID。
        report: 含 ``ready``、``links``、``port``、``owner_node`` 的预检结果。

    Raises:
        Forbidden: 调用方不是训练调度器。
        ValidationError: 预检结果字段、链路或所有者非法。
        Conflict: 预检结果与当前任务不匹配。
    """
    from ..dtos import is_core_process_caller
    if not is_core_process_caller(get_caller_plugin_id()):
        raise Forbidden("只有训练调度器可记录分布式网络结果")
    if (type(report) is not dict or set(report) != {"ready", "links", "port", "owner_node"}
            or type(report["ready"]) is not bool):
        raise ValidationError("分布式网络结果无效")
    if type(report["port"]) is not int or not 1 <= report["port"] <= 65535:
        raise ValidationError("分布式网络探测端口无效")
    data = get_context().data
    job = JobQueryRepository(data).get(_uuid(job_id))
    if job is None or job.runner_exec_handle != _root_handle(_uuid(gang_id)) or job.state not in ACTIVE_STATES:
        raise Conflict("分布式网络结果与当前任务不匹配")
    members = _job_members(data, job)
    nodes = {str(row.fields["node_uuid"]) for row in members}
    if _uuid(report["owner_node"]) not in nodes:
        raise ValidationError("分布式网络所有者超出任务范围")
    expected = {(source, target) for source in nodes for target in nodes if source != target}
    links = report["links"]
    if len(nodes) < 2 or type(links) is not list or len(links) > len(expected):
        raise ValidationError("分布式链路数量无效")
    pairs = set()
    for link in links:
        if type(link) is not dict or set(link) != {"source", "target", "connect_us", "throughput_kbps"}:
            raise ValidationError("分布式链路结果字段无效")
        pair = (_uuid(link["source"]), _uuid(link["target"]))
        if pair not in expected or pair in pairs or any(
            type(link[key]) is not int or link[key] <= 0
            for key in ("connect_us", "throughput_kbps")
        ):
            raise ValidationError("分布式链路结果无效")
        pairs.add(pair)
    if report["ready"] and pairs != expected:
        raise ValidationError("分布式网络预检缺少方向")
    leader = min(members, key=lambda row: str(row.fields["node_uuid"]))
    previous = leader.fields["network_report_json"]
    stored = {
        **report, "checked_at_ms": int(time() * 1000),
        "ever_ready": bool(report["ready"] or previous.get("ever_ready")),
        "cleanup_owner": report["owner_node"] if report["ready"] else
                         (previous.get("cleanup_owner") or report["owner_node"]),
    }
    data.repository(MODEL).update(
        leader.key, UpdateRecord({"network_report_json": stored}), expected_version=leader.version,
    )


def _read_network_report(data, job):
    """读取作业成员中已持久化的最新网络报告。"""
    return next((row.fields["network_report_json"] for row in _job_members(data, job)
                 if row.fields["network_report_json"]), None)


def job_network_report(data, job):
    """投影作业网络报告的对外摘要字段。"""
    report = _read_network_report(data, job)
    return {key: report[key] for key in ("ready", "links", "port", "checked_at_ms")} if report else None


def register(data, job, *, handle, resource_id, node_uuid):
    """登记成员容器资源绑定并置为 running。

    Args:
        data: 数据客户端。
        job: 作业记录。
        handle: 成员派发 handle。
        resource_id: Runner 侧容器资源标识。
        node_uuid: 执行节点 UUID。

    Returns:
        含 ``runner_resource_id`` 的回执字典。

    Raises:
        NotFound: 成员不存在。
        Conflict: 回执与派发计划不匹配或容器绑定冲突。
    """
    with data.transaction() as transaction:
        repository = transaction.repository(MODEL)
        row = _member(repository, str(job.id), handle)
        if row is None:
            raise NotFound("分布式成员不存在")
        if not _matches_job(row, job) or job.state not in ACTIVE_STATES or str(row.fields["node_uuid"]) != node_uuid:
            raise Conflict("分布式执行回执与派发计划不匹配")
        if row.fields["state"] == "terminal":
            raise Conflict("分布式成员已结束")
        registered = row.fields["resource_id"]
        if registered and registered != resource_id:
            raise Conflict("分布式成员容器绑定冲突")
        if not registered:
            repository.update(row.key, UpdateRecord({
                "resource_id": resource_id, "state": "running", "started_at_ms": int(time() * 1000),
            }), expected_version=row.version)
    return {"runner_resource_id": resource_id}


def _payload(row, job):
    """把成员记录投影为 Runner 侧载荷；与作业不匹配时返回 None。"""
    fields = row.fields
    if not _matches_job(row, job):
        return None
    return {
        "job_id": str(job.id), "project_id": str(job.project_id),
        "exec_handle_id": fields["handle"], "resource_id": fields["resource_id"],
        "node_uuid": str(fields["node_uuid"]), "gang_id": str(fields["gang_id"]),
        "runner_kind": "docker", "runner_plugin_id": RUNNER,
        "started_at_ms": fields["started_at_ms"],
        "actor_context": {"user_id": job.submitted_by_user_id, "service_caller_plugin_id": RUNNER},
    }


def get(data, *, job_id, handle):
    """按作业与 handle 读取成员详情，附网络清理负责节点。"""
    row = _member(data.repository(MODEL), job_id, handle)
    job = JobQueryRepository(data).get(job_id)
    result = _payload(row, job) if row else None
    if result is None:
        return None
    return {
        **result, "state": row.fields["state"],
        "network_owner_node": (_read_network_report(data, job) or {}).get("cleanup_owner")
                              or min(job.node_constraint_json["node_uuids"]),
    }


def list_active(data, *, page, page_size):
    """分页列出处于 running 的成员及其载荷。"""
    result = data.repository(MODEL).list(DataQuery(
        filters=(DataFilter("state", "eq", "running"),),
        ordering=(DataSort("id"),), page=page, page_size=page_size,
    ))
    jobs = JobQueryRepository(data).get_many(tuple(str(row.fields["job_id"]) for row in result.records))
    items = [item for row in result.records if (item := _payload(row, jobs.get(str(row.fields["job_id"]))))]
    return {
        "items": items, "total": result.total,
        "next_page": page + 1 if page * page_size < result.total else None,
    }


def mark_terminal(data, *, job_id, handle, resource_id):
    """把成员标记为 terminal；仅 Docker Runner 且资源标识匹配时生效。"""
    if get_caller_plugin_id() != RUNNER:
        raise Forbidden("只有 Docker Runner 可结束分布式成员")
    repository = data.repository(MODEL)
    row = _member(repository, job_id, handle)
    if row is None or not resource_id or row.fields["resource_id"] != resource_id:
        raise Conflict("分布式成员终态身份无效")
    if row.fields["state"] != "terminal":
        repository.update(row.key, UpdateRecord({"state": "terminal"}), expected_version=row.version)
