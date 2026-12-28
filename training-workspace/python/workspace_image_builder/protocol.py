"""隔离镜像构建服务的校验与不可变证据协议。"""
from __future__ import annotations

import hashlib
import json
import re
import tarfile
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import UUID

PLATFORMS = {"arm64": "linux/arm64", "x86_64": "linux/amd64", "loongarch64": "linux/loong64"}
JOB = re.compile(r"([0-9a-f-]{36}):(arm64|x86_64|loongarch64):([1-9][0-9]?)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REPOSITORY = re.compile(r"[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?/[a-z0-9][a-z0-9._/-]*")
VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}")
MAX_LOG_EVENTS = 128
MAX_MANIFEST_BYTES = 512_000
MAX_EVIDENCE_BYTES = 32 * 1024 * 1024
STAGES = {
    "queued": "等待构建", "base": "检查基础镜像", "build": "构建并推送镜像",
    "manifest": "核对镜像清单和运行配置", "scan": "扫描镜像漏洞",
    "evidence": "收集软件清单和扫描报告", "succeeded": "已完成",
    "unsupported": "该架构无此版本的可信基础镜像",
    "failed": "构建失败", "timeout": "构建超时",
}


def canonical(value):
    """序列化为规范 JSON 字节（键排序、紧凑分隔符、UTF-8）。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha(value):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(value).hexdigest()


def job_parts(job):
    """解析构建任务标识为 (任务 UUID, 架构, 尝试号) 三元组。"""
    match = JOB.fullmatch(job)
    if not match or str(UUID(match[1])) != match[1] or int(match[3]) > 30:
        raise ValueError("Invalid job")
    return match[1], match[2], int(match[3])


def validate(job, body):
    """校验构建任务与配方载荷：架构一致、摘要匹配、脚本与软件清单合法。"""
    _, arch, _ = job_parts(job)
    if type(body) is not dict or set(body) != {"recipe", "recipe_hash", "arch"}:
        raise ValueError("Invalid job")
    recipe = body["recipe"]
    if arch != body["arch"] or type(recipe) is not dict or set(recipe) != {"code_server", "packages", "scripts"}:
        raise ValueError("Invalid recipe")
    if sha(canonical(recipe)) != body["recipe_hash"]:
        raise ValueError("Recipe hash mismatch")
    if type(recipe["code_server"]) is not str or not VERSION.fullmatch(recipe["code_server"]):
        raise ValueError("Invalid version")
    scripts = recipe["scripts"]
    if type(scripts) is not dict or set(scripts) != {"build", "startup", "timeout_seconds"}:
        raise ValueError("Invalid scripts")
    if type(scripts["timeout_seconds"]) is not int or not 1 <= scripts["timeout_seconds"] <= 3600:
        raise ValueError("Invalid script timeout")
    for script in (scripts["build"], scripts["startup"]):
        if type(script) is not str or "\0" in script or len(script.encode()) > 65536:
            raise ValueError("Invalid script")
    if type(recipe["packages"]) is not list or len(recipe["packages"]) > 512:
        raise ValueError("Invalid packages")
    seen = set()
    for package in recipe["packages"]:
        if type(package) is not dict or set(package) != {"kind", "name", "version"}:
            raise ValueError("Invalid package")
        kind, name, version = package["kind"], package["name"], package["version"]
        if kind not in ("system", "pip", "npm", "extension"):
            raise ValueError("Invalid package kind")
        patterns = {
            "npm": r"(?:@[a-z0-9][a-z0-9_.-]*/)?[A-Za-z0-9][A-Za-z0-9_.+-]*",
            "extension": r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9_-]*",
        }
        if type(name) is not str or len(name) > 214 or not re.fullmatch(patterns.get(kind, r"[A-Za-z0-9][A-Za-z0-9_.+-]*"), name):
            raise ValueError("Invalid package name")
        if kind == "extension" and name.lower() in ("tenon.tenon-workspace-control", "ms-ceintl.vscode-language-pack-zh-hans"):
            raise ValueError("Platform-managed extension cannot be replaced")
        pin_pattern = (r"(?:[0-9]+:[0-9][0-9A-Za-z_.+~-]*|[0-9A-Za-z][0-9A-Za-z_.+~-]*)"
                       if kind == "system" else r"[0-9A-Za-z][0-9A-Za-z_.+~-]*")
        if version is not None and (type(version) is not str or len(version) > 128 or not re.fullmatch(pin_pattern, version)):
            raise ValueError("Invalid package version")
        key = kind, re.sub(r"[-_.]+", "-", name.lower()) if kind == "pip" else name.lower()
        if key in seen:
            raise ValueError("Duplicate package")
        seen.add(key)


def pinned_base(reference):
    """校验基础镜像引用带摘要钉定且仓库名合法。"""
    if type(reference) is not str or "@" not in reference:
        raise ValueError("Base digest required")
    repo, digest = reference.rsplit("@", 1)
    if not REPOSITORY.fullmatch(repo) or ".." in repo or "//" in repo or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid base image")
    return reference


def validate_settings(settings):
    """校验构建器设置：目标仓库、架构目录、证据桶、网络与代理策略。"""
    repository = settings["repository"]
    if type(repository) is not str or not REPOSITORY.fullmatch(repository) or ".." in repository or "//" in repository:
        raise ValueError("Invalid destination repository")
    bases, builders = settings["bases"], settings["builders"]
    dynamic = settings.get("base_repositories", {})
    if (type(bases) is not dict or type(builders) is not dict or type(dynamic) is not dict
            or not builders or set(builders) - set(PLATFORMS) or set(bases) | set(dynamic) != set(builders)):
        raise ValueError("Invalid architecture configuration")
    for arch, reference in dynamic.items():
        if (type(reference) is not str or not REPOSITORY.fullmatch(reference)
                or ".." in reference or "//" in reference or reference == repository):
            raise ValueError("Invalid trusted base repository")
    for name in builders.values():
        if type(name) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise ValueError("Invalid remote builder name")
    for arch, versions in bases.items():
        if type(versions) is not dict or (not versions and arch not in dynamic):
            raise ValueError("Invalid builder catalog")
        for version, reference in versions.items():
            if not VERSION.fullmatch(version):
                raise ValueError("Invalid base version")
            pinned_base(reference)
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", settings["bucket"]):
        raise ValueError("Invalid evidence bucket")
    if settings.get("build_network", "default") not in ("default", "none"):
        raise ValueError("Invalid builder network policy")
    proxy = settings.get("package_proxy")
    if proxy is not None and (settings.get("build_network", "default") != "default"
            or type(proxy) is not str or not re.fullmatch(r"http://[a-z0-9][a-z0-9.-]{0,252}:3128", proxy)
            or ".." in proxy):
        raise ValueError("Invalid operator package proxy")
    wheelhouse = settings.get("pip_wheelhouse")
    wheel_hashes = settings.get("pip_wheelhouse_hashes")
    if wheelhouse is not None or wheel_hashes is not None:
        if (type(wheelhouse) is not str or not Path(wheelhouse).is_absolute()
                or type(wheel_hashes) is not dict or not 1 <= len(wheel_hashes) <= 512
                or any(type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_.+-]{1,240}\.whl", name)
                       or name.startswith(".") or type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
                       for name, digest in wheel_hashes.items())):
            raise ValueError("Invalid operator wheelhouse")
    if settings.get("runtime_profile") is not None:
        profile = settings["runtime_profile"]
        if (type(profile) is not dict or set(profile) != {
            "runtime_defaults_json", "config_schema_version", "volume_schema_version",
            "min_gateway_version", "min_agent_version", "min_protocol_version",
        } or type(profile["runtime_defaults_json"]) is not dict or len(canonical(profile)) > 16 * 1024):
            raise ValueError("Invalid operator runtime profile")


def verify_manifest(raw, expected):
    """核验镜像清单摘要与结构：必须是单平台 OCI/Docker v2 清单。"""
    if not DIGEST.fullmatch(expected):
        raise ValueError("Invalid digest")
    if sha(raw) != expected[7:] and raw.endswith(b"\n"):
        raw = raw[:-1]
    if sha(raw) != expected[7:] or not raw or len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("Manifest mismatch")
    manifest = json.loads(raw)
    # An OCI index is ambiguous; require the actual single-platform image.
    if (type(manifest) is not dict or manifest.get("schemaVersion") != 2
            or manifest.get("mediaType") not in ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
            or type(manifest.get("config")) is not dict or not DIGEST.fullmatch(manifest["config"].get("digest", ""))
            or type(manifest.get("layers")) is not list or not manifest["layers"] or "manifests" in manifest
            or any(type(layer) is not dict or not DIGEST.fullmatch(layer.get("digest", "")) for layer in manifest["layers"])):
        raise ValueError("Expected a single OCI image manifest")
    return raw


def extract_lock(run, image, directory, recipe):
    """按不可变摘要导出最终镜像并提取锁文件与启动脚本证据。"""
    # Read final-image evidence by immutable digest, without executing it.
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        archive = Path(tmp) / "image.tar"
        run("crane", "export", image, str(archive), timeout=900)
        with tarfile.open(archive, mode="r:*") as stream:
            entries = {}
            for member in stream:
                name = member.name.removeprefix("./")
                if name not in ("opt/tenon/environment/package-lock.json", "opt/tenon/environment/startup.sh"):
                    continue
                if name in entries or not member.isfile() or member.size > 1024 * 1024:
                    raise ValueError("Invalid embedded build evidence")
                entries[name] = stream.extractfile(member).read()
        lock = entries["opt/tenon/environment/package-lock.json"]
        startup = entries["opt/tenon/environment/startup.sh"]
    content = json.loads(lock)
    if (type(content) is not dict or content.get("code_server") != recipe["code_server"]
            or any(type(content.get(k)) is not list for k in ("system", "pip", "npm", "extensions"))):
        raise ValueError("Invalid installed package inventory")
    if startup != recipe["scripts"]["startup"].encode():
        raise ValueError("Startup script differs from frozen recipe")
    return lock, "sha256:" + sha(canonical(content["extensions"])), "sha256:" + sha(startup)


def put_evidence(client, settings, digest, name, content):
    """把构建证据写入证据桶并返回对象引用 URI。"""
    if not content or len(content) > MAX_EVIDENCE_BYTES:
        raise ValueError("Invalid image evidence size")
    key = "workspace/builds/" + digest[7:] + "/" + name
    client.put_object(Bucket=settings["bucket"], Key=key, Body=content, ContentType="application/json")
    return "minio-object://" + settings["bucket"] + "/" + key


def clean_scan(report):
    """解析漏洞扫描报告：要求覆盖 OS 包且无 HIGH/CRITICAL 才判干净。"""
    result = json.loads(report)
    if type(result) is not dict or not isinstance(result.get("Results"), list) or not result["Results"]:
        raise ValueError("Scanner did not report image results")
    has_os = False
    clean = True
    for component in result["Results"]:
        if type(component) is not dict or type(component.get("Target")) is not str:
            raise ValueError("Invalid scanner component")
        has_os |= component.get("Class") == "os-pkgs"
        vulnerabilities = component.get("Vulnerabilities") or []
        if type(vulnerabilities) is not list:
            raise ValueError("Invalid scanner vulnerabilities")
        for item in vulnerabilities:
            if type(item) is not dict or item.get("Severity") not in ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"):
                raise ValueError("Invalid scanner vulnerability severity")
            if item["Severity"] in ("HIGH", "CRITICAL"):
                clean = False
    if not has_os:
        raise ValueError("Scanner omitted operating-system package coverage")
    return clean


def validate_scan_database(cache: Path, now: datetime | None = None):
    """对过期、缺失或不可能的漏洞库元数据采取 fail-closed。"""
    now = datetime.now(timezone.utc) if now is None else now
    try:
        metadata = json.loads((cache / "db" / "metadata.json").read_bytes())
        updated = datetime.fromisoformat(metadata["UpdatedAt"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(metadata["NextUpdate"].replace("Z", "+00:00"))
        if (updated.tzinfo is None or expires.tzinfo is None
                or not now - timedelta(hours=48) <= updated <= now + timedelta(minutes=5)
                or not now < expires <= updated + timedelta(hours=48)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Vulnerability database is unavailable or expired") from None


def package_proxy_args(settings):
    """构造预定义 BuildKit 代理参数（不持久化进镜像历史）。

    代理由运维方配置、无凭据且仅可达隔离执行桥；配方不能自选
    出口端点。
    """
    proxy = settings.get("package_proxy")
    if proxy is None:
        return []
    return [item for name, value in (
        ("HTTP_PROXY", proxy), ("HTTPS_PROXY", proxy),
        ("http_proxy", proxy), ("https_proxy", proxy),
        ("NO_PROXY", "127.0.0.1,localhost"), ("no_proxy", "127.0.0.1,localhost"),
    ) for item in ("--build-arg", name + "=" + value)]


def validate_scan_database_provenance(cache: Path):
    """预热漏洞库必须与运维记录的官方层与原始摘要一致。"""
    database = cache / "db"
    validate_scan_database(cache)
    try:
        proof = json.loads((database / "provenance.json").read_bytes())
        if (type(proof) is not dict or set(proof) != {"layer_digest", "db_sha256", "metadata_sha256"}
                or not DIGEST.fullmatch(proof["layer_digest"])
                or any(not re.fullmatch(r"[0-9a-f]{64}", proof[key])
                       for key in ("db_sha256", "metadata_sha256"))):
            raise ValueError
        for name, key in (("trivy.db", "db_sha256"), ("metadata.json", "metadata_sha256")):
            with (database / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != proof[key]:
                    raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Preheated vulnerability database provenance mismatch") from None
