"""Unredacted reliable log bytes must never enter host failure diagnostics."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from loguru import logger

from src.apps.plugin.core import crash_dump
from src.apps.plugin.core.manager import PluginManager
from src.apps.plugin.core.sandbox import PluginSandbox
from src.apps.plugin.models import Plugin


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("runner", ["training-runner-venv", "training-runner-docker", "other-owner-1"])
@pytest.mark.parametrize("lane", ["direct", "sandbox_sync", "sandbox_async"])
def test_failed_output_frame_never_retains_raw_canary(tmp_path, monkeypatch, runner, lane):
    plugin_id = runner
    action = f"plugin:{plugin_id}:output_frame"
    node_uuid = "ad111111-1111-4111-8111-111111111111"
    job_id = "ad222222-2222-4222-8222-222222222222"
    handle = "dispatch-" + "4" * 64
    canary = "opaque-RawOutput-Canary-92c8c7c27bd31"
    encoded = base64.b64encode(canary.encode()).decode()
    overlap_canary = "Prior-RawOverlap-Canary-0f6c6a58bbed"
    overlap_encoded = base64.b64encode(overlap_canary.encode()).decode()
    payload = {"job_id": job_id, "request_id": handle, "phase": "launch",
               "seq": 7, "stream": "stdout", "stream_offset": 39,
               "bytes_b64": encoded, "overlap_b64": overlap_encoded}

    def reject(data):
        # Explicit canaries in exception value, cause, and locals. Redaction
        # must not depend on formatting, regex recognition, or dict key order.
        opaque_local = data["bytes_b64"]
        try:
            raise ValueError(overlap_canary + data["overlap_b64"])
        except ValueError as cause:
            raise RuntimeError(canary + opaque_local) from cause

    async def reject_async(data):
        return reject(data)

    handler = reject_async if lane == "sandbox_async" else reject
    sandbox_context = SimpleNamespace(
        sandbox_disabled=(lane == "direct"), permissions=[], plugin_dir=str(tmp_path),
    )
    action_definition = {"handler": handler, "direction": "node_to_panel", "protocol_version": 8}
    registry = SimpleNamespace(
        get_node_action=lambda name: action_definition if name == action else None,
        get_context=lambda name: sandbox_context,
    )
    manager = SimpleNamespace(_registry=registry, _sandbox=PluginSandbox())
    # The host now checks enabled state and stable registered action identity
    # before reaching the sensitive-output handler. Keep both checks real to the contract.
    monkeypatch.setattr(Plugin.objects, "filter", lambda **kwargs: SimpleNamespace(
        exists=lambda: kwargs == {"name": plugin_id, "status": "enabled"},
    ))
    monkeypatch.setattr(crash_dump, "_default_logs_dir", lambda: tmp_path)
    monkeypatch.setattr(crash_dump, "_collect_plugin_metadata", lambda plugin: ({"id": plugin}, ""))
    monkeypatch.setattr(crash_dump, "get_recent_plugin_logs", lambda *_args, **_kwargs: [encoded, overlap_encoded])
    crash_dump.reset_crash_dump_state()
    logs = []
    sink = logger.add(lambda message: logs.append(str(message)), level="WARNING", diagnose=False)
    try:
        response = asyncio.run(PluginManager.handle_plugin_action(
            manager, action, payload, authenticated_node_uuid=node_uuid,
        ))
    finally:
        logger.remove(sink)
    assert response["error_detail"]["dump_id"]
    files = list(tmp_path.rglob("*.json"))
    assert len(files) == 1
    dump_text = files[0].read_text()
    dump = json.loads(dump_text)
    assert dump["error"]["type"] == "RuntimeError"
    assert dump["error"]["message"] == crash_dump.SENSITIVE_OUTPUT_ERROR
    assert dump["error"]["cause_chain"] == []
    assert dump["traceback"] == {"formatted": "", "frames": []}
    assert dump["recent_logs"] == []
    assert dump["trigger"]["extra"] == {
        "action": action, "node_uuid": node_uuid, "job_id": job_id,
        "handle_id": handle, "seq": 7, "stream": "stdout",
    }
    artifacts = dump_text + json.dumps(response) + "\n".join(logs)
    for forbidden in (canary, encoded, overlap_canary, overlap_encoded):
        assert forbidden not in artifacts
    assert not crash_dump.in_sensitive_output_diagnostics()


def test_ordinary_diagnostic_remains_available(tmp_path, monkeypatch):
    crash_dump.reset_crash_dump_state()
    monkeypatch.setattr(crash_dump, "_collect_plugin_metadata", lambda plugin: ({"id": plugin}, ""))
    ordinary_marker = "ordinary diagnostic detail"
    try:
        raise RuntimeError(ordinary_marker)
    except RuntimeError as error:
        dump_id = crash_dump.capture_plugin_error_dump("training-runner-venv", error, logs_dir=tmp_path)
    assert dump_id
    dump = json.loads(next(tmp_path.rglob("*.json")).read_text())
    assert dump["error"]["message"] == ordinary_marker
    assert dump["traceback"]["frames"]
