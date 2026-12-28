"""签名的 Docker runner 仅日志 Node 适配器：不访问 Docker 或文件。"""
from __future__ import annotations
import re
from collections.abc import Mapping
from uuid import UUID
from utils.plugin_manager import NodePluginBase

def _identity(payload, extra=()):
    """校验日志 action 载荷的字段集合与 job/dispatch 身份。"""
    if not isinstance(payload, Mapping) or set(payload) != {"job_id", "request_id", *extra}:
        raise ValueError("invalid Docker log action payload")
    job, handle = payload["job_id"], payload["request_id"]
    if not isinstance(job, str) or str(UUID(job)) != job:
        raise ValueError("invalid job identity")
    if not isinstance(handle, str) or not re.fullmatch(r"dispatch-[0-9a-f]{64}", handle):
        raise ValueError("invalid dispatch identity")
    return job, handle

class TrainingRunnerDockerNodePlugin(NodePluginBase):
    """Docker 训练日志 Node 侧插件：只转发已签名的日志采集控制请求。"""

    async def handle_follow(self, payload):
        """启动容器日志跟随：校验宿主信封公钥与项目/容器完整身份后转发。"""
        job, handle = _identity(payload, ("project_id", "container_id", "output_envelope_key"))
        key=payload["output_envelope_key"]
        if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{64}",key):
            raise ValueError("invalid host output envelope public key")
        # 已认证的宿主在调用隔离 worker 前绑定该公钥；绝不把它传给
        # worker 自选的通道。
        project, container = payload["project_id"], payload["container_id"]
        if not isinstance(project, str) or str(UUID(project)) != project:
            raise ValueError("invalid project identity")
        if not isinstance(container, str) or not re.fullmatch("[0-9a-f]{64}", container):
            raise ValueError("invalid full container identity")
        return await self.runtime.start_docker_log_follow(
            job, handle, container, {"project_id": project}, "output_frame")

    async def handle_output_ack(self, payload):
        """处理日志帧 ACK：校验作用域请求 ID 与序号边界后转发确认。"""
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
        """查询日志跟随状态并转发到 Node 运行时。"""
        job, handle = _identity(payload)
        return await self.runtime.docker_log_follow_status(job, handle)

    async def handle_follow_stop(self, payload):
        """停止日志跟随并转发到 Node 运行时。"""
        job, handle = _identity(payload)
        return await self.runtime.stop_docker_log_follow(job, handle)

    async def handle_collect_manifest(self,payload):
        """制品清单收集为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed artifact collection is host-only")

    async def handle_collect_chunk(self,payload):
        """制品分块收集为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed artifact collection is host-only")

    async def handle_collect_release(self,payload):
        """制品释放为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed artifact collection is host-only")

    async def handle_stage_input_begin(self,payload):
        """guarded 输入暂存 begin 为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_chunk(self,payload):
        """guarded 输入暂存 chunk 为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_finish(self,payload):
        """guarded 输入暂存 finish 为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed guarded artifact input is host-only")

    async def handle_stage_input_abort(self,payload):
        """guarded 输入暂存 abort 为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed guarded artifact input abort is host-only")

    async def handle_launch_probe(self,payload):
        """正式 Docker 启动探测为宿主专用能力，节点侧一律拒绝。"""
        raise ValueError("signed formal Docker launch probe is host-only")
