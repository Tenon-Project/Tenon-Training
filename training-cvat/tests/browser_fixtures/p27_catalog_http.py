from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:8000"
PROJECT_SLUG = "uiux-p27-catalog-20261008"
ROOT_NAME = "codex_uiux_p13_export_1005"
ROOT_PASSWORD = os.environ["TRAINING_UIUX_TEST_PASSWORD"]


def request(path: str, *, token: str = "", method: str = "GET", body: dict[str, object] | None = None,
            key: str = "") -> tuple[int, dict[str, object]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if key:
        headers["Idempotency-Key"] = key
    req = Request(BASE + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=45) as response:
            status, value = response.status, json.load(response)
    except HTTPError as error:
        status, value = error.code, json.load(error)
    if not isinstance(value, dict):
        raise ValueError("Response envelope unavailable")
    return status, value


def data(path: str, **options) -> dict[str, object]:
    status, envelope = request(path, **options)
    value = envelope.get("data")
    if status >= 400 or envelope.get("status") != 1 or not isinstance(value, dict):
        raise ValueError(f"{options.get('method', 'GET')} {path}: HTTP {status}; {envelope.get('code', '')}")
    return value


def login(name: str, password: str) -> tuple[str, dict[str, object]]:
    result = data("/api/auth/login", method="POST", body={"username": name, "password": password,
                  "device_name": "Training UI 验收"})
    token, user = result.get("access"), result.get("user")
    if not isinstance(token, str) or not isinstance(user, dict):
        raise ValueError("Login contract unavailable")
    return token, user


def prepare(token: str) -> dict[str, object]:
    result = data("/api/plugins/training-core/projects/create", token=token, method="POST",
                  body={"name": "UI验收-CVAT-道路巡检", "slug": PROJECT_SLUG, "pool_total_gpu_hours": "0"},
                  key=PROJECT_SLUG)
    project = result["id"]
    empty = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports", token=token)
    if empty.get("items") != []:
        raise ValueError("Fixture project must start empty")
    return {"project": project, "empty_count": 0}


def seed(token: str, project: str) -> dict[str, object]:
    connection = data(f"/api/plugins/training-cvat/projects/{project}/connections", token=token, method="POST", body={
        "name": "UI验收-离线CVAT数据源", "base_url": "https://cvat.example.invalid", "token": "uiux-" + str(uuid.uuid4()),
        "enabled": True, "organization_slug": ""})
    ids: list[str] = []
    statuses: list[str] = []
    for index in range(35):
        result = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports", token=token, method="POST", body={
            "connection_id": connection["id"], "source_kind": "task", "source_id": 10000 + index,
            "template_id": "ultralytics-yolo-detect", "dataset_name": f"道路巡检-{index:03d}-夜间高速公路裂缝与坑洼标注-" + "LongDatasetName" * 6,
            "version": "v1"})
        run_id = str(result["id"])
        print(json.dumps({"created_run": run_id, "index": index}), flush=True)
        terminal = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports/{run_id}/cancel", token=token, method="POST", body={})
        if terminal.get("status") not in {"cancelled", "failed"} or terminal.get("dataset_version_id"):
            raise ValueError("Fixture import must remain terminal without a dataset version")
        ids.append(run_id)
        statuses.append(str(terminal["status"]))
        print(json.dumps({"terminal_run": run_id, "status": terminal["status"]}), flush=True)
    return {"project": project, "connection": connection["id"], "run_ids": ids, "statuses": statuses}


def roles(token: str, project: str) -> dict[str, object]:
    member_token, member = login("codex_uiux_p13_member_1005", ROOT_PASSWORD)
    noperm_token, noperm = login("codex_uiux_p13_noperm_1005", ROOT_PASSWORD)
    role_id = member["roleId"]
    role = data(f"/api/permissions/roles/{role_id}", token=token)
    permissions = role.get("Permission")
    if not isinstance(permissions, dict):
        raise ValueError("Role permission contract unavailable")
    before = sorted(code for code, enabled in permissions.items() if enabled)
    granted = sorted(set(before) | {"plugin.training-cvat.import.read", "plugin.training-cvat.connection.read"})
    status, envelope = request(f"/api/permissions/roles/{role_id}", token=token, method="PUT", body={"data": {"permissions": granted}})
    if status >= 400 or envelope.get("status") != 1:
        raise ValueError(f"Role update HTTP {status}")
    data(f"/api/plugins/training-core/projects/{project}/members/add", token=token, method="POST", body={"user_id": member["id"], "role": "viewer"})
    results: list[dict[str, object]] = []
    foreign = "dde1cda7-428b-42fc-94c3-e3d3c2e3b5e9"
    for name, actor_token, target, expected in [
        ("admin", token, project, 200), ("member", member_token, project, 200),
        ("noperm", noperm_token, project, 403), ("member-foreign", member_token, foreign, 403),
    ]:
        status, envelope = request(f"/api/plugins/training-cvat/projects/{target}/cvat-imports", token=actor_token)
        payload = envelope.get("data")
        count = len(payload.get("items", [])) if isinstance(payload, dict) else 0
        if status != expected or (expected == 200 and count != 35) or (expected != 200 and count):
            raise ValueError(f"{name}: unexpected HTTP {status}/count {count}")
        results.append({"actor": name, "status": status, "envelope_status": envelope.get("status"), "code": envelope.get("code"), "count": count})
    return {"project": project, "role": role_id, "member_id": member["id"], "noperm_id": noperm["id"],
            "before": before, "granted": granted, "requests": results}


