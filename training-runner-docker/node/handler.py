"""Signed Docker runner log-only Node adapter; does not access Docker or files."""
from __future__ import annotations
import re
from collections.abc import Mapping
from uuid import UUID
from utils.plugin_manager import NodePluginBase

def _identity(payload, extra=()):
    if not isinstance(payload, Mapping) or set(payload) != {"job_id", "request_id", *extra}:
        raise ValueError("invalid Docker log action payload")
    job, handle = payload["job_id"], payload["request_id"]
    if not isinstance(job, str) or str(UUID(job)) != job:
        raise ValueError("invalid job identity")
    if not isinstance(handle, str) or not re.fullmatch(r"dispatch-[0-9a-f]{64}", handle):
        raise ValueError("invalid dispatch identity")
    return job, handle

class TrainingRunnerDockerNodePlugin(NodePluginBase):
    async def handle_follow(self, payload):
        job, handle = _identity(payload, ("project_id", "container_id", "output_envelope_key"))
        key=payload["output_envelope_key"]
        if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{64}",key):
            raise ValueError("invalid host output envelope public key")
        # Authenticated host binds this public key before invoking the
        # isolated worker; never pass it to a worker-selected channel.
        project, container = payload["project_id"], payload["container_id"]
        if not isinstance(project, str) or str(UUID(project)) != project:
            raise ValueError("invalid project identity")
        if not isinstance(container, str) or not re.fullmatch("[0-9a-f]{64}", container):
            raise ValueError("invalid full container identity")
        return await self.runtime.start_docker_log_follow(
            job, handle, container, {"project_id": project}, "output_frame")

    async def handle_output_ack(self, payload):
        if not isinstance(payload, Mapping) or set(payload) != {"request_id","job_id","handle_id","through_seq"}:
            raise ValueError("invalid Docker ACK payload")
        seq = payload["through_seq"]
        job, handle = _identity({"job_id":payload["job_id"],"request_id":payload["handle_id"]})
        if payload["request_id"] != f"{handle}-ack-{seq}":
            raise ValueError("invalid scoped Docker ACK request")
        if type(seq) is not int or not 0 <= seq <= 2**53 - 1:
            raise ValueError("invalid acknowledged frame sequence")
        return await self.runtime.ack_docker_log_output(job, handle, seq)

    async def handle_follow_status(self, payload):
        job, handle = _identity(payload)
        return await self.runtime.docker_log_follow_status(job, handle)

    async def handle_follow_stop(self, payload):
        job, handle = _identity(payload)
        return await self.runtime.stop_docker_log_follow(job, handle)

    async def handle_collect_manifest(self,payload):
        raise ValueError("signed artifact collection is host-only")

    async def handle_collect_chunk(self,payload):
        raise ValueError("signed artifact collection is host-only")

    async def handle_collect_release(self,payload):
        raise ValueError("signed artifact collection is host-only")

    async def handle_stage_input_begin(self,payload):
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_chunk(self,payload):
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_finish(self,payload):
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_abort(self,payload):
        raise ValueError("signed guarded artifact input abort is host-only")

    async def handle_launch_probe(self,payload):
        raise ValueError("signed formal Docker launch probe is host-only")
