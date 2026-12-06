#!/bin/sh
set -eu

repository_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
runtime_pythonpath="$repository_root/plugins/training-workspace/python"
image=${WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE:?WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE is required}
data_root=${WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT:?WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT is required}
workspace_id=${WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID:?WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID is required}
docker_executable=$(command -v docker || true)
probe_container="sm-r43-volume-$workspace_id"
probe_container_owned=0

case "$data_root" in
    /*) ;;
    *) printf 'WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT must be absolute\n' >&2; exit 64 ;;
esac

case "$workspace_id" in
    ????????-????-????-????-????????????) ;;
    *) printf 'WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID is invalid\n' >&2; exit 64 ;;
esac

case "$docker_executable" in
    /*/docker) ;;
    *) printf 'docker executable is unavailable\n' >&2; exit 69 ;;
esac

if [ -e "$data_root/state/$workspace_id" ]; then
    printf 'Workspace Runtime volume E2E state already exists\n' >&2
    exit 73
fi
if [ -n "$("$docker_executable" volume ls --quiet --filter "label=sm.workspace.id=$workspace_id")" ]; then
    printf 'Workspace Runtime volume E2E Docker volume already exists\n' >&2
    exit 73
fi
if "$docker_executable" container inspect "$probe_container" >/dev/null 2>&1; then
    printf 'Workspace Runtime volume E2E probe container already exists\n' >&2
    exit 73
fi

state_file=$(mktemp "${TMPDIR:-/tmp}/tenon-volume-e2e.XXXXXX")
cleanup() {
    if [ "$probe_container_owned" -eq 1 ]; then
        "$docker_executable" rm --force "$probe_container" >/dev/null 2>&1 || true
        probe_container_owned=0
    fi
    if [ -s "$state_file" ]; then
        PYTHONPATH="$runtime_pythonpath:$repository_root" \
        WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE="$image" \
        WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT="$data_root" \
        WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID="$workspace_id" \
        WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER="$docker_executable" \
        python3 - "$state_file" <<'PY' || true
import os
import shutil
import sys
from pathlib import Path

from workspace_runtime_agent.managed_volume_backend import (
    DockerNamedVolumeManager,
    PortableManagedVolumeBackend,
)
from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout

state = Path(sys.argv[1]).read_text(encoding="ascii").strip().split("\n")
if len(state) != 2:
    raise SystemExit(0)
workspace_id, volume_id = state
layout = ManagedVolumeLayout.from_data_root(
    Path(os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT"])
)
backend = PortableManagedVolumeBackend(
    layout=layout,
    docker_volume_manager=DockerNamedVolumeManager(
        docker_executable=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER"],
        scanner_image=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE"],
    ),
)
record = backend.read_record(workspace_id)
if record is not None and record.volume_id == volume_id:
    if record.state == "ready":
        backend.detach(workspace_id, writer_epoch=record.writer_epoch)
    backend.delete_volume(workspace_id, expected_volume_id=volume_id)
export_dir = layout.control_root / f"e2e-export-{workspace_id}"
recovery_root = layout.control_root / "recoveries"
recovery_dir = recovery_root / workspace_id
lock_root = recovery_root / ".locks"
lock_file = lock_root / f"{workspace_id}.lock"
for directory in (export_dir, recovery_dir):
    if directory.exists():
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError("owned E2E control directory is unsafe")
        shutil.rmtree(directory)
if lock_file.exists():
    if lock_file.is_symlink() or not lock_file.is_file():
        raise RuntimeError("owned E2E control lock is unsafe")
    lock_file.unlink()
for directory in (lock_root, recovery_root):
    try:
        directory.rmdir()
    except OSError:
        pass
PY
    fi
    rm -f "$state_file"
}
trap cleanup EXIT HUP INT TERM

PYTHONPATH="$runtime_pythonpath:$repository_root" \
WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE="$image" \
WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT="$data_root" \
WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID="$workspace_id" \
WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER="$docker_executable" \
python3 - "$state_file" <<'PY'
import os
import sys
from pathlib import Path

from workspace_runtime_agent.managed_volume_backend import (
    DockerNamedVolumeManager,
    PortableManagedVolumeBackend,
)
from workspace_runtime_agent.managed_volume_contracts import (
    ManagedVolumeGeometry,
    ManagedVolumeLayout,
)

layout = ManagedVolumeLayout.from_data_root(
    Path(os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT"])
)
backend = PortableManagedVolumeBackend(
    layout=layout,
    docker_volume_manager=DockerNamedVolumeManager(
        docker_executable=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER"],
        scanner_image=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE"],
    ),
)
workspace_id = os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID"]
attachment = backend.attach(
    geometry=ManagedVolumeGeometry(
        bytes_logical_limit=16 * 1024**2,
        inodes_logical_limit=128,
    ),
    workspace_id=workspace_id,
    uid=os.getuid(),
    gid=os.getgid(),
    writer_epoch=1,
)
backend.initialize_workspace(workspace_id, writer_epoch=1)
Path(sys.argv[1]).write_text(
    f"{workspace_id}\n{attachment.volume_id}\n", encoding="ascii"
)
print(attachment.docker_volume_name)
PY

volume_name=$(python3 - "$state_file" <<'PY'
import sys
from pathlib import Path
workspace_id, volume_id = Path(sys.argv[1]).read_text(encoding="ascii").splitlines()
print(f"sm-ws-volume-{volume_id}")
PY
)

test "$("$docker_executable" volume inspect "$volume_name" --format '{{.Driver}}')" = local
case "$("$docker_executable" volume inspect "$volume_name" --format '{{json .Options}}')" in
    '{}'|'null') ;;
    *) printf 'Workspace Runtime named volume uses non-default driver options\n' >&2; exit 1 ;;
