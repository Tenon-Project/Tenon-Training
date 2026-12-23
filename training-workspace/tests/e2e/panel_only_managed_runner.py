"""Host-side orchestration of already-started, private Panel-only fixture containers.

No Docker socket enters the Panel/Worker. Docker execution is constrained to
containers carrying the exact test-scope label and internal test network.
All application calls are genuine HTTP over the Panel's private loopback.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from managed_builder_acceptance import accept_managed_builder


def run(stage: Path, scope: str, panel: str, worker: str, job_id: str,
        digest: str, repository: str, recipe_hash: str):
    stage = stage.resolve()
    if not (stage.parent == Path("/mnt/Application_Pool/tenon") and stage.name.startswith(".ws-env-panel-only-")
            and (stage/"db/panel.sqlite3").is_file() and scope.startswith("ws-env-panel-only-")):
        raise RuntimeError("refusing unrelated or non-fixture stage")
    network = scope + "-net"
    permitted = {panel, worker}

    for name in permitted:
        facts = json.loads(subprocess.check_output(["docker", "inspect", name], text=True))[0]
        cfg = facts["Config"]
        if cfg["Labels"].get("tenon.e2e.scope") != scope or set(facts["NetworkSettings"]["Networks"]) != {network}:
            raise RuntimeError("test container scope/network mismatch")
        mounts = {m["Destination"]: m for m in facts["Mounts"]}
        if ("/var/run/docker.sock" in mounts or "/run/docker.sock" in mounts or facts["HostConfig"]["Privileged"]
                or Path(mounts["/runtime-db"]["Source"]) != stage/"db"
                or Path(mounts["/app/data"]["Source"]) != stage/"data"):
            raise RuntimeError("test container mounts/socket isolation mismatch")
        if not facts["State"]["Running"]:
            raise RuntimeError("test container not running")
    net = json.loads(subprocess.check_output(["docker", "network", "inspect", network], text=True))[0]
    if not net["Internal"] or net["Labels"].get("tenon.e2e.scope") != scope:
        raise RuntimeError("refusing non-internal/non-fixture network")

    def docker(*args, timeout=120, **_ignored):
        if len(args)<2 or args[0] != "exec" or args[1] not in permitted:
            raise RuntimeError("runner only permits exec into the isolated Panel/Worker")
        result = subprocess.run(["docker", *args], check=False, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            # Command args can contain frozen script source; never print them.
            raise RuntimeError(f"isolated exec failed ({result.returncode}): {result.stderr[-4000:]}")
        return result.stdout.strip()

    auth_token = (stage/"data/panel-only-token").read_text().strip()
    if len(auth_token.split(".")) != 3:
        raise RuntimeError("isolated fixture JWT absent")
    authorization = {"Authorization": "Bearer " + auth_token}
    transport = """
import http.client,json,sys
req=json.load(sys.stdin)
connection=http.client.HTTPConnection('127.0.0.1',8000,timeout=20)
try:
    body=None if req['body'] is None else json.dumps(req['body']).encode()
    headers={'Host':'127.0.0.1:8000','Accept':'application/json',**req['headers']}
    if body is not None: headers['Content-Type']='application/json'
    connection.request(req['method'],req['path'],body,headers)
    resp=connection.getresponse(); raw=resp.read(2*1024*1024)
    try: data=json.loads(raw) if raw else {}
    except Exception: data={'message':'non-JSON HTTP response'}
    print(json.dumps([resp.status,data,dict(resp.getheaders())]))
finally: connection.close()
"""

    def public_json(port, path, *, host, scheme, method="GET", body=None, headers=None):
        if type(path) is not str or not path.startswith("/api/") or "//" in path:
            raise ValueError("isolated API path required")
        payload=json.dumps({"path":path,"method":method,"body":body,"headers":headers or {}})
        # Bearer credentials travel only over stdin into the isolated container.
        proc=subprocess.run(["docker","exec","-i",panel,"python","-c",transport],input=payload,
                            capture_output=True,text=True,timeout=30)
        if proc.returncode:
            raise RuntimeError("isolated HTTP transport unavailable")
        status, data, response_headers=json.loads(proc.stdout.strip().splitlines()[-1])
        return status, data, response_headers

    def wait_until(predicate, *, timeout, label):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            if predicate():
                return
            time.sleep(2)
        raise RuntimeError(f"timeout: {label}")

    def ready():
        try:
            code,data,_=public_json(8000,"/api/plugins/training-workspace/admin/environment/draft",
                                    host="127.0.0.1",scheme="http",headers=authorization)
            if code in (401,403):
                raise RuntimeError(f"isolated fixture JWT/permission rejected: HTTP {code}")
            return code==200 and isinstance(data.get("data"),dict)
        except RuntimeError as exc:
            if "JWT/permission" in str(exc):
                raise
            return False
    wait_until(ready,timeout=180,label="isolated genuine Panel HTTP readiness")
    cfg={"code_server":"4.150.0","packages":[{"kind":"pip","name":"six","version":"1.17.0"}],
         "scripts":{"build":"printf 'build-verified\\n' > /opt/tenon/environment/build-marker",
                    "startup":"printf 'startup-verified\\n' > /workspace/project/startup-marker","timeout_seconds":60},
         "architectures":["x86_64"],"resources":{"cpu_millicores":500,"memory_bytes":1024**3,"disk_bytes":2*1024**3,"idle_timeout_seconds":180}}
    attempt=accept_managed_builder(panel=panel,worker=worker,public_port=8000,public_netloc="127.0.0.1",
        public_scheme="http",authorization=authorization,docker=docker,public_json=public_json,wait_until=wait_until,
        pool_id="4eb3030b-3f06-4eb3-bc89-6f11b99960cd",job_id=job_id,image_digest=digest,repository=repository,
        config=cfg,recipe_hash=recipe_hash,actor_id=501)
    print(f"PANEL_ONLY_MANAGED_ACCEPTANCE attempt={attempt} real_host_admission=true real_guard=true no_runtime_host=true")


def main():
    parser=argparse.ArgumentParser()
    for name in ("stage","scope","panel","worker","job-id","digest","repository","recipe-hash"):
        parser.add_argument("--"+name,required=True)
    a=parser.parse_args()
    run(Path(a.stage),a.scope,a.panel,a.worker,a.job_id,a.digest,a.repository,a.recipe_hash)


if __name__=="__main__": main()
