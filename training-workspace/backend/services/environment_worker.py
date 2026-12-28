"""把已冻结、经管理员审批的构建尝试与隔离构建服务对账。"""
import json
import hashlib
import re
from datetime import datetime, timezone, timedelta

from ..exceptions import WorkspaceConflictError, WorkspaceDependencyUnavailable
from ..repositories.environment_build import EnvironmentBuildRepository
from ..runtime_host import workspace_runtime_host
from .environment import EnvironmentRecipe, verify_image_manifest


BUILDER_URL = "https://workspace-builder/v1"
STAGES = frozenset({
    "等待构建", "检查基础镜像", "构建并推送镜像", "核对镜像清单和运行配置",
    "扫描镜像漏洞", "收集软件清单和扫描报告", "已完成", "该架构无此版本的可信基础镜像",
    "构建失败", "构建超时",
})
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_JOB = re.compile(r"[0-9a-f-]{36}:(arm64|x86_64|loongarch64):[1-9][0-9]?")
_REPOSITORY = re.compile(r"[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?/[a-z0-9][a-z0-9._/-]*")


def builder_request(plugin, *, method, path, json_body=None, params=()):
    """经宿主受权出站通道调用隔离构建服务。

    Args:
        plugin: 插件宿主对象，提供受权 HTTP 出站能力。
        method: HTTP 方法。
        path: 构建服务接口路径。
        json_body: 可选的 JSON 请求体。
        params: 可选的查询参数元组。

    Returns:
        宿主返回的 HTTP 响应对象。

    Raises:
        WorkspaceDependencyUnavailable: 宿主网络或密钥依赖失败时抛出。
    """
    try:
        return plugin.host_authenticated_http_request(
            egress="environment_builder", method=method,
            url=BUILDER_URL + path, secret_ref="plugin-secret://training-workspace/environment/builder",
            authorization_scheme="Bearer", json_body=json_body, params=params,
        )
    except Exception as error:
        # 宿主网络与密钥依赖故障可以重试；绝不外泄含镜像仓库或凭据信息的
        # 底层异常。
        raise WorkspaceDependencyUnavailable("隔离构建服务暂不可用") from error


def validate_status(task, recipe, result):
    """校验构建服务返回的状态回执与本任务、冻结配方一致。

    Args:
        task: 构建任务记录。
        recipe: 由冻结配置解析出的环境配方。
        result: 构建服务返回的状态字典。

    Returns:
        校验通过的状态字典。

    Raises:
        WorkspaceConflictError: 任务标识、架构、配方摘要、状态枚举、阶段名称、
            事件序号不合法或出现回退时抛出。
    """
    if (type(result) is not dict or result.get("job_id") != task.fields["builder_job_id"]
            or result.get("arch") != task.fields["arch"] or result.get("recipe_hash") != recipe.digest
            or result.get("state") not in ("queued", "building", "succeeded", "failed")
            or type(result.get("stage")) is not str or result["stage"] not in STAGES
            or type(result.get("event_seq")) is not int or not 0 <= result["event_seq"] <= 128
            or result["event_seq"] < task.fields.get("last_event_seq", 0)):
        raise WorkspaceConflictError("构建回执或事件序号不一致")
    return result


