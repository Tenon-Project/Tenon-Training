"""Exercise the independently packaged Runtime Agent/Gateway import boundaries."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _standalone_layout(root: Path, *, agent: bool) -> None:
    plugin = Path(__file__).resolve().parents[2]
    repo = plugin.parents[3]
    python = plugin / "python"
    for name in ("workspace_runtime_contracts.py", "workspace_runtime_pki.py"):
        _copy(python / name, root / name)
    if agent:
        _copy(python / "workspace_git_ssh.py", root / "workspace_git_ssh.py")
    package = "workspace_runtime_agent" if agent else "workspace_runtime_gateway"
    shutil.copytree(
        python / package, root / package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if agent:
        # Agent's supported legacy transport subset—not the Gateway image's
        # implementation modules. A new Gateway-only import must fail here.
        for name in ("__init__.py", "security.py", "control.py", "tunnel.py"):
            _copy(python / "workspace_runtime_gateway" / name, root / "workspace_runtime_gateway" / name)
    for name in (
        "src/__init__.py", "src/apps/__init__.py", "src/apps/core/__init__.py",
        "src/apps/core/runtime_control/__init__.py",
        "src/apps/core/runtime_control/contracts.py",
        "src/apps/core/runtime_control/reconcile_contracts.py",
        "src/apps/core/runtime_control/volume_contracts.py",
        "src/apps/core/runtime_control/gateway_tickets.py",
    ):
        _copy(repo / name, root / name)


def _run(root: Path, script: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; sys.path.insert(0, sys.argv.pop(1));\n" + script,
         str(root), *args],
        check=True, capture_output=True, text=True, timeout=30, cwd=root,
    )
    return result.stdout


def test_independent_agent_gateway_import_layouts_and_compatible_wire(tmp_path):
    agent = tmp_path / "agent"
    gateway = tmp_path / "gateway"
    _standalone_layout(agent, agent=True)
    _standalone_layout(gateway, agent=False)

    request = {
        "host_id": "123e4567-e89b-12d3-a456-426614174004",
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174005",
        "request_id": "123e4567-e89b-12d3-a456-426614174006",
        "image_digest": "sha256:" + "a" * 64,
        "architecture": "x86_64",
    }
    response = _run(agent, """
import importlib.util
import json
from pathlib import Path
import workspace_runtime_agent.main as agent_main
import workspace_runtime_agent.tunnel as agent_tunnel
import workspace_runtime_contracts as shared
assert Path(agent_main.__file__).is_relative_to(Path.cwd())
assert Path(shared.__file__).is_relative_to(Path.cwd())
assert agent_tunnel.RuntimeImagePrepareRequest is shared.RuntimeImagePrepareRequest
assert importlib.util.find_spec("workspace_runtime_gateway.image_preparation") is None
request = shared.RuntimeImagePrepareRequest.parse_wire(json.loads(sys.argv[1]))
print(json.dumps(request.result_wire(state="ready", error_code=None)))
""", json.dumps({"schema_version": 1, "type": "image_prepare", **request}))
    wire_result = json.loads(response)

    verified = _run(gateway, """
import importlib.util
import json
from pathlib import Path
import workspace_runtime_gateway.main as gateway_main
import workspace_runtime_gateway.image_preparation as gateway_contract
import workspace_runtime_contracts as shared
assert Path(gateway_main.__file__).is_relative_to(Path.cwd())
assert Path(shared.__file__).is_relative_to(Path.cwd())
assert importlib.util.find_spec("workspace_runtime_agent") is None
assert gateway_contract.RuntimeImagePrepareRequest is shared.RuntimeImagePrepareRequest
request = gateway_contract.RuntimeImagePrepareRequest.parse(json.loads(sys.argv[1]))
result = json.loads(sys.argv[2])
assert request.parse_result(result)["state"] == "ready"
try:
    request.parse_result({**result, "architecture": "arm64"})
except ValueError:
    pass
else:
    raise AssertionError("A mismatched result must not be accepted")
print("verified")
""", json.dumps(request), json.dumps(wire_result))
    assert verified.strip() == "verified"


def test_panel_start_contract_legacy_and_opt_in_survive_both_packaged_parsers(tmp_path):
    # This uses the actual neutral host DTO, not a handcrafted Workspace
    # request. Incremental image builds must additionally run this same wire
    # contract against their installed /opt/workspace-runtime source copies.
    import hashlib

    from src.apps.core.runtime_control.contracts import parse_runtime_spec
    from src.apps.core.runtime_control.tests.test_runtime_contracts import (
        REQUEST_ID, lease_payload, runtime_spec_payload,
    )

    spec = parse_runtime_spec(runtime_spec_payload(secret_files=[])).to_dict()
    legacy = {
        "request_id": REQUEST_ID,
        "idempotency_key": "packaged-start-wire-0001",
        "lease": lease_payload(),
        "spec": spec,
        "spec_sha256": hashlib.sha256(json.dumps(
            spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
    }
    for role in ("agent", "gateway"):
        root = tmp_path / role
        _standalone_layout(root, agent=role == "agent")
        verified = _run(root, """
import hashlib
import json
from pathlib import Path
from src.apps.core.runtime_control import contracts
from workspace_runtime_contracts import parse_runtime_start_command
assert Path(contracts.__file__).is_relative_to(Path.cwd())
assert hashlib.sha256(Path(contracts.__file__).read_bytes()).hexdigest() == sys.argv[2]
legacy = json.loads(sys.argv[1])
for payload, expected in (
    (legacy, False),
    ({**legacy, "require_cached_image": True}, True),
    ({**legacy, "require_cached_image": False}, False),
):
    host = contracts.parse_runtime_start_command(payload)
    assert host.require_cached_image is expected
    gateway = parse_runtime_start_command(payload)
    assert gateway.require_cached_image is expected
    transported = gateway.to_dict()
    assert ("require_cached_image" in transported) is expected
    agent = parse_runtime_start_command(json.loads(json.dumps(transported)))
    assert agent.require_cached_image is expected
    assert agent.spec.workspace_id == gateway.spec.workspace_id
    assert agent.lease.lease_id == gateway.lease.lease_id
print("verified")
""", json.dumps(legacy), hashlib.sha256(Path(
            __import__("src.apps.core.runtime_control.contracts", fromlist=["contracts"]).__file__
        ).read_bytes()).hexdigest())
        assert verified.strip() == "verified"
