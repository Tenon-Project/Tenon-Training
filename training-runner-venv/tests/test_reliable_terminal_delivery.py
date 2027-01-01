"""可靠终态排空不得毁掉一次成功的训练输出。"""
from dataclasses import replace

from backend.services import monitor


def test_long_reliable_terminal_drain_recovery(monkeypatch):
    """ACK 长时间追不上时只发心跳，存储故障恢复后按原时间戳干净提交。"""
    clock = [100000.0]
    ack = [0]
    partial = [False]
    seal_failure = [False]
    events = []
    saved = []
    final = 4342
    def probe(*_):
        """按当前 ACK 进度返回探测结果与日志完整性判断。"""
        return {"result": {"status": "completed", "exit_code": 0,
                "finished_at": 99990, "reliable_output": True, "output_final_seq": final,
                "output_ack_seq": ack[0], "output_capture_incomplete": partial[0],
                "logs_incomplete": partial[0] or ack[0] < final}}
    def seal(end, incomplete, acknowledged):
        """封口输出，可按开关模拟存储不可用。"""
        if seal_failure[0]:
            raise ConnectionError("storage unavailable")
        return {"sealed": True, "final_sequence": end, "ack_global_seq": acknowledged,
                "terminal_ack_sequence": acknowledged, "capture_incomplete": incomplete}
    monkeypatch.setattr(monitor.time, "time", lambda: clock[0])
    ctx = monitor.MonitorContext("job", "handle", "node", "pid", 99_000_000,
                                 last_state="running", reliable_output=True)
    deps = monitor.MonitorDeps(probe, lambda *_: {},
             lambda name, payload: events.append((name,payload)), lambda _:None,
             lambda _:None, lambda:[], lambda *args:saved.append(args),
             clock=lambda:clock[0], seal_reliable_output=seal)
    for start in range(0, final, 8):
        ack[0] = start
        clock[0] += 5
        out = monitor.poll_once(ctx, deps)
        assert out["reliable_output_ack_pending"] and not out["terminal_committed"]
        assert not out["reliable_output_stalled"]
        # 调度器 worker 会重建同一份持久化投递上下文。
        ctx = replace(ctx)
    assert not saved and all(name=="runner.exec.heartbeat" and "resource" not in payload
                             for name,payload in events)
    seal_failure[0] = True
    clock[0] += 61
    assert monitor.poll_once(ctx,deps)["reliable_output_stalled"]
    assert not saved
    seal_failure[0] = False
    ack[0] = final
    clock[0] += 5
    outcome = monitor.poll_once(ctx,deps)
    assert outcome["terminal_committed"] and not outcome["logs_incomplete"]
    assert saved == [("completed",0,99990)]
    terminal=[payload for name,payload in events if name=="runner.exec.state_changed"]
    assert len(terminal)==1 and terminal[0]["finished_at"]==99990


def test_explicit_capture_failure_preserves_successful_process_for_artifacts(monkeypatch):
    """采集显式不完整时仍提交成功终态，但标记 failure_type 供产物判断。"""
    events=[]
    ctx=monitor.MonitorContext("job","handle","node","pid",1000,last_state="running",reliable_output=True)
    deps=monitor.MonitorDeps(lambda *_:{"status":"completed","exit_code":0,
          "reliable_output":True,"output_final_seq":2,"output_ack_seq":2,
          "output_capture_incomplete":True,"logs_incomplete":True},lambda *_:{},
          lambda name,payload:events.append((name,payload)),lambda _:None,lambda _:None,lambda:[],
          lambda *_:None,clock=lambda:0,
          seal_reliable_output=lambda final,partial,ack:{"sealed":True,"final_sequence":final,
          "ack_global_seq":ack,"terminal_ack_sequence":ack,"capture_incomplete":partial})
    out=monitor.poll_once(ctx,deps)
    assert out["terminal_committed"] and out["logs_incomplete"]
    assert events[0][1]["state"]=="completed" and events[0][1]["failure_type"]=="logs_incomplete"


