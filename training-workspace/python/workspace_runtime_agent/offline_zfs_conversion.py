"""离线、带日志的命名 Docker 卷到原生单工作区 ZFS Dataset 的迁移。

只切换已停止 Runtime Agent 的节点本地物理记录；Panel 的逻辑资源与卷引用保持不变。
旧的命名卷绝不会被删除，候选 dataset 也绝不会被递归删除。只要还有未完成的迁移日志，
常规 Agent 启动就会被阻断。
"""
from __future__ import annotations

import hashlib
import json
import os
import errno
import re
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .managed_volume_backend import ManagedVolumeBackendError, _atomic_json, _secure_directory, _tree_inventory
from .managed_volume_contracts import ManagedVolumeGeometry, ManagedVolumeLayout, ManagedVolumeRecord
from .offline_volume_conversion import NamedVolumeCopier, OfflineVolumeConverter

# 后端标识、清单摘要形态，以及迁移状态机的终态集合与全部合法阶段。
_BACKEND = "zfs_dataset"
_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_FINAL = frozenset({"finalized", "rolled_back"})
_STAGES = frozenset({"copying", "verified", "switched", *_FINAL})


def _attrs(root: Path, paths: tuple[str, ...]) -> dict[str, tuple[tuple[str, str], ...]]:
    """在不泄漏内容的前提下为扩展属性取哈希（含以 XAttr 暴露的 POSIX ACL）。

    属性值本身绝不进入迁移日志或标准输出。权限或读取失败一律判定校验不通过；只有
    文件系统明确返回 ENOTSUP/EOPNOTSUPP 时，才把不支持的 XAttr 接口视为空集合。

    Args:
        root: 目录树的根路径。
        paths: 相对根路径的条目清单。

    Returns:
        相对路径到 ((属性名, 属性值 SHA-256), ...) 的映射，仅含有属性的条目。

    Raises:
        ManagedVolumeBackendError: 平台缺少 XAttr 能力、读取失败、属性数量或总
            字节数越界。
    """
    if not callable(getattr(os, "listxattr", None)) or not callable(getattr(os, "getxattr", None)):
        raise ManagedVolumeBackendError("offline ZFS verification requires Linux extended-attribute support")
    values = {}
    size = 0
    for relative in paths:
        path = root / relative
        try:
            names = sorted(os.listxattr(path, follow_symlinks=False))
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise ManagedVolumeBackendError("offline migration extended-attribute read failed") from exc
            names = []
        if len(names) > 1024:
            raise ManagedVolumeBackendError("offline migration extended-attribute count exceeds bound")
        pairs = []
        for name in names:
            try:
                raw = os.getxattr(path, name, follow_symlinks=False)
            except OSError as exc:
                raise ManagedVolumeBackendError("offline migration extended-attribute read failed") from exc
            size += len(raw) + len(name)
            if size > 64 * 1024 * 1024:
                raise ManagedVolumeBackendError("offline migration extended-attribute inventory exceeds bound")
            pairs.append((name, hashlib.sha256(raw).hexdigest()))
        if pairs:
            values[relative] = tuple(pairs)
    return values


