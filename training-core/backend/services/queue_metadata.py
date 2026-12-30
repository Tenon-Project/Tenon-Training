from dataclasses import dataclass
import re

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort

from ..exceptions import Conflict, ValidationError
from ..repositories.job_queries import JobQueryRepository
from ..uuid_identifiers import canonical_uuid_text as canonical
from .reliable_exit import exit_from_attempt


@dataclass(frozen=True)
class QueueJob:
    id: str
    project_id: str
    state: str
    runner_exec_handle: str
    assigned_node_uuids: tuple


def _rows(data, model, field, values, select, *filters):
    if not values:
        return
    repository = data.repository(model)
    page = 1
    while True:
        result = repository.list(DataQuery(
            filters=(DataFilter(field, "in", tuple(values)), *filters),
            ordering=(DataSort("id"),), page=page, page_size=100, select=select,
        ))
        yield from result.records
        if page * result.page_size >= result.total:
            break
        page += 1


def queue_metadata(data, actor, job_states):
    if type(job_states) is not dict or not 1 <= len(job_states) <= 100:
        raise ValidationError("队列批次无效")
    repository = JobQueryRepository(data)
    projects = None if actor.is_superuser else {
        canonical(str(pid)) for pid in repository.member_project_ids(actor.user_id)
    }
    requested = {canonical(key): key for key in job_states}
    rows = repository.selected_jobs(tuple(job_states), (
        "project_id", "experiment_id", "name", "entrypoint", "gpu_request_json", "state",
        "started_at", "assigned_node_uuids_json", "assigned_gpu_alloc_ids_json",
        "runner_kind", "runner_exec_handle",
    ))
    jobs = {canonical(str(row.key.id)): row.fields for row in rows
            if projects is None or canonical(str(row.fields["project_id"])) in projects}
    names = {canonical(str(r.key.id)): r.fields["name"] for r in _rows(
        data, "Project", "id", {str(j["project_id"]) for j in jobs.values()}, ("name",))}
    experiments = {(canonical(str(r.key.id)), canonical(str(r.fields["project_id"]))): r.fields["name"]
                   for r in _rows(data, "Experiment", "id",
                                  {str(j["experiment_id"]) for j in jobs.values() if j["experiment_id"]},
                                  ("project_id", "name"))}
    output = {}
    cpu, gpu, running = set(), {}, {}
    for key, job in jobs.items():
        pid = canonical(str(job["project_id"]))
        eid = canonical(str(job["experiment_id"])) if job["experiment_id"] else ""
        if pid not in names or (eid and (eid, pid) not in experiments):
            continue
        state = job["state"]
        request = job["gpu_request_json"] or {}
        handle = job["runner_exec_handle"] or ""
        nodes = tuple(job["assigned_node_uuids_json"] or ())
        phase = state
        if state in {"allocating", "queued"}:
            if job_states[requested[key]] == "waiting":
                phase = "queued"
            else:
                phase = "scheduling"
                if request.get("kind") == "cpu" or request.get("vendor") == "cpu":
                    if handle and nodes:
                        phase = "initializing"
                    else:
                        cpu.add(key)
                else:
                    gpu[key] = {canonical(str(v)) for v in job["assigned_gpu_alloc_ids_json"] or ()}
        elif state in {"running", "dispatching"}:
            phase = "running" if state == "running" and job["started_at"] else "initializing"
            if job["runner_kind"] == "venv" and len(nodes) == 1 and re.fullmatch(r"dispatch-[a-f0-9]{64}", handle):
                running[key] = QueueJob(key, pid, state, handle, nodes)
        output[key] = dict(id=key, project_id=pid, project_name=names[pid], experiment_id=eid,
                           experiment_name=experiments.get((eid, pid)), name=job["name"],
                           entrypoint=job["entrypoint"], gpu_request_json=request, execution_phase=phase)

    for row in _rows(data, "NodeComputeReservation", "job_id", cpu, ("job_id",), DataFilter("active", "eq", True)):
        output[canonical(str(row.fields["job_id"]))]["execution_phase"] = "initializing"
    for row in _rows(data, "GpuAllocation", "job_id", gpu, ("job_id",),
                     DataFilter("state", "in", ("reserved", "active"))):
        key = canonical(str(row.fields["job_id"]))
        if not gpu[key] or canonical(str(row.key.id)) in gpu[key]:
            output[key]["execution_phase"] = "initializing"
    attempts = {}
    for row in _rows(data, "TrainingJobAttempt", "job_id", running,
                     ("job_id", "project_id", "runner_exec_handle", "attempt_no", "state", "artifact_delivery_json"),
                     DataFilter("runner_kind", "eq", "venv")):
        fields = row.fields
        key = canonical(str(fields["job_id"]))
        current = running[key]
        if (current.project_id == canonical(str(fields["project_id"]))
                and current.runner_exec_handle == fields["runner_exec_handle"]
                and (key not in attempts or attempts[key].fields["attempt_no"] < fields["attempt_no"])):
            attempts[key] = row
    for key, attempt in attempts.items():
        try:
            proof = exit_from_attempt(running[key], attempt)
            if proof is not None:
                output[key].update(execution_phase="finalizing", compute_released=proof["released"] is True)
        except (Conflict, KeyError):
            output.pop(key, None)
    return {requested[key]: value for key, value in output.items()}