def restore(token: str) -> dict[str, object]:
    state = json.loads(Path(__file__).with_name("p27_catalog_state.json").read_text())
    role_id = state["role"]
    role = data(f"/api/permissions/roles/{role_id}", token=token)
    current = {code for code, enabled in role["Permission"].items() if enabled}
    before = set(state["before_permissions"])
    if current not in (before, before | set(state["temporary_permissions"])):
        raise ValueError("Role changed outside this fixture; refusing overwrite")
    status, envelope = request(f"/api/permissions/roles/{role_id}", token=token, method="PUT",
                               body={"data": {"permissions": sorted(before)}})
    if status >= 400 or envelope.get("status") != 1:
        raise ValueError(f"Role restore HTTP {status}")
    result = data(f"/api/plugins/training-core/projects/{state['project']}/members/{state['member_id']}/remove",
                  token=token, method="POST", body={})
    final = data(f"/api/permissions/roles/{role_id}", token=token)
    if {code for code, enabled in final["Permission"].items() if enabled} != before:
        raise ValueError("Role restoration mismatch")
    return {"role_restored": True, "membership_removed": result.get("removed"), "permissions": sorted(before)}


def verify(token: str, project: str) -> dict[str, object]:
    member_token, _ = login("codex_uiux_p13_member_1005", ROOT_PASSWORD)
    listing = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports", token=token)
    items = listing["items"]
    run_id = items[0]["id"]
    connection_id = items[0]["connection_id"]
    base = {"connection_id": connection_id, "source_kind": "task", "source_id": 10000,
            "template_id": "ultralytics-yolo-detect", "dataset_name": "道路巡检-校验", "version": "v1"}
    checks = [
        ("missing", token, "", {}, 400),
        ("wrong-type", token, "", {**base, "source_id": True}, 400),
        ("enum", token, "", {**base, "source_kind": "invalid"}, 400),
        ("unknown", token, "", {**base, "token": "not-a-secret"}, 400),
        ("duplicate-terminal", token, "", base, 409),
        ("member-create", member_token, "", base, 403),
        ("member-cancel", member_token, f"/{run_id}/cancel", {}, 403),
        ("member-retry", member_token, f"/{run_id}/retry", {}, 403),
    ]
    results = []
    for name, actor_token, suffix, body, expected in checks:
        status, envelope = request(f"/api/plugins/training-cvat/projects/{project}/cvat-imports{suffix}",
                                   token=actor_token, method="POST", body=body)
        if status != expected:
            raise ValueError(f"{name}: HTTP {status}, expected {expected}")
        results.append({"case": name, "status": status, "envelope_status": envelope.get("status"), "code": envelope.get("code")})
    foreign = "f27f0001-0000-0000-0000-000000000001"
    status, envelope = request(f"/api/plugins/training-cvat/projects/{project}/cvat-imports/{foreign}", token=member_token)
    if status != 404:
        raise ValueError(f"Foreign detail HTTP {status}")
    results.append({"case": "member-foreign-resource", "status": status, "envelope_status": envelope.get("status"), "code": envelope.get("code")})
    final = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports", token=token)
    if final["items"] != items:
        raise ValueError("Invalid/forbidden requests changed import records")
    return {"checks": results, "count": len(items), "records_unchanged": True}


def query_checks(token: str, project: str) -> dict[str, object]:
    path = f"/api/plugins/training-cvat/projects/{project}/cvat-imports"
    before = data(path, token=token)
    first = before["items"][0]
    results = []
    for method, suffix in [("GET", ""), ("GET", f"/{first['id']}"), ("POST", ""),
                           ("POST", f"/{first['id']}/cancel"), ("POST", f"/{first['id']}/retry")]:
        status, envelope = request(path + suffix + '?page=2&token=do-not-show', token=token, method=method,
                                   body={} if method == "POST" else None)
        if status != 400 or envelope.get("code") != "training_cvat.validation_error" or "do-not-show" in json.dumps(envelope):
            raise ValueError(f"Query contract {method} {suffix}: HTTP {status}")
        results.append({"method": method, "suffix": suffix, "status": status, "code": envelope.get("code")})
    for source_id in [1.5, 1.0, "19"]:
        status, envelope = request(path, token=token, method="POST", body={"connection_id": first["connection_id"],
            "source_kind": "task", "source_id": source_id, "template_id": "ultralytics-yolo-detect",
            "dataset_name": "边界校验", "version": "v1"})
        if status != 400:
            raise ValueError(f"Source id contract HTTP {status}")
        results.append({"source_id_type": type(source_id).__name__, "status": status, "code": envelope.get("code")})
    if data(path, token=token) != before:
        raise ValueError("Contract checks mutated import records")
    return {"query_checks": results, "count": len(before["items"]), "records_unchanged": True}


def main() -> None:
    token, user = login(ROOT_NAME, ROOT_PASSWORD)
    print(json.dumps({"authenticated": True, "user_id": user.get("id")}), flush=True)
    for line in sys.stdin:
        command = json.loads(line)
        try:
            if command["action"] == "prepare":
                result = prepare(token)
            elif command["action"] == "seed":
                result = seed(token, command["project"])
            elif command["action"] == "roles":
                result = roles(token, command["project"])
            elif command["action"] == "restore":
                result = restore(token)
            elif command["action"] == "verify":
                result = verify(token, command["project"])
            elif command["action"] == "query-checks":
                result = query_checks(token, command["project"])
            elif command["action"] == "exit":
                return
            else:
                raise ValueError("Unknown fixture action")
            print(json.dumps(result, ensure_ascii=False), flush=True)
        except Exception as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
