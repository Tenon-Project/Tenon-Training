from uuid import uuid4

import pytest

from workspace_runtime_agent.renderer_lifecycle import RendererLifecycle, RendererLifecycleError


def uid():
    return str(uuid4())


def generation(state, renderer=None, number=1):
    if renderer is None:
        renderer={"renderer_id":uid(),"management_id":uid()}
        state.server_event({"event":"renderer_open",**renderer})
    g={**renderer,"generation":number,"extension_id":uid(),"session_id":uid()}
    state.server_event({"event":"generation_open",**g})
    state.server_event({"event":"generation_process",**g,"process_id":10+number,"process_started":100+number})
    return renderer,g


def event(state, name, payload):
    state.server_event({"event":name,**payload})


def terminal(state, renderer):
    state.server_event({"event":"renderer_terminal",**renderer,"modified_count":0,
                        "terminal":True,"working_copies_complete":True})


def test_terminal_dirty_or_missing_bound_final_proof_never_retires():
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