def test_unconfirmed_or_changed_final_never_authorizes_cleanup(monkeypatch):
    """封口未给出证明或 final 序号变动时一律不授权清理。"""
    now=[1000.]
    monkeypatch.setattr(monitor.time,"time",lambda:now[0])
    final=[5]
    proof=[False]
    events=[]
    ctx=monitor.MonitorContext("job","handle","node","pid",1000,last_state="running",reliable_output=True)
    deps=monitor.MonitorDeps(lambda *_:{"status":"completed","exit_code":0,
          "reliable_output":True,"output_final_seq":final[0],"output_ack_seq":final[0],
          "output_capture_incomplete":False,"logs_incomplete":False},lambda *_:{},
          lambda name,payload:events.append((name,payload)),lambda _:None,lambda _:None,lambda:[],
          lambda *_:None,clock=lambda:0,
          seal_reliable_output=lambda end,partial,ack:{"sealed":True,"final_sequence":end,
          "ack_global_seq":ack,"terminal_ack_sequence":ack,"capture_incomplete":partial} if proof[0] else {})
    assert not monitor.poll_once(ctx,deps)["terminal_committed"]
    proof[0]=True; final[0]+=1; now[0]+=61
    assert monitor.poll_once(ctx,deps)["reliable_output_stalled"]
    assert events==[]
    final[0]-=1; now[0]+=5
    assert monitor.poll_once(ctx,deps)["terminal_committed"]

def test_node_restart_after_credible_exit_uses_core_late_ack_receipt(monkeypatch):
    """节点重启丢失进程后，凭已记录的终态回执与 Core 迟到 ACK 完成提交。"""
    now=[1000.]
    monkeypatch.setattr(monitor.time,"time",lambda:now[0])
    restart=[False]
    core_ack=[3]
    events=[]
    def probe(*_):
        """重启后返回 lost，否则返回带 ACK 进度的完成态。"""
        if restart[0]:
            return {"status":"lost"}
        return {"status":"completed","exit_code":0,"finished_at":990,
                "reliable_output":True,"output_final_seq":5,"output_ack_seq":3,
                "output_capture_incomplete":False,"logs_incomplete":True}
    ctx=monitor.MonitorContext("job","handle","node","pid",1000,last_state="running",reliable_output=True)
    deps=monitor.MonitorDeps(probe,lambda *_:{},lambda name,payload:events.append((name,payload)),
        lambda _:None,lambda _:None,lambda:[],lambda *_:None,clock=lambda:0,
        seal_reliable_output=lambda end,partial,ack:{"sealed":True,"final_sequence":end,
          "ack_global_seq":core_ack[0],"terminal_ack_sequence":core_ack[0],"capture_incomplete":partial})
    assert not monitor.poll_once(ctx,deps)["terminal_committed"]
    assert ctx.reliable_terminal_receipt["finished_at"]==990
    ctx=replace(ctx)
    restart[0]=True; now[0]+=120
    assert monitor.poll_once(ctx,deps)["reliable_output_stalled"]
    core_ack[0]=5
    assert monitor.poll_once(ctx,deps)["terminal_committed"]
    assert events[0][1]["state"]=="completed" and events[0][1]["finished_at"]==990

def test_real_monitor_tick_retains_artifacts_until_verified_ack(in_memory_cache, monkeypatch):
    """真实监控轮询在 ACK 追平前保留产物，追平后才入队输出采集。"""
    from backend import event_handlers
    from backend.services import state_cache
    from test_event_handlers import _StubPlugin
    plugin=_StubPlugin()
    handle="dispatch-"+"a"*64
    now=[100000.]
    ack=[3]
    out={}
    monkeypatch.setattr(monitor.time,"time",lambda:now[0])
    event_handlers._persist_secret_redactions(plugin,handle,())
    state_cache.save_exec_state(handle,{"handle_id":handle,"job_id":"job","node_uuid":"node",
        "process_id":"pid:123","started_at_ms":99_000_000,"last_known_state":"running",
        "actor_context":{"user_id":1},"reliable_output":True,"collect_artifacts":True})
    state_cache.add_active_exec(handle)
    def dispatch(actor,node,action,payload):
        """记录探测动作载荷并返回固定操作标识。"""
        out.update(payload)
        return {"request_id":"operation"}
    def completed(actor,operation):
        """返回按当前 ACK 进度构造的探测结果。"""
        return {"status":"completed","result":{"ok":True,"plugin_id":plugin.plugin_id,
                "action":"plugin:training-runner-venv:probe","request_id":out["request_id"],
                "result":{"ok":True,"pid":123,"status":"completed","exit_code":0,"finished_at":99990,
                "reliable_output":True,"output_final_seq":4342,"output_ack_seq":ack[0],
                "output_capture_incomplete":False,"logs_incomplete":ack[0]!=4342}}}
    def api(_target,name,*args,**kwargs):
        """封口调用校验执行句柄归属，其余 API 不处理。"""
        if name=="training.logs.seal_output":
            assert kwargs["exec_handle_id"]==handle
            return {"sealed":True,"final_sequence":4342,"ack_global_seq":ack[0],
                "terminal_ack_sequence":ack[0],"capture_incomplete":False}
        return None
    plugin.host_dispatch_node_action=dispatch
    plugin.host_get_node_operation_result=completed
    plugin.call_plugin_api=api
    for tick in range(3):
        now[0]+=70
        ack[0]+=1
        stats=event_handlers.monitor_tick_handler(plugin,{})
        assert stats["polled"]==1 and stats["terminated"]==0
        assert not plugin.enqueued_tasks
        cached=state_cache.load_exec_state(handle)
        assert cached["reliable_terminal_ack_seq"]==ack[0] and cached["collect_artifacts"]
    # 追平被保护的精确游标之后，才允许入队输出采集。
    ack[0]=4342
    now[0]+=5
    assert event_handlers.monitor_tick_handler(plugin,{})["terminated"]==1
    assert len(plugin.enqueued_tasks)==1
    assert plugin.enqueued_tasks[0]["payload"]["exec_handle_id"]==handle
    assert state_cache.load_exec_state(handle)["last_known_state"]=="completed"
    assert state_cache.load_exec_state(handle)["collect_artifacts"]
    terminal=[payload for name,payload in plugin.published if name=="runner.exec.state_changed"]
    assert len(terminal)==1 and terminal[0]["finished_at"]==99990