def verify_receipt(task, recipe, result):
    """核验构建成功回执的完整证据链并返回镜像摘要。

    Args:
        task: 构建任务记录。
        recipe: 由冻结配置解析出的环境配方。
        result: 构建服务返回的成功回执。

    Returns:
        通过校验的镜像摘要字符串（sha256 形式）。

    Raises:
        WorkspaceConflictError: 扫描未通过、摘要或清单无效、仓库引用不合法、
            证据摘要不完整、启动脚本与冻结配置不符、证据存储桶不一致或
            日志引用不匹配时抛出。
    """
    validate_status(task, recipe, result)
    if result["state"] != "succeeded" or result.get("scan") != "clean":
        raise WorkspaceConflictError("镜像扫描未通过")
    digest = result.get("digest")
    if (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
            or not isinstance(result.get("manifest"), str) or len(result["manifest"].encode()) > 512000):
        raise WorkspaceConflictError("构建镜像摘要无效")
    verify_image_manifest(digest, result["manifest"].encode())
    try:
        manifest = json.loads(result["manifest"])
        if (manifest["schemaVersion"] != 2 or "manifests" in manifest
                or manifest["mediaType"] not in ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
                or not _DIGEST.fullmatch(manifest["config"]["digest"]) or type(manifest["layers"]) is not list
                or not manifest["layers"] or any(not _DIGEST.fullmatch(layer["digest"]) for layer in manifest["layers"])):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise WorkspaceConflictError("镜像清单格式无效")
    repository = result.get("registry_repository")
    if (not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository)
            or ".." in repository or "//" in repository or result.get("image_ref") != repository + "@" + digest):
        raise WorkspaceConflictError("构建镜像仓库引用无效")
    for key in ("base_digest", "extension_digest", "startup_digest"):
        if type(result.get(key)) is not str or not _DIGEST.fullmatch(result[key]):
            raise WorkspaceConflictError("构建产物证据不完整")
    startup = json.loads(recipe.content)["scripts"]["startup"].encode()
    if result["startup_digest"] != "sha256:" + hashlib.sha256(startup).hexdigest():
        raise WorkspaceConflictError("构建启动脚本与冻结配置不一致")
    buckets = set()
    for key, filename in (("sbom_ref", "sbom.json"), ("scan_ref", "scan.json"), ("lock_ref", "packages.json")):
        ref = result.get(key)
        if not isinstance(ref, str):
            raise WorkspaceConflictError("构建产物证据不完整")
        match = re.fullmatch(r"minio-object://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/workspace/builds/"
                             + digest[7:] + "/" + re.escape(filename), ref)
        if not match:
            raise WorkspaceConflictError("构建产物证据不对应镜像摘要")
        buckets.add(match[1])
    if len(buckets) != 1:
        raise WorkspaceConflictError("构建产物证据存储不一致")
    if result.get("log_ref") is not None:
        expected_log = ("minio-object://" + next(iter(buckets)) + "/workspace/builds/" + digest[7:]
                        + "/jobs/" + result["job_id"].replace(":", "-") + "/logs.json")
        if result["log_ref"] != expected_log:
            raise WorkspaceConflictError("构建日志引用不匹配")
    return digest


def call_builder(plugin, task, config):
    """向构建服务提交或查询单个构建作业。

    Args:
        plugin: 插件宿主对象。
        task: 构建任务记录。
        config: 冻结的构建配置 JSON。

    Returns:
        构建服务的状态字典；作业不存在且尚未派发时返回等价的 queued 状态。

    Raises:
        WorkspaceConflictError: 任务标识无效或已进入校验阶段却查不到作业记录时抛出。
        WorkspaceDependencyUnavailable: 构建服务请求失败时抛出。
    """
    job = task.fields["builder_job_id"]
    if type(job) is not str or not _JOB.fullmatch(job):
        raise WorkspaceConflictError("构建任务标识无效")
    recipe = EnvironmentRecipe.parse(config)
    body = None
    if task.fields["state"] == "queued":
        body = {"arch": task.fields["arch"], "recipe": json.loads(recipe.content), "recipe_hash": recipe.digest}
    response = builder_request(plugin, method="PUT" if body else "GET",
                               path=f"/jobs/{job}", json_body=body)
    if response.status_code == 404 and not body:
        # 派发后协调器丢失作业记录，只允许在校验之前做幂等重提；
        # 绝不覆盖已校验的状态。
        if task.fields["state"] == "verifying":
            raise WorkspaceDependencyUnavailable("待校验构建服务记录不可用")
        return {"state": "queued", "stage": "等待构建", "event_seq": task.fields.get("last_event_seq", 0)}
    if response.status_code not in (200, 202):
        raise WorkspaceDependencyUnavailable("构建服务请求失败")
    return validate_status(task, recipe, json.loads(response.text))


