"""Opt-in disposable local Docker execution, no network or production objects."""

import base64
import hashlib
import io
import json
import os
import zipfile
from dataclasses import asdict
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sys
from src.tests.plugin_modules import REPOSITORY_ROOT

NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.plugins import docker_guarded_artifact as adapter
from node_agent.plugins.docker_log_follow import DockerLogBinding
from node_agent.plugins.guarded_artifact_collect import EXPANSION_PROTOCOL


@pytest.mark.skipif(os.getenv("TENON_RUN_DOCKER_ARTIFACT_INTEGRATION") != "1", reason="requires disposable local Docker")
def test_real_exited_docker_container_collects_multiple_files_and_zip(tmp_path, monkeypatch):
    import docker
    client=docker.from_env()
    image=os.getenv("TENON_ARTIFACT_TEST_IMAGE", "ubuntu:24.04")
    client.images.get(image)  # no image pull
    root=tmp_path.resolve()/"workloads"
    job,project,node,attempt=map(str,(uuid4(),uuid4(),uuid4(),uuid4()))
    handle="dispatch-"+hashlib.sha256(job.encode()).hexdigest()
    output=root/job/"outputs"
    output.mkdir(parents=True,mode=0o777)
    host=tmp_path.resolve()/"host";host.mkdir(mode=0o700)
    monkeypatch.setattr(adapter,"_managed_workspace_root",lambda:root)
    runtime=SimpleNamespace(_plugin_id=adapter.OWNER,_host_state_dir=host,_output_node_uuid=lambda:node,
        _config_getter=lambda:{"safe":{"docker_manager":True}},_safe_enabled=lambda key,default: key=="docker_manager",
        _require=lambda permission: None if permission=="runtime.docker.artifacts" else pytest.fail(permission),
        _require_capability=lambda cap: None if cap=="docker.artifacts.collect" else pytest.fail(cap))
    labels={"sm.training.job_id":job,"sm.training.project_id":project,"sm.training.plugin":adapter.OWNER,
            "sm.training.exec_handle_id":handle}
    container=None
    try:
        container=client.containers.run(image,["/bin/sh","-ec",
            "cd /workspace/outputs; mkdir -p results/nested; printf one > run_1.pt; printf two > run_2.pt; "
            "printf metric > results/nested/metrics.csv; printf hidden > results/skip.txt"], detach=True,
            volumes={str(output):{"bind":"/workspace/outputs","mode":"rw"}}, labels=labels,
            network_disabled=True,mem_limit="128m",pids_limit=32,nano_cpus=500000000,
            cap_drop=["ALL"],security_opt=["no-new-privileges:true"],read_only=True,tty=False,auto_remove=False)
        assert container.wait(timeout=60)["StatusCode"]==0
        container.reload()
        binding=DockerLogBinding(job,project,node,handle,container.id,container.attrs["State"]["StartedAt"])
        private=host/"docker_log_follow";private.mkdir(mode=0o700)
        directory=private/hashlib.sha256((job+"\0"+handle).encode()).hexdigest();directory.mkdir(mode=0o700)
        binding_path=directory/"binding.json"
        binding_path.write_text(json.dumps(asdict(binding)));binding_path.chmod(0o600)
        probe=adapter.collect_manifest(runtime,{"request_id":"probe","expansion_probe":EXPANSION_PROTOCOL})
        assert probe=={"expansion":EXPANSION_PROTOCOL,"supported":True}
        from node_agent.plugins import guarded_artifact_collect
        with monkeypatch.context() as unavailable:
            unavailable.setattr(guarded_artifact_collect,"supports_expansion",lambda:False)
            probe=adapter.collect_manifest(runtime,{"request_id":"platform-probe","expansion_probe":EXPANSION_PROTOCOL})
            assert probe=={"expansion":EXPANSION_PROTOCOL,"supported":False,"reason":"platform_unsupported"}
        common={"request_id":"manifest","job_id":job,"project_id":project,"handle_id":handle,"container_id":container.id,
                "artifact_attempt_id":attempt,"transfer_id":uuid4().hex}
        rules=[{"index":0,"mode":"files","path":".","pattern":"run_*.pt","pattern_kind":"glob","max_size_bytes":4096},
               {"index":1,"mode":"directory","path":"results","pattern":r".*\.csv","pattern_kind":"regex","max_size_bytes":4096}]
        man=adapter.collect_manifest(runtime,{**common,"files":rules})
        rows=man["files"]
        assert [(r["path"],r["status"]) for r in rows]==[("run_1.pt","ready"),("run_2.pt","ready"),("results","ready")]
        assert rows[2]["member_count"]==1
        chunks=[]
        for row in rows:
            chunk=adapter.collect_chunk(runtime,{**common,"request_id":"chunk","index":row["index"],"offset":0,
               "length":row["size_bytes"],"artifact_envelope_key":"a"*64})
            content=base64.b64decode(chunk["body_b64"])
            assert hashlib.sha256(content).hexdigest()==row["sha256"]
            chunks.append(content)
        assert chunks[:2]==[b"one",b"two"]
        with zipfile.ZipFile(io.BytesIO(chunks[2])) as archive:
            assert archive.namelist()==["nested/metrics.csv"]
            assert archive.read("nested/metrics.csv")==b"metric"
    finally:
        if container is not None:
            container.remove(force=True)