def test_exact_quiescence_proof_forwarded_without_trusting_wrong_binding(monkeypatch):
    """静默证明的绑定字段必须完全匹配才转发，错绑定的证明不被信任。"""
    now=[1000.]
    monkeypatch.setattr(monitor.time,"time",lambda:now[0])
    handle="dispatch-"+"a"*64
    signed={"status":"completed","pid":123,"exit_code":0,"finished_at":990,
            "reliable_output":True,"output_final_seq":4,"output_ack_seq":2,
            "output_capture_incomplete":False,"logs_incomplete":True,"workload_quiescent":True}
    q={"version":1,"workload_id":"job","exec_handle_id":handle,"attempt_id":handle,"generation":7,
       "pid":123,"finished_at":990,"status":"completed","exit_code":0,"output_final_seq":4,
       "output_capture_incomplete":False}
    signed["quiescence_receipt"]={**q,"attempt_id":"wrong"}
    seen=[]
    def seal(end,partial,ack,*,terminal_process=None):
        """记录转发给封口接口的终态进程载荷。"""
        seen.append(terminal_process)
        return {"sealed":True,"final_sequence":end,"ack_global_seq":ack,
                "terminal_ack_sequence":ack,"capture_incomplete":partial}
    ctx=monitor.MonitorContext("job",handle,"node","pid:123",1000,last_state="running",reliable_output=True)
    deps=monitor.MonitorDeps(lambda *_:signed,lambda *_:{},lambda *_:None,lambda _:None,
        lambda _:None,lambda:[],lambda *_:None,clock=lambda:0,seal_reliable_output=seal)
    assert not monitor.poll_once(ctx,deps)["terminal_committed"] and not seen
    signed["quiescence_receipt"]=q
    assert not monitor.poll_once(ctx,deps)["terminal_committed"]
    assert seen[0]["quiescence_receipt"]==q and seen[0]["finished_at"]==990

def test_verified_success_and_failed_exit_stay_distinct_from_partial_capture(monkeypatch):
    monkeypatch.setattr(monitor.time, "time", lambda: 1000.)
    handle = "dispatch-" + "b" * 64
    for status, code, expected, error in [
            ("completed", 0, "completed", None), ("failed", 0, "failed", "process_exit"),
            ("failed", 7, "failed", "process_exit")]:
        fields = dict(pid=123, finished_at=990, status=status, exit_code=code,
                      output_final_seq=4, output_capture_incomplete=True)
        q = dict(version=1, workload_id="job", exec_handle_id=handle, attempt_id=handle,
                 generation=7, **fields)
        signed = dict(reliable_output=True, output_ack_seq=4, logs_incomplete=True,
                      workload_quiescent=True, quiescence_receipt=q, **fields)
        events = []
        ctx = monitor.MonitorContext("job", handle, "node", "pid:123", 1000,
                                     last_state="running", reliable_output=True)
        def seal(end, partial, ack, *, terminal_process=None):
            assert terminal_process["quiescence_receipt"] == q
            return dict(sealed=True, final_sequence=end, ack_global_seq=ack,
                        terminal_ack_sequence=ack, capture_incomplete=partial)
        deps = monitor.MonitorDeps(lambda *_: signed, lambda *_: {},
             lambda name, payload: events.append((name, payload)), lambda _: None,
             lambda _: None, lambda: [], lambda *_: None, clock=lambda: 0,
             seal_reliable_output=seal)
        assert monitor.poll_once(ctx, deps)["terminal_committed"]
        event, = [v for n, v in events if n == "runner.exec.state_changed"]
        assert event["state"] == expected and event["logs_incomplete"] is True
        assert event.get("failure_type") == error
