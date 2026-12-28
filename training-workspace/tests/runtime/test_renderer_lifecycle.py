"""校验渲染器生命周期状态机：终态证据、世代重启与重连后证据失效的判定顺序。

验证只有绑定会话、终态干净且新世代已验证就绪时才允许退休旧世代；终态脏、
缺少绑定证明、编辑前快照或重连都会阻止退休，且世代进程身份必须唯一不可变。
"""

from uuid import uuid4

import pytest

from workspace_runtime_agent.renderer_lifecycle import RendererLifecycle, RendererLifecycleError


def uid():
    """生成一个新的随机标识字符串，用于区分渲染器、世代与会话。"""
    return str(uuid4())


def generation(state, renderer=None, number=1):
    """推进状态机开出一个新世代，依次投递 open、process 事件并返回渲染器与世代字典。"""
    if renderer is None:
        renderer={"renderer_id":uid(),"management_id":uid()}
        state.server_event({"event":"renderer_open",**renderer})
    g={**renderer,"generation":number,"extension_id":uid(),"session_id":uid()}
    state.server_event({"event":"generation_open",**g})
    state.server_event({"event":"generation_process",**g,"process_id":10+number,"process_started":100+number})
    return renderer,g


def event(state, name, payload):
    """向状态机投递一条以 name 为事件名的服务端事件。"""
    state.server_event({"event":name,**payload})


def terminal(state, renderer):
    """投递渲染器终态事件：无修改、终端已关闭且工作副本已完成。"""
    state.server_event({"event":"renderer_terminal",**renderer,"modified_count":0,
                        "terminal":True,"working_copies_complete":True})


def test_terminal_dirty_or_missing_bound_final_proof_never_retires():
    """验证终态脏或缺少绑定会话的最终干净证明时，旧世代永不被退休。"""
    s=RendererLifecycle()
    r,g=generation(s)
    assert not s.complete(set())
    s.bind_session(g)
    assert s.complete({g["session_id"]})
    event(s,"generation_fenced",g)
    terminal(s,r)
    assert s.retire_disconnected({g["session_id"]})==set()
    assert not s.complete({g["session_id"]})
    assert not s.confirmed_retirement


def test_generation_restart_requires_old_quiesced_final_clean_and_new_verified_ready():
    """验证世代重启需依次满足旧世代静默、最终干净与新世代就绪才可退休旧世代。"""
    s=RendererLifecycle()
    r,g=generation(s);s.bind_session(g)
    event(s,"generation_quiesced",g)
    s.session_final_clean(g["session_id"])
    event(s,"generation_fenced",g)
    _,g2=generation(s,r,2)
    old={g["session_id"]}
    assert s.retire_disconnected(old)==set()
    s.bind_session(g2)
    s.session_ready(g2["session_id"])
    assert s.retire_disconnected(old)==set()
    event(s,"generation_ready",g2)
    assert s.retire_disconnected(old)==old
    assert s.complete({g2["session_id"]})


def test_clean_snapshot_before_edit_fence_cannot_retire_prior_active_generation():
    """验证编辑围栏之前的干净快照不足以退休前一个仍在活跃的世代。"""
    s=RendererLifecycle()
    r,g=generation(s);s.bind_session(g)
    s.session_final_clean(g["session_id"])
    event(s,"generation_quiesced",g)
    event(s,"generation_fenced",g)
    _,g2=generation(s,r,2);s.bind_session(g2)
    s.session_ready(g2["session_id"]);event(s,"generation_ready",g2)
    assert s.retire_disconnected({g["session_id"]})==set()
    assert not s.complete({g["session_id"],g2["session_id"]})


def test_reconnect_invalidates_previous_final_proof_and_terminal_reopen_rejected():
    """验证会话重连使之前的最终干净证明失效，且终态后拒绝重开同一渲染器或新世代。"""
    s=RendererLifecycle()
    r,g=generation(s);s.bind_session(g)
    s.session_final_clean(g["session_id"])
    s.session_reconnected(g["session_id"])
    event(s,"generation_fenced",g);terminal(s,r)
    assert s.retire_disconnected({g["session_id"]})==set()
    with pytest.raises(RendererLifecycleError):
        s.bind_session(g)
    with pytest.raises(RendererLifecycleError):
        generation(s,r,2)


def test_generation_requires_one_immutable_server_process_identity():
    """验证世代必须恰好有一个服务端进程身份，缺失时不可绑定且二次投递被拒。"""
    s=RendererLifecycle()
    r={"renderer_id":uid(),"management_id":uid()}
    s.server_event({"event":"renderer_open",**r})
    g={**r,"generation":1,"extension_id":uid(),"session_id":uid()}
    s.server_event({"event":"generation_open",**g})
    with pytest.raises(RendererLifecycleError):
        s.bind_session(g)
    s.server_event({"event":"generation_process",**g,"process_id":31,"process_started":900})
    assert s.expected_process(g)==(31,900)
    with pytest.raises(RendererLifecycleError):
        s.server_event({"event":"generation_process",**g,"process_id":32,"process_started":901})
    s.bind_session(g)
