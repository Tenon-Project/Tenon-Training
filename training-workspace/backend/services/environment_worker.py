"""Reconcile frozen, administrator-approved build attempts with the isolated builder."""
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
    try:
        return plugin.host_authenticated_http_request(
            egress="environment_builder", method=method,
            url=BUILDER_URL + path, secret_ref="plugin-secret://training-workspace/environment/builder",
            authorization_scheme="Bearer", json_body=json_body, params=params,
        )
    except Exception as error:
        # Host network and Secret dependency failures may be retried; never
        # expose the underlying exception containing registry/credential data.
        raise WorkspaceDependencyUnavailable("隔离构建服务暂不可用") from error


def validate_status(task, recipe, result):
    if (type(result) is not dict or result.get("job_id") != task.fields["builder_job_id"]
            or result.get("arch") != task.fields["arch"] or result.get("recipe_hash") != recipe.digest
            or result.get("state") not in ("queued", "building", "succeeded", "failed")
            or type(result.get("stage")) is not str or result["stage"] not in STAGES
            or type(result.get("event_seq")) is not int or not 0 <= result["event_seq"] <= 128
            or result["event_seq"] < task.fields.get("last_event_seq", 0)):
        raise WorkspaceConflictError("构建回执或事件序号不一致")
    return result


def verify_receipt(task, recipe, result):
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
        # A missing coordinator job after dispatch permits an idempotent
        # resubmission only before verification; never overwrite verified state.
        if task.fields["state"] == "verifying":
            raise WorkspaceDependencyUnavailable("待校验构建服务记录不可用")
        return {"state": "queued", "stage": "等待构建", "event_seq": task.fields.get("last_event_seq", 0)}
    if response.status_code not in (200, 202):
        raise WorkspaceDependencyUnavailable("构建服务请求失败")
    return validate_status(task, recipe, json.loads(response.text))


def reconcile(plugin, payload):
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
                    # Independent host-side re-fetch is required before the
                    # artifact can ever be referenced by a workspace/preview.
                    try:
                        admission = workspace_runtime_host(plugin).admit_runtime_image({
                            "job_id": result["job_id"], "arch": result["arch"], "image_digest": digest,
                            "recipe_hash": recipe.digest,
                        })
                    except Exception as error:
                        # Missing host opt-in is an actionable deployment issue.
                        # Never make an unadmitted image usable in the meantime.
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
                # Once dispatched, a temporarily unavailable coordinator or
                # admission service does not create a duplicate build. Poll
                # original job until its overall deadline.
                if task.fields["state"] == "queued" and datetime.now(timezone.utc) - created > timedelta(minutes=5):
                    repo.progress(task, "failed", "构建服务不可用", stage="构建失败", error_code="dependency_unavailable")
        repo.aggregate(build)
    return {"processed": True}