esac

"$docker_executable" create --name "$probe_container" --network none \
    --mount "type=volume,src=$volume_name,dst=/workspace,volume-nocopy" \
    "$image" sh -ec 'test -d /workspace' >/dev/null
probe_container_owned=1
"$docker_executable" inspect "$probe_container" | \
    WORKSPACE_RUNTIME_VOLUME_E2E_VOLUME_NAME="$volume_name" python3 -c '
import json
import os
import sys

payload = json.load(sys.stdin)
if not isinstance(payload, list) or len(payload) != 1:
    raise SystemExit("named volume probe inspection differs")
container = payload[0]
mounts = [item for item in container.get("Mounts", []) if item.get("Destination") == "/workspace"]
if len(mounts) != 1 or mounts[0].get("Type") != "volume":
    raise SystemExit("Workspace root is not a named volume")
if mounts[0].get("Name") != os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_VOLUME_NAME"]:
    raise SystemExit("Workspace named volume identity differs")
binds = (container.get("HostConfig") or {}).get("Binds")
if binds not in (None, []):
    raise SystemExit("Workspace probe unexpectedly uses a host bind")
'
"$docker_executable" rm "$probe_container" >/dev/null
probe_container_owned=0
"$docker_executable" run --rm --network none \
    --mount "type=volume,src=$volume_name,dst=/workspace,readonly,volume-nocopy" \
    "$image" sh -ec '
        test -d /workspace/project
        test -d /workspace/home
        test -d /workspace/code-server/config
        test -d /workspace/code-server/user-data
        test -d /workspace/code-server/extensions
    '
"$docker_executable" run --rm --network none \
    --mount "type=volume,src=$volume_name,dst=/workspace,volume-nocopy" \
    "$image" python3 -c '
from pathlib import Path

roots = (
    Path("/workspace/project/.sm-r43-project"),
    Path("/workspace/home/.sm-r43-home"),
    Path("/workspace/code-server/user-data/.sm-r43-user-data"),
    Path("/workspace/home/.cache/terminal/.sm-r43-terminal"),
)
for root in roots:
    root.mkdir(parents=True, mode=0o700)
    (root / "payload.bin").write_bytes(b"Z" * (5 * 1024 * 1024))
for index in range(160):
    (roots[index % len(roots)] / f"inode-{index:04d}").write_bytes(b"x")
Path("/workspace/marker").write_text("named-volume-e2e", encoding="ascii")
'
"$docker_executable" run --rm --network none \
    --mount "type=volume,src=$volume_name,dst=/workspace,readonly,volume-nocopy" \
    "$image" sh -ec 'test "$(cat /workspace/marker)" = named-volume-e2e'

PYTHONPATH="$runtime_pythonpath:$repository_root" \
WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE="$image" \
WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT="$data_root" \
WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID="$workspace_id" \
WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER="$docker_executable" \
python3 - "$state_file" <<'PY'
import os
import sys
from pathlib import Path

import asyncio
import shutil
import subprocess
import uuid
from dataclasses import replace

from apps.core.runtime_control.volume_contracts import (
    parse_runtime_volume_command,
)
from workspace_runtime_agent.managed_volume_backend import (
    DockerNamedVolumeManager,
    PortableManagedVolumeBackend,
)
from workspace_runtime_agent.managed_volume_contracts import (
    ManagedVolumeGeometry,
    ManagedVolumeLayout,
)
from workspace_runtime_agent.volumes import WorkspaceVolumeController