def reconcile(plugin, payload):
    """对账所有待处理构建任务，推进状态并汇总构建结果。

    Args:
        plugin: 插件宿主对象，提供数据网关与运行时宿主入口。
        payload: 调度载荷，必须为空字典。

    Returns:
        含 processed 标志的字典。

    Raises:
        ValueError: 载荷非空字典时抛出。
    """
    if payload != {}:
        raise ValueError("构建任务参数错误")
    repo = EnvironmentBuildRepository(plugin.ctx.data)
    for build in repo.pending():
        for task in repo.tasks(str(build.key.id)):
            created = task.fields["created_at"]
            if isinstance(created, str):
                created = datetime.fromisoformat(created)
            if datetime.now(timezone.utc) - created > timedelta(hours=2):
                repo.progress(task, "failed", "构建超时", stage="构建超时", error_code="timeout")
                continue
            try:
                result = call_builder(plugin, task, build.fields["input_json"])
                if result["state"] == "succeeded":
                    recipe = EnvironmentRecipe.parse(build.fields["input_json"])
                    digest = verify_receipt(task, recipe, result)
                    task = repo.progress(task, "verifying", stage="核对镜像清单和运行配置",
                                         event_seq=result["event_seq"])
                    # 制品被任何工作区或预览引用之前，必须由宿主侧独立再拉取一次。
                    try:
                        admission = workspace_runtime_host(plugin).admit_runtime_image({
                            "job_id": result["job_id"], "arch": result["arch"], "image_digest": digest,
                            "recipe_hash": recipe.digest,
                        })
                    except Exception as error:
                        # 宿主未开启准入属于可处置的部署问题；
                        # 期间绝不让未准入的镜像变得可用。
                        raise WorkspaceConflictError("宿主受管镜像信任策略未配置或构建证据不可用") from error
                    if (type(admission) is not dict or admission.get("admitted") is not True
                            or admission.get("image_digest") != digest or admission.get("architecture") != result["arch"]
                            or admission.get("repository") != result["registry_repository"]):
                        raise WorkspaceConflictError("宿主镜像准入校验失败")
                    repo.complete(task, result)
                elif result["state"] in ("building", "queued"):
                    if task.fields["state"] == "verifying":
                        raise WorkspaceConflictError("构建回执状态已回退")
                    repo.progress(task, result["state"], stage=result["stage"], event_seq=result["event_seq"])
                else:
                    code = result.get("error_code")
                    if type(code) is not str:
                        code = "build_failed"
                    details = {
                        "unsupported_base": "该架构无此版本的可信基础镜像",
                        "vulnerabilities": "扫描发现高危或严重漏洞",
                        "timeout": "构建超时", "build_failed": "构建或产物检查失败",
                        "invalid_state": "构建服务状态记录无效",
                    }
                    job = task.fields["builder_job_id"]
                    log_ref = result.get("log_ref")
                    if (type(log_ref) is not str or not re.fullmatch(
                            r"minio-object://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/workspace/builds/jobs/"
                            + re.escape(job.replace(":", "-")) + r"/logs\.json", log_ref)):
                        log_ref = "builder-job://" + job
                    repo.progress(task, "failed", details.get(code, "构建失败"),
                                  stage=result["stage"], event_seq=result["event_seq"],
                                  error_code=code if code in details else "build_failed", log_ref=log_ref)
            except WorkspaceConflictError as error:
                repo.progress(task, "failed", error.message, stage="构建失败", error_code="verification_failed")
            except Exception:
                # 一旦已派发，协调器或准入服务临时不可用都不会产生重复构建；
                # 持续轮询原作业直到其总时限到期。
                if task.fields["state"] == "queued" and datetime.now(timezone.utc) - created > timedelta(minutes=5):
                    repo.progress(task, "failed", "构建服务不可用", stage="构建失败", error_code="dependency_unavailable")
        repo.aggregate(build)
    return {"processed": True}