def verify_migration_trees(source: Path, target: Path, geometry: ManagedVolumeGeometry) -> str:
    """比对内容、归属、模式与时间、符号/硬链接以及扩展属性。

    在隔离助手内执行，因此运行于受限解释器与只读挂载之下。

    Args:
        source: 源目录（命名卷挂载点）。
        target: 目标目录（候选 dataset 只读挂载点）。
        geometry: 用于限制清单规模的字节与 inode 上限。

    Returns:
        树清单与扩展属性联合清单的 SHA-256 摘要。

    Raises:
        ManagedVolumeBackendError: 两棵目录树清单不一致，或扩展属性不一致。
    """
    kwargs = dict(maximum_bytes=geometry.bytes_logical_limit,
                  maximum_inodes=geometry.inodes_logical_limit, manifest=True)
    _, expected = _tree_inventory(source, **kwargs)
    _, actual = _tree_inventory(target, **kwargs)
    if expected != actual:
        raise ManagedVolumeBackendError("offline ZFS candidate differs from named source")
    paths = tuple(sorted(expected))
    expected_attrs = _attrs(source, paths)
    actual_attrs = _attrs(target, paths)
    if expected_attrs != actual_attrs:
        raise ManagedVolumeBackendError("offline ZFS candidate extended attributes differ")
    encoded = json.dumps({"tree": expected, "xattrs": expected_attrs}, sort_keys=True,
                         ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class ZfsNamedVolumeCopier(NamedVolumeCopier):
    """在一个独立的只读助手里同时比对源卷与候选 dataset。

    校验前后各做一次 assert_source，确保整个比对过程中命名卷内容未被改动。
    """

    def verify(self, old: ManagedVolumeRecord, target: Path) -> str:
        """在只读助手容器内比对源卷与候选 dataset，并返回清单摘要。

        Args:
            old: 源命名卷的物理记录。
            target: 候选 dataset 在宿主上的挂载路径。

        Returns:
            清单与扩展属性联合摘要（64 位十六进制）。

        Raises:
            ManagedVolumeBackendError: 目标路径非法、助手执行失败、输出摘要形态
                非法，或源卷在比对前后发生变化。
        """
        self.assert_source(old)
        if (not target.is_absolute() or "," in str(target)
                or any(ch.isspace() for ch in str(target)) or target.is_symlink()):
            raise ManagedVolumeBackendError("offline migration target path is invalid")
        script = (
            "from pathlib import Path; from workspace_runtime_agent.offline_zfs_conversion import verify_migration_trees; "
            "from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry; "
            f"print(verify_migration_trees(Path('/source'),Path('/target'),ManagedVolumeGeometry({old.bytes_logical_limit},{old.inodes_logical_limit})))"
        )
        result = self.runner.run((self.docker, "run", "--rm", "--pull=never", "--network=none",
            "--read-only", "--cap-drop=ALL", "--cap-add=DAC_OVERRIDE",
            "--security-opt=no-new-privileges:true",
            "--mount", f"type=volume,src={self.manager.name(old)},dst=/source,readonly,volume-nocopy",
            "--mount", f"type=bind,src={target},dst=/target,readonly",
            self.image, "python3", "-c", script), timeout=120)
        digest = result.stdout.strip()
        self.assert_source(old)
        if result.returncode or _DIGEST.fullmatch(digest) is None:
            raise ManagedVolumeBackendError("offline ZFS readonly verification failed; both copies preserved")
        return digest


def _backend(record):
    """读取记录的存储后端标识，缺失时返回空串。"""
    return getattr(record, "storage_backend", "") or ""


def _detached(record):
    """判断记录是否处于已卸载的静止态：已格式化、无写入代次、无 loop 设备且非只读。"""
    return (record.state == "formatted" and record.writer_epoch == 0
            and not record.loop_device and not record.read_only)


def _same_record(left, right):
    """比较两份物理记录是否指向同一份不变事实。

    物理身份、几何与代次必须完全一致；只有记录用的墙钟时间允许不同，它既不是用户
    数据变化也不是归属变化。

    Args:
        left: 待比较的左侧记录。
        right: 待比较的右侧记录。

    Returns:
        忽略 updated_at 后两份记录的 JSON 完全相同则返回 True。
    """
    a, b = left.to_json(), right.to_json()
    a.pop("updated_at", None)
    b.pop("updated_at", None)
    return a == b


class OfflineZfsVolumeConverter(OfflineVolumeConverter):
    """把准备、切换、校验与终结收敛为每个工作区一笔离线事务。

    manager 必须是宿主专属的 ZfsDatasetManager 或其受限 Unix 客户端，只能对记录
    自己拥有的那个子 dataset 执行创建、挂载与删除。
    """

    def __init__(self, layout: ManagedVolumeLayout, copier: ZfsNamedVolumeCopier, manager):
        """绑定目录布局、复制器与 dataset 管理器，并准备迁移日志根目录。

        Args:
            layout: 受管卷的目录布局。
            copier: 只读校验用的命名卷复制器。
            manager: 宿主侧 ZFS dataset 管理器或其受限客户端。

        Raises:
            ManagedVolumeBackendError: 日志根目录不安全。
        """
        self.layout = layout
        self.copier = copier
        self.manager = manager
        self.root = layout.control_root / "named-to-zfs"
        _secure_directory(self.root)

    def _journal(self, workspace_id):
        """读取并严格校验该工作区的离线迁移日志。

        Args:
            workspace_id: 目标工作区 ID。

        Returns:
            校验通过的日志字典；该工作区尚无日志时返回 None。

        Raises:
            ManagedVolumeBackendError: schema 版本、阶段、字段集合、记录形态或
                已校验清单摘要不合规。
        """
        raw = super()._journal(workspace_id)
        if raw is None:
            return None
        stage = raw.get("stage")
        if (raw.get("schema_version") != 1 or raw.get("workspace_id") != workspace_id
                or stage not in _STAGES or set(raw) - {"schema_version", "workspace_id", "stage",
                    "original", "candidate", "manifest_sha256", "finalized_at"}):
            raise ManagedVolumeBackendError("offline ZFS migration journal is invalid")
        try:
            original = ManagedVolumeRecord.from_json(raw["original"])
            candidate = ManagedVolumeRecord.from_json(raw["candidate"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ManagedVolumeBackendError("offline ZFS migration journal record is invalid") from exc
        if (original.workspace_id != workspace_id or candidate.workspace_id != workspace_id
                or original.volume_id == candidate.volume_id or _backend(candidate) != _BACKEND
                or _backend(original) not in ("", "named", "docker_named", "legacy")
                or not _detached(original) or not _detached(candidate)
                or candidate.geometry != original.geometry
                or candidate.uid != original.uid or candidate.gid != original.gid):
            raise ManagedVolumeBackendError("offline ZFS migration journal identity differs")
        if stage in {"verified", "switched", "finalized"} and not _DIGEST.fullmatch(str(raw.get("manifest_sha256", ""))):
            raise ManagedVolumeBackendError("offline ZFS migration journal has no verified manifest")
        return raw

    def _require_named_source(self, old):
        """确认 old 是可用于本次转换的、已停止的命名卷。

        Args:
            old: 源命名卷的物理记录。

        Raises:
            ManagedVolumeBackendError: 记录未处于静止态、后端不是命名卷、镜像文件
                仍残留，或存在未完成的替换/扩容日志。
        """
        image_path = self.layout.image_path(old.volume_id)
        if (not _detached(old) or _backend(old) not in ("", "named", "docker_named", "legacy")
                or image_path.exists() or image_path.is_symlink()):
            raise ManagedVolumeBackendError("offline ZFS conversion only accepts stopped named volumes")
        for filename in ("replacement.json", "zfs-resize.json"):
            replacement = self.layout.state_path(old.workspace_id) / filename
            if replacement.exists() or replacement.is_symlink():
                raise ManagedVolumeBackendError("offline source has an unfinished resize journal")
        self.copier.assert_source(old)

    def _inspect_detached(self, candidate):
        """检查候选 dataset 确实处于未挂载状态，并返回其状态字典。

        Args:
            candidate: 候选 dataset 的物理记录。

        Returns:
            管理器返回的 dataset 状态字典。

        Raises:
            ManagedVolumeBackendError: 状态不可读或 dataset 仍处于挂载状态。
        """
        state = self.manager.inspect(candidate)
        if not isinstance(state, dict) or state.get("mounted") is not False:
            raise ManagedVolumeBackendError("offline ZFS candidate is not safely detached")
        return state

    def _record_map(self):
        """汇总全部物理记录，并要求每份迁移日志都能对应到一条真实记录。

        Returns:
            工作区 ID 到物理记录的映射。

        Raises:
            ManagedVolumeBackendError: 存在没有匹配物理记录的孤儿日志，或某份日志
                自身校验失败。
        """
        result = {r.workspace_id:r for r in self._records()}
        for path in self.root.glob("*.json"):
            if path.stem not in result:
                raise ManagedVolumeBackendError("offline ZFS journal has no matching physical record")
            self._journal(path.stem)
        return result

    def _start_candidate(self, previous):
        """创建（或从上次中断处回收后重建）候选 dataset。

        Args:
            previous: 候选 dataset 的物理记录。

        Raises:
            ManagedVolumeBackendError: 管理器拒绝回收、创建或卸载操作。
        """
        # 先落定确定性的日志身份，再做任何物理创建。如果这个精确的候选已因上次
        # 拷贝中断而存在，则在管理器确认标记与无后代 dataset 之后，只回收它自己
        # 拥有的那个子 dataset。
        if self.manager.exists(previous):
            state = self.manager.inspect(previous)
            if state.get("mounted") is True:
                self.manager.detach(previous)
            self._inspect_detached(previous)
            self.manager.delete(previous)
        self.manager.create(previous)
        self._inspect_detached(previous)

    def _verify(self, old, candidate, expected_digest=None):
        """以只读挂载对同一 dataset 做双重校验，并确认清单摘要一致。

        Args:
            old: 源命名卷的物理记录。
            candidate: 候选 dataset 的物理记录。
            expected_digest: 期望的清单摘要；给出时用于检测候选自拷贝后是否被改动。

        Returns:
            本次计算出的清单摘要（64 位十六进制）。

        Raises:
            ManagedVolumeBackendError: 源卷不合规、候选挂载路径不符、宿主侧校验或
                助手校验失败、摘要形态非法，或摘要与期望值不一致。
        """
        self._require_named_source(old)
        self._inspect_detached(candidate)
        try:
            target = self.manager.attach(candidate, read_only=True)
            if target != self.layout.mount_path(candidate.workspace_id):
                raise ManagedVolumeBackendError("offline ZFS candidate mount path differs")
            # 宿主侧独立检查与助手侧只读挂载共同守护同一个 dataset。
            self.manager.verify(candidate, read_only=True)
            digest = self.copier.verify(old, target)
            if not _DIGEST.fullmatch(str(digest)):
                raise ManagedVolumeBackendError("offline ZFS candidate manifest is invalid")
            if expected_digest is not None and digest != expected_digest:
                raise ManagedVolumeBackendError("offline ZFS candidate changed since copy; both copies preserved")
        finally:
            # 助手崩溃后不得留下可写或仍挂载的候选。
            state = self.manager.inspect(candidate)
            if state.get("mounted") is True:
                self.manager.detach(candidate)
        self._inspect_detached(candidate)
        return digest

    def prepare_one(self, current):
        """推进单个工作区的迁移事务：建候选、拷贝、校验、切换记录。

        Args:
            current: 该工作区当前的物理记录。

        Returns:
            already_native、finalized 或 switched 三种结论之一。

        Raises:
            ManagedVolumeBackendError: 已回滚、已终结但记录不符、当前记录与事务
                不匹配、源卷不合规，或任一拷贝/挂载/校验步骤失败。
        """
        wid = current.workspace_id
        journal = self._journal(wid)
        if journal is None and _backend(current) == _BACKEND:
            if not _detached(current):
                raise ManagedVolumeBackendError("native ZFS record is not stopped")
            self._inspect_detached(current)
            return "already_native"
        if journal is None:
            self._require_named_source(current)
            new_id = str(uuid4())
            candidate = replace(current, volume_id=new_id, image_name=f"{new_id}.img",
                                storage_backend=_BACKEND, updated_at=int(time.time()))
            journal = {"schema_version":1, "workspace_id":wid, "stage":"copying",
                       "original":current.to_json(), "candidate":candidate.to_json()}
            self._write(wid,journal)
        old = ManagedVolumeRecord.from_json(journal["original"])
        candidate = ManagedVolumeRecord.from_json(journal["candidate"])
        stage = journal["stage"]
        if stage == "rolled_back":
            raise ManagedVolumeBackendError("offline ZFS migration rolled back; review retained candidate/journal before new conversion")
        if stage == "finalized":
            if not _same_record(current,candidate):
                raise ManagedVolumeBackendError("finalized ZFS record differs; never restore stale named source")
            # 已终结的工作区之后仍可能有合法的内容变化，这里只确认它未挂载。
            self._inspect_detached(current)
            return "finalized"
        if not _same_record(current,old) and not (stage in ("verified","switched") and _same_record(current,candidate)):
            raise ManagedVolumeBackendError("offline ZFS current record does not match its transaction")
        self._require_named_source(old)
        if stage == "copying":
            self._start_candidate(candidate)
            try:
                target = self.manager.attach(candidate, read_only=False)
                if target != self.layout.mount_path(wid):
                    raise ManagedVolumeBackendError("offline ZFS writable mount path differs")
                self.manager.verify(candidate, read_only=False)
                first_digest = self.copier.copy(old, target)
                if not _DIGEST.fullmatch(str(first_digest)):
                    raise ManagedVolumeBackendError("offline ZFS copy result invalid")
            finally:
                state = self.manager.inspect(candidate)
                if state.get("mounted") is True:
                    self.manager.detach(candidate)
            self._inspect_detached(candidate)
            # 拷贝完成后把目标以只读重新挂载，并重读源卷。与旧的 ext4 块拷贝哈希
            # 不同，这里的摘要包含扩展属性。
            digest = self._verify(old,candidate)
            journal = {**journal, "stage":"verified", "manifest_sha256":digest}
            self._write(wid,journal)
        # 从「记录已切换但日志尚未 fsync」处恢复：先按摘要重新校验同一对不可变
        # 的源/候选，再重放同一份记录切换。
        self._verify(old,candidate,journal["manifest_sha256"])
        _atomic_json(self._record_path(wid),candidate.to_json(),mode=0o600)
        self._write(wid,{**journal,"stage":"switched"})
        return "switched"

    def prepare_all(self):
        """先全量前置校验源卷，再逐个推进 prepare_one。

        Returns:
            工作区 ID 到 prepare_one 结论的映射。

        Raises:
            ManagedVolumeBackendError: 助手未确认离线，或任一源卷不合规。
        """
        self.copier.assert_offline()
        records = self._record_map()
        # 在启动任何新候选之前，先拒绝 ext4、异种或仍在使用的源卷。
        for wid,current in records.items():
            journal=self._journal(wid)
            if journal is None:
                if _backend(current) != _BACKEND:
                    self._require_named_source(current)
                else:
                    self._inspect_detached(current)
            elif journal["stage"] not in _FINAL:
                self._require_named_source(ManagedVolumeRecord.from_json(journal["original"]))
        return {wid:self.prepare_one(record) for wid,record in records.items()}

    def finalize_all(self):
        """在全部数据都已核验后，统一写入终结时间戳。

        Returns:
            工作区 ID 到 finalized 或 already_native 的映射。

        Raises:
            ManagedVolumeBackendError: 存在未切换的命名源、未完成 prepare、候选
                记录在终结前发生变化，或复核校验失败。
        """
        self.copier.assert_offline()
        records=self._record_map()
        pending=[]
        for wid,current in records.items():
            journal=self._journal(wid)
            if journal is None:
                if _backend(current) != _BACKEND:
                    raise ManagedVolumeBackendError("every named source must be verified and switched before finalize")
                self._inspect_detached(current)
                continue
            if journal["stage"] not in ("switched","finalized"):
                raise ManagedVolumeBackendError("offline ZFS migration requires prepare before finalize")
            candidate=ManagedVolumeRecord.from_json(journal["candidate"])
            if not _same_record(current,candidate):
                raise ManagedVolumeBackendError("offline ZFS candidate record changed before finalize")
            if journal["stage"]=="switched":
                old=ManagedVolumeRecord.from_json(journal["original"])
                self._verify(old,candidate,journal["manifest_sha256"])
                pending.append((wid,journal))
            else:
                self._inspect_detached(candidate)
        # 第一次写提交戳之前，全部数据都已核验完毕。中断后只写了一部分时间戳的
        # 情况，只能用 resume-finalize 续做，绝不能回滚。
        for wid,journal in pending:
            self._write(wid,{**journal,"stage":"finalized","finalized_at":int(time.time())})
        return {wid:"finalized" if self._journal(wid) else "already_native" for wid in records}

    def rollback_all(self):
        """把物理记录切回源命名卷，并把日志标记为已回滚。

        Returns:
            工作区 ID 到 rolled_back 的映射，仅含本次真正回滚的工作区。

        Raises:
            ManagedVolumeBackendError: 已有工作区终结完成（此时源卷可能已过期，
                不允许恢复），或记录与事务不匹配、源卷不合规、复核校验失败。
        """
        self.copier.assert_offline()
        records=self._record_map()
        journals={wid:self._journal(wid) for wid in records}
        if any(j and j["stage"]=="finalized" for j in journals.values()):
            raise ManagedVolumeBackendError("finalized ZFS migration cannot restore a potentially stale named source")
        pending=[]
        for wid,journal in journals.items():
            if not journal or journal["stage"]=="rolled_back":
                continue
            old=ManagedVolumeRecord.from_json(journal["original"])
            candidate=ManagedVolumeRecord.from_json(journal["candidate"])
            if not _same_record(records[wid],old) and not (
                    journal["stage"] in ("verified","switched") and _same_record(records[wid],candidate)):
                raise ManagedVolumeBackendError("offline ZFS rollback record differs")
            self._require_named_source(old)
            if journal["stage"] in ("verified","switched"):
                self._verify(old,candidate,journal["manifest_sha256"])
            elif self.manager.exists(candidate):
                # 中断且未校验的候选以未挂载状态保留供检查；这里只触碰它自己
                # 日志所归属的那个精确 dataset。
                state=self.manager.inspect(candidate)
                if state.get("mounted") is True:
                    self.manager.detach(candidate)
                self._inspect_detached(candidate)
            pending.append((wid,journal,old))
        for wid,journal,old in pending:
            _atomic_json(self._record_path(wid),old.to_json(),mode=0o600)
            self._write(wid,{**journal,"stage":"rolled_back"})
        return {wid:"rolled_back" for wid,_,_ in pending}