state_file = Path(sys.argv[1])
workspace_id, _volume_id = state_file.read_text(encoding="ascii").splitlines()
layout = ManagedVolumeLayout.from_data_root(
    Path(os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT"])
)
backend = PortableManagedVolumeBackend(
    layout=layout,
    docker_volume_manager=DockerNamedVolumeManager(
        docker_executable=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER"],
        scanner_image=os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE"],
    ),
)
record = backend.read_record(workspace_id)
if record is None or record.state != "ready":
    raise SystemExit("named volume recovery writer is unavailable")
usage = backend.usage(workspace_id)
if (
    usage.logical_bytes_used <= record.bytes_logical_limit
    or usage.physical_bytes_used < 0
    or usage.inodes_used <= record.inodes_logical_limit
    or usage.generation != 1
    or backend.pending_usage(workspace_id) != usage
):
    raise SystemExit("named volume over-limit usage measurement differs")
if not backend.mark_usage_delivered(workspace_id, generation=usage.generation):
    raise SystemExit("named volume usage delivery acknowledgement differs")
if backend.pending_usage(workspace_id) is not None:
    raise SystemExit("named volume usage remained pending after acknowledgement")
backend.detach(workspace_id, writer_epoch=record.writer_epoch)

resized = backend.attach(
    geometry=ManagedVolumeGeometry(
        bytes_logical_limit=32 * 1024**2,
        inodes_logical_limit=512,
    ),
    workspace_id=workspace_id,
    uid=os.getuid(),
    gid=os.getgid(),
    writer_epoch=2,
)
resized_usage = backend.usage(workspace_id)
if (
    resized_usage.logical_bytes_used >= 32 * 1024**2
    or resized_usage.inodes_used >= 512
    or resized_usage.generation != 2
):
    raise SystemExit("named volume administrative resize did not clear over-limit state")
if not backend.mark_usage_delivered(
    workspace_id, generation=resized_usage.generation
):
    raise SystemExit("resized named volume usage acknowledgement differs")

resized_record = backend.read_record(workspace_id)
if resized_record is None or resized_record.writer_epoch != resized.writer_epoch:
    raise SystemExit("resized named volume writer is unavailable")
backend._write_record(replace(resized_record, state="attached"))
reconciled = backend.reconcile({})
recovered = backend.read_record(workspace_id)
if (
    reconciled.released_writer_workspace_ids != (workspace_id,)
    or recovered is None
    or recovered.state != "formatted"
    or recovered.writer_epoch != 0
):
    raise SystemExit("named volume writer drift did not reconcile")
backend.attach(
    geometry=recovered.geometry,
    workspace_id=workspace_id,
    uid=os.getuid(),
    gid=os.getgid(),
    writer_epoch=3,
)

record = backend.read_record(workspace_id)
if record is None or record.state != "ready":
    raise SystemExit("named volume reconciled writer is unavailable")
backend.detach(workspace_id, writer_epoch=record.writer_epoch)
snapshot = layout.control_root / f"e2e-export-{workspace_id}"
snapshot.mkdir(mode=0o700)
backend.export_to_directory(
    workspace_id,
    operation_id="123e4567-e89b-12d3-a456-426614174081",
    target=snapshot,
)
if (snapshot / "marker").read_text(encoding="utf-8") != "named-volume-e2e":
    raise SystemExit("named volume recovery export differs")
replacement = backend.replace_from_directory(
    workspace_id,
    operation_id="123e4567-e89b-12d3-a456-426614174082",
    source=snapshot,
)
shutil.rmtree(snapshot)
source_template_id = str(uuid.uuid5(uuid.NAMESPACE_URL, workspace_id + ":source"))
target_template_id = str(uuid.uuid5(uuid.NAMESPACE_URL, workspace_id + ":target"))
common = {
    "schema_version": 1,
    "request_id": str(uuid.uuid5(uuid.NAMESPACE_URL, workspace_id + ":request")),
    "owner_plugin_id": "owner-plugin",
    "placement_id": str(uuid.uuid5(uuid.NAMESPACE_URL, workspace_id + ":placement")),
    "placement_version": 1,
    "workspace_id": workspace_id,
    "volume_ref": f"workspace-volume://{workspace_id}",
    "source_template_id": source_template_id,
    "target_template_id": target_template_id,
    "idempotency_key": "named-volume-recovery-e2e-0001",
}
controller = WorkspaceVolumeController(
    layout=layout,
    managed_backend=backend,
    maximum_recovery_bytes=32 * 1024**2,
)

async def exercise_recovery():
    recovery = await controller.create_recovery_point(
        parse_runtime_volume_command(
            {
                **common,
                "source_image_digest": "sha256:" + "a" * 64,
                "source_extension_digest": "sha256:" + "b" * 64,
                "source_config_schema_version": 1,
                "source_volume_schema_version": 1,
                "target_config_schema_version": 2,
                "target_volume_schema_version": 3,
            },
            operation="recovery.create",
        )
    )
    migration = await controller.migrate_volume(
        parse_runtime_volume_command(
            {
                **common,
                "recovery_ref": recovery["recovery_ref"],
                "source_config_schema_version": 1,
                "source_volume_schema_version": 1,
                "target_config_schema_version": 2,
                "target_volume_schema_version": 3,
            },
            operation="migrate",
        )
    )
    if migration["healthcheck_passed"] is not True:
        raise SystemExit("named volume migration healthcheck differs")
    migrated = backend.read_record(workspace_id)
    if migrated is None:
        raise SystemExit("named volume migration record is unavailable")
    subprocess.run(
        (
            os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_DOCKER"], "run", "--rm",
            "--network=none", "--mount",
            f"type=volume,src={backend._docker_volume_manager.name(migrated)},dst=/workspace,volume-nocopy",
            os.environ["WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE"], "sh", "-ec",
            "printf corrupt > /workspace/marker",
        ),
        check=True,
        stdin=subprocess.DEVNULL,
    )
    restored = await controller.restore_recovery_point(
        parse_runtime_volume_command(
            {
                **common,
                "recovery_ref": recovery["recovery_ref"],
                "reason": "migration_failed",
            },
            operation="recovery.restore",
        )
    )
    if restored["restored"] is not True:
        raise SystemExit("named volume recovery restore differs")
    deleted = await controller.delete_recovery_point(
        parse_runtime_volume_command(
            {**common, "recovery_ref": recovery["recovery_ref"]},
            operation="recovery.delete",
        )
    )
    if deleted["deleted"] is not True:
        raise SystemExit("named volume recovery deletion differs")

asyncio.run(exercise_recovery())
replacement = backend.read_record(workspace_id)
if replacement is None:
    raise SystemExit("named volume recovery final record is unavailable")
state_file.write_text(
    f"{workspace_id}\n{replacement.volume_id}\n", encoding="ascii"
)
PY

volume_name=$(python3 - "$state_file" <<'PY'
import sys
from pathlib import Path
workspace_id, volume_id = Path(sys.argv[1]).read_text(encoding="ascii").splitlines()
print(f"sm-ws-volume-{volume_id}")
PY
)

"$docker_executable" run --rm --network none \
    --mount "type=volume,src=$volume_name,dst=/workspace,readonly,volume-nocopy" \
    "$image" sh -ec 'test "$(cat /workspace/marker)" = named-volume-e2e'

owned_volume_name=$volume_name
cleanup
trap - EXIT HUP INT TERM

if "$docker_executable" volume inspect "$owned_volume_name" >/dev/null 2>&1; then
    printf 'Workspace Runtime volume E2E owned volume remains after cleanup\n' >&2
    exit 1
fi
if [ -e "$data_root/state/$workspace_id" ]; then
    printf 'Workspace Runtime volume E2E state remains after cleanup\n' >&2
    exit 1
fi
if [ -n "$("$docker_executable" volume ls --quiet --filter "label=sm.workspace.id=$workspace_id")" ]; then
    printf 'Workspace Runtime volume E2E labelled volume remains after cleanup\n' >&2
    exit 1
fi
if [ -n "$("$docker_executable" ps --all --quiet --filter "label=sm.workspace.id=$workspace_id")" ]; then
    printf 'Workspace Runtime volume E2E labelled container remains after cleanup\n' >&2
    exit 1
fi
for owned_control_path in \
    "$data_root/control/e2e-export-$workspace_id" \
    "$data_root/control/recoveries/$workspace_id" \
    "$data_root/control/recoveries/.locks/$workspace_id.lock"
do
    if [ -e "$owned_control_path" ]; then
        printf 'Workspace Runtime volume E2E control artifact remains after cleanup\n' >&2
        exit 1
    fi
done

printf '{"cleanup_verified":true,"default_local_named_volume":true,"host_bind_absent":true,"hard_quota_claimed":false,"logical_over_limit_write_observed":true,"reconcile_repaired_writer_drift":true,"recovery_replacement_verified":true,"status":"passed","workspace_id":"%s"}\n' "$workspace_id"
