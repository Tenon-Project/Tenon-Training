"""离线转换日志、物理记录切换及源卷保护回归。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest


def _fixture(tmp_path):
    """搭建离线转换器的测试环境：持久记录、只读源卷与假后端。

    Args:
        tmp_path: pytest 临时目录，用作数据根。

    Returns:
        转换器、拷贝器、旧记录与只读源目录的四元组。
    """
    from workspace_runtime_agent.managed_volume_backend import _atomic_json, _copy_managed_tree, ManagedVolumeBackendError
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout, ManagedVolumeRecord
    from workspace_runtime_agent.offline_volume_conversion import OfflineVolumeConverter
    wid, vid = str(uuid4()), str(uuid4())
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "host")
    for path in (layout.image_root, layout.state_path(wid), layout.control_root):
        path.mkdir(parents=True)
    old = ManagedVolumeRecord.from_json(dict(schema_version=2, format_version="managed-volume.v1", workspace_id=wid,
        volume_id=vid, image_name=f"{vid}.img", mount_name=wid, bytes_logical_limit=32*1024**2,
        inodes_logical_limit=2048, uid=0, gid=0, writer_epoch=0, loop_device="", read_only=False, state="formatted", updated_at=1))
    _atomic_json(layout.state_path(wid) / "volume.json", old.to_json(), mode=0o600)
    source = tmp_path / "readonly-source"
    source.mkdir()
    (source / "data").write_bytes(b"protected-named-source")

    class Copier:
        """假拷贝器：校验源卷身份与内容未被篡改，可按需注入拷贝中断。"""

        fail = False
        def assert_offline(self): pass
        def assert_source(self, record):
            """断言待转换记录的卷身份正确，且只读源内容仍为原始保护数据。"""
            assert record.volume_id == old.volume_id and (source / "data").read_bytes() == b"protected-named-source"
        def copy(self, record, target):
            """先校验源卷，再按需抛出中断错误或执行受配额约束的目录拷贝。"""
            self.assert_source(record)
            if self.fail:
                raise ManagedVolumeBackendError("copy interrupted")
            return _copy_managed_tree(source, target, geometry=record.geometry)

    # 模拟块设备的物理文件/挂载动作，仅测试持久迁移记录；真实 loop 与命名卷另有 Linux 隔离验收。
    class FakeBackend:
        """假卷后端：以内存记录模拟 attach/detach/删除，只验证持久迁移记录。"""

        def __init__(self, staging): self.staging, self.record = staging, None
        def read_record(self, workspace): return self.record
        def attach(self, **kwargs):
            """挂载候选卷：生成新卷号并写入暂存镜像与挂载点，返回含挂载路径的对象。"""
            from types import SimpleNamespace
            aid = str(uuid4())
            self.record = replace(old, volume_id=aid, image_name=f"{aid}.img", state="ready", writer_epoch=1, loop_device="/dev/loop7")
            self.staging.image_path(aid).write_bytes(b"verified-candidate-blocks")
            mount = self.staging.mount_path(wid)
            mount.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(mount_path=mount)
        def detach(self, workspace, *, writer_epoch):
            """卸载候选卷：把记录复位为 formatted 状态并清空 loop 设备。"""
            self.record = replace(self.record, state="formatted", writer_epoch=0, loop_device="")
        def current_writer(self, workspace): return None
        def delete_volume(self, workspace, *, expected_volume_id):
            """按期望卷号删除暂存镜像文件并清空当前记录。"""
            self.staging.image_path(expected_volume_id).unlink()
            self.record = None

    copier = Copier()
    converter = OfflineVolumeConverter(layout, copier)
    staging = ManagedVolumeLayout.from_data_root(converter.root / wid)
    staging.image_root.mkdir(parents=True)
    fake = FakeBackend(staging)
    converter._staging = lambda _workspace: (staging, fake)
    return converter, copier, old, source


def test_unverified_conversion_keeps_source_and_blocks_agent(tmp_path):
    """验证转换中断时源卷保持不变，未完结转换阻断 Agent 启动，回滚后恢复原卷。"""
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError
    from workspace_runtime_agent.offline_volume_conversion import assert_no_unfinished_conversion
    converter, copier, old, source = _fixture(tmp_path)
    copier.fail = True
    with pytest.raises(ManagedVolumeBackendError, match="interrupted"):
        converter.prepare_all()
    assert converter._records()[0].volume_id == old.volume_id
    with pytest.raises(ManagedVolumeBackendError, match="finalize or rollback"):
        assert_no_unfinished_conversion(converter.layout.control_root)
    assert converter.rollback_all()[old.workspace_id] == "rolled_back"
    assert converter._records()[0].volume_id == old.volume_id
    assert (source / "data").read_bytes() == b"protected-named-source"


def test_offline_swapped_journal_resume_and_explicit_rollback(tmp_path):
    """验证 switched 日志缺失时重放只确认同一候选卷，显式回滚后回到旧卷且候选镜像保留。"""
    converter, _copier, old, source = _fixture(tmp_path)
    wid = old.workspace_id
    assert converter.prepare_all()[wid] == "switched"
    candidate = converter._records()[0]
    assert candidate.volume_id != old.volume_id
    # 模拟物理记录已写入、switched 日志尚未落盘时中断；重放只确认同一候选。
    journal = converter._journal(wid)
    converter._write(wid, {**journal, "stage": "verified"})
    assert converter.prepare_all()[wid] == "switched"
    assert converter._records()[0].volume_id == candidate.volume_id
    assert converter.rollback_all()[wid] == "rolled_back"
    assert converter._records()[0].volume_id == old.volume_id
    assert converter.layout.image_path(candidate.volume_id).is_file()
    assert (source / "data").read_bytes() == b"protected-named-source"


def test_finalized_conversion_never_restores_stale_named_copy(tmp_path):
    """验证转换完结后禁止回滚，不会把过期的具名副本恢复回来。"""
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError
    from workspace_runtime_agent.offline_volume_conversion import assert_no_unfinished_conversion
    converter, _copier, old, source = _fixture(tmp_path)
    assert converter.prepare_all()[old.workspace_id] == "switched"
    assert converter.finalize_all()[old.workspace_id] == "finalized"
    assert_no_unfinished_conversion(converter.layout.control_root)
    with pytest.raises(ManagedVolumeBackendError, match="finalized"):
        converter.rollback_all()
    assert converter._records()[0].volume_id != old.volume_id
    assert (source / "data").read_bytes() == b"protected-named-source"


def test_named_copy_uses_read_only_source_and_owned_volume(tmp_path):
    """验证具名卷拷贝以只读方式挂载源卷、禁网且不提权，目标为自有目录绑定挂载。"""
    from workspace_runtime_agent.managed_volume_backend import DockerCommandResult
    from workspace_runtime_agent.offline_volume_conversion import NamedVolumeCopier
    _converter, _copier, old, _source = _fixture(tmp_path)
    copier = NamedVolumeCopier("/usr/bin/docker", "registry.example.com/agent@sha256:" + "a" * 64)
    calls = []
    class Runner:
        def run(self, argv, *, timeout):
            calls.append(argv)
            return DockerCommandResult(0, "b" * 64 if argv[1] == "run" else "", "")
    copier.runner = Runner()
    copier.manager.verify = lambda record: None
    assert copier.copy(old, tmp_path / "candidate") == "b" * 64
    argv = calls[-1]
    assert f"type=volume,src=sm-ws-volume-{old.volume_id},dst=/source,readonly,volume-nocopy" in argv
    assert "--network=none" in argv and "--cap-add=SYS_ADMIN" not in argv
    assert f"type=bind,src={tmp_path / 'candidate'},dst=/target" in argv
