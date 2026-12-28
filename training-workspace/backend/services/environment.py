"""工作区环境配方：校验镜像清单、解析资源与软件配置并解析应用目标。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from ..exceptions import WorkspaceConflictError, WorkspaceValidationError


def verify_image_manifest(expected: str, manifest: bytes) -> str:
    """校验镜像清单摘要与期望值一致，返回规范化摘要文本。

    Args:
        expected: 期望的 sha256 摘要文本。
        manifest: 镜像清单字节。

    Returns:
        ``sha256:<hex>`` 形式的摘要文本。

    Raises:
        WorkspaceValidationError: 清单大小无效。
        WorkspaceConflictError: 摘要不一致。
    """
    if type(manifest) is not bytes or not manifest or len(manifest) > 4 * 1024 * 1024:
        raise WorkspaceValidationError("镜像清单大小无效")
    digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    if expected != digest:
        raise WorkspaceConflictError("仓库镜像清单与构建摘要不一致")
    return digest


def _fields(value, names):
    """校验字典字段集合与期望字段完全一致（无缺失、无未知）。"""
    if type(value) is not dict or set(value) != set(names):
        raise WorkspaceValidationError("环境配置字段不完整或包含未知字段")
    return value


def _integer(value, maximum, minimum=1):
    """校验整数值位于闭区间 [minimum, maximum] 内。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise WorkspaceValidationError("环境配置数值超出范围")
    return value


@dataclass(frozen=True)
class EnvironmentResources:
    """工作区环境资源配额：CPU、内存、磁盘与空闲超时。"""

    cpu_millicores: int
    memory_bytes: int
    disk_bytes: int
    idle_timeout_seconds: int

    @classmethod
    def parse(cls, raw):
        """从原始配置解析并校验资源配额，磁盘须按 4096 字节对齐。"""
        data = _fields(raw, ("cpu_millicores", "memory_bytes", "disk_bytes", "idle_timeout_seconds"))
        result = cls(
            _integer(data["cpu_millicores"], 256_000, 100),
            _integer(data["memory_bytes"], 2**53 - 1, 128 * 1024**2),
            _integer(data["disk_bytes"], 10 * 1024**4, 64 * 1024**2),
            _integer(data["idle_timeout_seconds"], 86400, 60),
        )
        if result.disk_bytes % 4096:
            raise WorkspaceValidationError("磁盘容量必须按 4096 字节对齐")
        return result


@dataclass(frozen=True)
class EnvironmentRecipe:
    """已校验的环境配方：code-server 版本、软件清单、脚本与目标架构。"""

    content: str
    digest: str
    resources: EnvironmentResources
    architectures: tuple[str, ...]

    @classmethod
    def parse(cls, raw):
        """解析并严格校验环境配方，产出规范内容与摘要。"""
        data = _fields(raw, ("code_server", "packages", "scripts", "resources", "architectures"))
        version = data["code_server"]
        if type(version) is not str or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version):
            raise WorkspaceValidationError("code-server 版本无效")
        arches = data["architectures"]
        if (type(arches) is not list or not arches or
                any(a not in ("x86_64", "arm64", "loongarch64") for a in arches)
                or len(set(arches)) != len(arches)):
            raise WorkspaceValidationError("目标架构无效或重复")
        scripts = _fields(data["scripts"], ("build", "startup", "timeout_seconds"))
        _integer(scripts["timeout_seconds"], 3600)
        for script in (scripts["build"], scripts["startup"]):
            if type(script) is not str or "\0" in script or len(script.encode()) > 65536:
                raise WorkspaceValidationError("脚本格式无效或超过 64 KiB")
        packages = data["packages"]
        if type(packages) is not list or len(packages) > 512:
            raise WorkspaceValidationError("软件列表无效或超过 512 项")
        seen = set()
        for package in packages:
            _fields(package, ("kind", "name", "version"))
            kind, name, pin = package["kind"], package["name"], package["version"]
            if kind not in ("system", "pip", "npm", "extension"):
                raise WorkspaceValidationError("未知软件类型")
            pattern = r"[A-Za-z0-9][A-Za-z0-9_.+-]*"
            if kind == "npm":
                pattern = r"(?:@[a-z0-9][a-z0-9_.-]*/)?" + pattern
            elif kind == "extension":
                pattern = r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9_-]*"
            if type(name) is not str or len(name) > 214 or not re.fullmatch(pattern, name):
                raise WorkspaceValidationError("软件名称无效")
            if kind == "extension" and name.lower() in (
                "tenon.tenon-workspace-control", "ms-ceintl.vscode-language-pack-zh-hans",
            ):
                raise WorkspaceValidationError("平台管理的扩展不可替换")
            pin_pattern = (r"(?:[0-9]+:[0-9][0-9A-Za-z_.+~-]*|[0-9A-Za-z][0-9A-Za-z_.+~-]*)"
                           if kind == "system" else r"[0-9A-Za-z][0-9A-Za-z_.+~-]*")
            if pin is not None and (type(pin) is not str or len(pin) > 128 or not re.fullmatch(pin_pattern, pin)):
                raise WorkspaceValidationError("软件版本无效")
            key = (kind, re.sub(r"[-_.]+", "-", name.lower()) if kind == "pip" else name.lower())
            if key in seen:
                raise WorkspaceValidationError("软件列表包含重复项")
            seen.add(key)
        recipe = dict(code_server=version, packages=packages, scripts=scripts)
        content = json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls(content, hashlib.sha256(content.encode()).hexdigest(),
                   EnvironmentResources.parse(data["resources"]), tuple(sorted(arches)))


@dataclass(frozen=True)
class EnvironmentTarget:
    """单一架构的工作区镜像应用目标。"""

    arch: str
    artifact_id: str
    source_revision_id: str


@dataclass(frozen=True)
class AppliedEnvironment:
    """已应用的环境快照：修订号、资源配额与各架构镜像目标。"""

    revision_id: str
    resources: EnvironmentResources
    targets: tuple[EnvironmentTarget, ...]

    def resolve(self, arch):
        """解析指定架构的镜像目标；无可用镜像时抛冲突。"""
        for target in self.targets:
            if target.arch == arch:
                return target, self.resources
        raise WorkspaceConflictError("当前架构没有可用的工作区镜像")

    def publish(self, *, base_revision_id, revision_id, recipe, verified_artifacts,
                accepted_architectures, confirm_partial):
        """在修订一致的前提下发布新环境快照，合并已验证的构建结果。"""
        if self.revision_id != base_revision_id:
            raise WorkspaceConflictError("全局环境已更新，请重新确认")
        ready = set(verified_artifacts)
        selected = set(recipe.architectures)
        if not ready or not ready <= selected or ready != set(accepted_architectures):
            raise WorkspaceConflictError("可用的构建结果已变化")
        if ready != selected and confirm_partial is not True:
            raise WorkspaceConflictError("请确认仅应用构建成功的架构")
        targets = {item.arch: item for item in self.targets}
        for arch, artifact_id in verified_artifacts.items():
            targets[arch] = EnvironmentTarget(arch, artifact_id, revision_id)
        return AppliedEnvironment(revision_id, recipe.resources, tuple(targets[a] for a in sorted(targets)))
