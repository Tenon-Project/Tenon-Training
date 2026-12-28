"""P27 目录页验收的浏览器夹具 HTTP 驱动脚本。

以标准输入逐条接收动作指令，完成项目铺设、批量导入终态、角色授权、
越权与契约校验，并在结束时恢复角色与成员关系。
"""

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
    """发起一次带可选令牌与幂等键的 HTTP 请求。

    Args:
        path: 相对 BASE 的请求路径。
        token: 访问令牌，为空则不带 Authorization 头。
        method: HTTP 方法。
        body: JSON 请求体，None 表示不发送请求体。
        key: Idempotency-Key 头值，为空则不带该头。

    Returns:
        HTTP 状态码与解析后的响应信封字典。

    Raises:
        ValueError: 响应体不是字典信封。
    """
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
    """请求并拆出 data 字段，非成功信封直接报错。

    Args:
        path: 相对 BASE 的请求路径。
        **options: 透传给 request 的关键字参数。

    Returns:
        响应信封中的 data 字典。

    Raises:
        ValueError: 状态码 >= 400、信封 status 非 1 或 data 不是字典。
    """
    status, envelope = request(path, **options)
    value = envelope.get("data")
    if status >= 400 or envelope.get("status") != 1 or not isinstance(value, dict):
        raise ValueError(f"{options.get('method', 'GET')} {path}: HTTP {status}; {envelope.get('code', '')}")
    return value


def login(name: str, password: str) -> tuple[str, dict[str, object]]:
    """以指定账号登录并返回访问令牌与用户信息。

    Args:
        name: 用户名。
        password: 密码。

    Returns:
        访问令牌与用户字典组成的二元组。

    Raises:
        ValueError: 登录契约缺少 access 或 user 字段。
    """
    result = data("/api/auth/login", method="POST", body={"username": name, "password": password,
                  "device_name": "Training UI 验收"})
    token, user = result.get("access"), result.get("user")
    if not isinstance(token, str) or not isinstance(user, dict):
        raise ValueError("Login contract unavailable")
    return token, user


def prepare(token: str) -> dict[str, object]:
    """创建验收项目并确认其导入列表初始为空。

    Args:
        token: 管理员访问令牌。

    Returns:
        含项目标识与初始计数的字典。

    Raises:
        ValueError: 夹具项目初始不为空。
    """
    result = data("/api/plugins/training-core/projects/create", token=token, method="POST",
                  body={"name": "UI验收-CVAT-道路巡检", "slug": PROJECT_SLUG, "pool_total_gpu_hours": "0"},
                  key=PROJECT_SLUG)
    project = result["id"]
    empty = data(f"/api/plugins/training-cvat/projects/{project}/cvat-imports", token=token)
    if empty.get("items") != []:
        raise ValueError("Fixture project must start empty")
    return {"project": project, "empty_count": 0}


def seed(token: str, project: str) -> dict[str, object]:
    """在项目下建连接并批量创建 35 条终态导入记录。

    Args:
        token: 管理员访问令牌。
        project: 目标项目标识。

    Returns:
        含项目、连接、运行标识与状态列表的字典。

    Raises:
        ValueError: 某条导入未停在终态或产出了数据集版本。
    """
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
    """为成员角色临时授予 CVAT 只读权限并核对四类身份的可见性。

    Args:
        token: 管理员访问令牌。
        project: 目标项目标识。

    Returns:
        含角色、成员标识与前后权限集合及各身份请求结果的字典。

    Raises:
        ValueError: 角色权限契约缺失、更新失败或某身份结果与预期不符。
    """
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
    """把角色权限与项目成员关系恢复到夹具执行前的状态。

    Args:
        token: 管理员访问令牌。

    Returns:
        含恢复结论与权限列表的字典。

    Raises:
        ValueError: 角色被夹具之外改动、恢复请求失败或恢复后权限不一致。
    """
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
    """核对非法请求、越权与跨项目访问的拒绝结果，并确认记录未被改动。

    Args:
        token: 管理员访问令牌。
        project: 目标项目标识。

    Returns:
        含各校验用例结果、记录总数与未改动标记的字典。

    Raises:
        ValueError: 某用例状态码与预期不符、跨项目详情未返回 404，或记录被改动。
    """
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
    """核对各端点拒绝非法查询参数与非正整数 source_id，且不改动记录。

    Args:
        token: 管理员访问令牌。
        project: 目标项目标识。

    Returns:
        含查询校验结果、记录总数与未改动标记的字典。

    Raises:
        ValueError: 某端点未返回校验错误、错误码不符、回显了参数值，或记录被改动。
    """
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
    """登录后逐行读取动作指令并回写 JSON 结果，异常以 error 字段回传。"""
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
