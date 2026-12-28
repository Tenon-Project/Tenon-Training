"""小作用域 Docker 日志控制命令客户端：只做控制确认，绝不读取节点日志。"""
from __future__ import annotations
import time

def follow_request(execution,action):
    """构造日志采集控制 action 的请求载荷（follow 需附项目与容器身份）。"""
    payload={"request_id": execution["handle_id"],"job_id":execution["job_id"]}
    if action=="follow":
        payload.update(project_id=execution["project_id"],container_id=execution["container_id"])
    return payload

DEFAULT_COMMAND_TIMEOUT_SECONDS = 15.0
RUNNING_FOLLOW_TIMEOUT_SECONDS = 2.5

def command(dispatch,get_result,execution,action,*,clock=time.monotonic,sleep=time.sleep,timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS):
    """执行一次 Docker 日志采集控制 action 并等待确认回执。

    派发 follow/follow_status/follow_stop 之一；pending/running 状态在
    超时预算内轮询结果，随后在有限层内解包，要求回执携带采集状态、
    released 或 accepted 证据。

    Args:
        dispatch: 节点签名 action 派发回调 (actor, node_uuid, action, payload)。
        get_result: 节点操作结果轮询回调 (actor, request_id)。
        execution: 执行状态字典（含 handle_id/job_id/node_uuid 等）。
        action: 控制动作，follow/follow_status/follow_stop 之一。
        clock: 单调时钟函数。
        sleep: 轮询间隔休眠函数。
        timeout_seconds: 总超时秒数。

    Returns:
        通过校验的控制回执字典。

    Raises:
        ValueError: action 或超时参数非法时。
        RuntimeError: 确认不可得、控制失败或回执缺失时。
    """
    if action not in ("follow","follow_status","follow_stop"):
        raise ValueError("unsupported Docker follow control")
    if type(timeout_seconds) not in (int, float) or timeout_seconds <= 0:
        raise ValueError("invalid Docker follow control timeout")
    actor=dict(execution.get("actor_context") or {})
    result=dispatch(actor,execution["node_uuid"],f"plugin:training-runner-docker:{action}",follow_request(execution,action))
    deadline=clock()+timeout_seconds
    while isinstance(result,dict) and result.get("status") in ("pending","running"):
        request=result.get("request_id")
        if not isinstance(request,str) or not request or clock()>=deadline:
            raise RuntimeError("Docker log control acknowledgement unavailable")
        sleep(0.2)
        polled=get_result(actor,request)
        if not isinstance(polled,dict):
            raise RuntimeError("invalid Docker action result")
        result={**polled,"request_id":request}
    for _ in range(4):
        if not isinstance(result,dict) or result.get("status")=="failed" or result.get("success") is False:
            raise RuntimeError("Docker log control failed")
        if {"capture_status","receipt"}<=set(result) or "released" in result or "accepted" in result:
            return result
        result=result.get("data",result.get("result"))
    raise RuntimeError("missing Docker log control result")

def receipt_state(result):
    """解析回执中的可靠输出凭证，返回 (已排空, 采集不完整)。

    校验 capture_closed/ack_seq/final_seq/logs_incomplete 的类型与
    序号边界（-1 <= ack <= final <= 2^53-1）。

    Args:
        result: 控制回执字典。

    Returns:
        (采集已关闭且 ACK 追平 final, 日志不完整) 二元组。

    Raises:
        RuntimeError: 凭证缺失或序号非法时。
    """
    receipt=result.get("receipt")
    if not isinstance(receipt,dict):
        return False,False
    closed,ack,final,incomplete=(receipt.get(k) for k in ("capture_closed","ack_seq","final_seq","logs_incomplete"))
    if type(closed) is not bool or type(ack) is not int or type(final) is not int or type(incomplete) is not bool:
        raise RuntimeError("invalid reliable output receipt")
    if not -1<=ack<=final<=2**53-1:
        raise RuntimeError("invalid reliable output acknowledgement")
    return closed and ack==final,incomplete

def capture_state(result):
    """从回执解出 (采集已关闭, 已排空, 采集不完整) 三元组。"""
    ready,incomplete=receipt_state(result)
    receipt=result.get("receipt") or {}
    return receipt.get("capture_closed") is True,ready,incomplete

def seal_capture(plugin,execution,result):
    """向 training-core 提交采集封章并核验封章回执。

    要求采集已关闭且携带不可变完整性结论，随后调用
    training.logs.seal_output，并核对 final_sequence、
    capture_incomplete、ack_global_seq 与 terminal_ack_sequence 的
    边界一致性。

    Args:
        plugin: 插件服务对象。
        execution: 执行状态字典。
        result: 含 receipt 的控制回执。

    Returns:
        Core 封章回执字典。

    Raises:
        RuntimeError: 采集未关闭、完整性结论缺失或封章回执非法时。
    """
    closed,_,_=capture_state(result)
    if not closed:
        raise RuntimeError("cannot seal open Docker capture")
    receipt=result["receipt"]
    if type(receipt.get("capture_incomplete")) is not bool:
        raise RuntimeError("missing immutable capture integrity result")
    sealed=plugin.call_plugin_api("training-core","training.logs.seal_output",
        execution["job_id"],exec_handle_id=execution["handle_id"],node_uuid=execution["node_uuid"],
        final_sequence=receipt["final_seq"],capture_incomplete=receipt["capture_incomplete"],
        ack_sequence=receipt["ack_seq"])
    if (not isinstance(sealed,dict) or sealed.get("sealed") is not True
            or type(sealed.get("final_sequence")) is not int
            or sealed["final_sequence"]!=receipt["final_seq"]
            or type(sealed.get("capture_incomplete")) is not bool
            or receipt["capture_incomplete"] and not sealed["capture_incomplete"]
            or type(sealed.get("ack_global_seq")) is not int
            or not -1<=sealed["ack_global_seq"]<=receipt["final_seq"]
            or type(sealed.get("terminal_ack_sequence")) is not int
            or not receipt["ack_seq"]<=sealed["terminal_ack_sequence"]<=sealed["ack_global_seq"]):
        raise RuntimeError("invalid Core seal receipt")
    return sealed
