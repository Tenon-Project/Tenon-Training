"""通过真实声明式 PG 与 RustFS 存储的完整 Runner 数据集交付测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import io
import json
import os
from time import monotonic
from urllib.request import urlopen
from uuid import uuid4
import tarfile

import boto3
import pytest
from django.test import override_settings
from src.apps.plugin.core.port_adapters import StoragePortAdapter
from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
from src.apps.plugin.ports.storage import StorageQuotaConfig
from src.plugin_sdk.context import _ObjectStorageApi

import training_core_test_factories as F
from test_guarded_owned_purge_db import _facts

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def real_storage(monkeypatch, tmp_path):
    """构造真实 RustFS 端点与配额受限存储适配器的测试夹具。

    Args:
        monkeypatch: pytest 猴子补丁夹具。
        tmp_path: pytest 临时目录，作为存储适配器的本地根。

    Yields:
        (插件宿主, boto3 S3 客户端, bucket 名) 三元组；缺少真实端点时跳过。
    """
    from src.apps.s3_storage import state
    endpoint = os.getenv("TEST_GUARDED_LOG_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("independent real RustFS fixture required")
    assert endpoint.startswith("http://127.0.0.1:")
    cfg = {"ENDPOINT":endpoint.removeprefix("http://"), "PUBLIC_ENDPOINT":endpoint,
           "SECURE":False, "PUBLIC_SECURE":False, "ACCESS_KEY":"fixture-root",
           "SECRET_KEY":"fixture-root-password", "BUCKET":"fixture-generic"}
    with override_settings(S3=cfg):
        state.mark_ok()
        plugin = F.bind_declared_worker_plugin(monkeypatch)
        plugin.plugin_id = "training-core"
        plugin.context.has_permission = lambda permission: permission in {
            "plugin.storage.read", "plugin.storage.write", "plugin.storage.delete"}
        plugin.context.storage = StoragePortAdapter(
            "training-core", str(tmp_path),
            quota_config=StorageQuotaConfig(10*1024**3,4*1024**3,
                ("application/octet-stream","application/json"),365))
        plugin.ctx.object_storage = _ObjectStorageApi(PluginCapabilityGateway(plugin, {}))
        client = boto3.client("s3", endpoint_url=endpoint,
             aws_access_key_id="fixture-root", aws_secret_access_key="fixture-root-password",
             region_name="us-east-1")
        yield plugin, client, cfg["BUCKET"]


def _native_fixture(project, client, bucket, *, count=761, omit_index=(), size=32_000):
    """构造原生目录形态的数据集版本：上传合成 blob 并写入清单对象。

    Args:
        project: 数据集所属项目。
        client: boto3 S3 客户端。
        bucket: 目标 bucket。
        count: 合成文件数量。
        omit_index: 不写入文件索引的序号集合（用于制造索引缺失）。
        size: 每个合成文件的内容字节数。

    Returns:
        (数据集版本, 路径到内容的期望映射) 元组。
    """
    from backend.services import dataset as ds
    version = F.make_dataset_version(project_id=project.id, created_by_id=7, version="native-test")
    rows, manifest_files, expected, blobs = [], [], {}, []
    model = F.get_model("DatasetFile")
    digester = sha256()
    for i in range(count):
        # 合成约 24.5MB 真实目录规模的字节，不含任何用户数据。
        path = f"Campus-native-directory/{'data.yaml' if i == 0 else f'train/images/{i:04d}.bin'}"
        prefix = (f"synthetic-{i:04d}-").encode()
        body = b"train: train/images\n" if i == 0 else (prefix * (size // len(prefix) + 1))[:size]
        digest = sha256(body).hexdigest()
        key = ds._cas_object_key(digest)
        expected[path] = body
        blobs.append((key,body))
        manifest_files.append({"path":path,"size_bytes":len(body),"blob_hash":digest,
            "mime_type":"application/octet-stream","content_type":"application/octet-stream","object_key":key})
        digester.update(path.encode()+b"\0"+str(len(body)).encode()+b"\0"+digest.encode()+b"\n")
        if i not in omit_index:
            rows.append(model(id=uuid4(),version_id=version.id,path=path,blob_hash=digest,size_bytes=len(body),
                mime_type="application/octet-stream",is_symlink=False,link_target="",idempotency_key=f"runner-fixture-{version.id}-{i}"))
    model.objects.bulk_create(rows)
    total = sum(map(len,expected.values()))
    manifest = {"format":"tenon.training.dataset.v1","project_id":str(project.id),
        "dataset_id":str(version.dataset_id),"version":version.version,"session_id":"fixture",
        "content_hash":digester.hexdigest(),"total_size_bytes":total,"files":manifest_files,"created_at":1}
    body = json.dumps(manifest,sort_keys=True,separators=(",",":")).encode()
    manifest_key = f"upload-manifests/{project.id}/{version.dataset_id}/{sha256(body).hexdigest()}/dataset-manifest.json"
    version.manifest_object_key=manifest_key;version.content_hash=digester.hexdigest();version.total_size_bytes=total
    version.save(update_fields=["manifest_object_key","content_hash","total_size_bytes"])
    def put(pair):
        key, payload = pair
        client.put_object(Bucket=bucket,Key=f"plugin/training-core/{key}",Body=payload,ContentType="application/octet-stream")
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(put, blobs+[(manifest_key,body)]))
    return version, expected


def test_complete_761_native_files_actual_pg_sdk_rustfs_tar_and_cache(real_storage, monkeypatch):
    """验证 761 个原生文件走真实 PG/SDK/RustFS 打包为 v3 tar 归档：预签名 URL 可下载、权限归一、二次请求命中缓存不再触发 compose。"""
    from backend.services import dataset as ds, job_query
    from backend.dtos import SchedulerServiceActor
    from backend.repositories.datasets import DatasetRepository
    plugin,client,bucket=real_storage
    project,_exp,job=_facts("queued")
    version, expected=_native_fixture(project,client,bucket)
    job.dataset_version_ids_json=[str(version.id)];job.save(update_fields=["dataset_version_ids_json"])
    actor=SchedulerServiceActor(user_id=0,username="scheduler")
    calls=[]
    from src.apps.plugin.core.port_adapters import StoragePortAdapter
    orig_compose=StoragePortAdapter.compose_object
    def compose(self, plugin_id, target_key, sources, **kwargs):
        assert all(source.size_bytes > 0 for source in sources)
        calls.append(("compose",len(sources)))
        return orig_compose(self,plugin_id,target_key,sources,**kwargs)
    monkeypatch.setattr(StoragePortAdapter,"compose_object",compose)
    pg = DatasetRepository(plugin.ctx.data)
    original_all=DatasetRepository.all
    def all_rows(self,model,filters=(),**kwargs):
        result=original_all(self,model,filters,**kwargs)
        if model=="DatasetFile": calls.append(("rows",len(result)))
        return result
    monkeypatch.setattr(DatasetRepository,"all",all_rows)
    # 真实的规划调用不得枚举文件或触碰对象存储。
    payload=job_query.api_job_get(actor,str(job.id),include_dataset_refs=False)
    assert payload["id"]==str(job.id) and not calls
    # 预埋真实的旧版归档格式，包含受限的文件模式。
    old_buffer=io.BytesIO()
    with tarfile.open(fileobj=old_buffer, mode="w") as old_archive:
        for path, content in expected.items():
            member=tarfile.TarInfo(path)
            member.mode=0o440
            member.size=len(content)
            old_archive.addfile(member,io.BytesIO(content))
    old_bytes=old_buffer.getvalue()
    archive_idx=ds._tar_archive_key(version)
    volume_key=archive_idx.removesuffix("index.json")+"volume-00000.tar"
    prefix="plugin/training-core/"
    manifest_digest=version.content_hash
    old_index={"format":"tenon.training.dataset.tar.v2","dataset_id":str(version.dataset_id),
        "content_hash":version.content_hash,"file_count":761,"manifest_sha256":manifest_digest,
        "volumes":[{"volume_index":0,"object_key_hint":"volume-00000.tar","object_key":volume_key,
            "file_count":761,"size_bytes":len(old_bytes),"sha256":sha256(old_bytes).hexdigest()}]}
    client.put_object(Bucket=bucket,Key=prefix+volume_key,Body=old_bytes,ContentType="application/octet-stream")
    client.put_object(Bucket=bucket,Key=prefix+archive_idx,Body=json.dumps(old_index).encode(),ContentType="application/json")
    start=monotonic()
    payload=job_query.api_job_get(actor,str(job.id))
    elapsed=monotonic()-start
    ref=payload["dataset_version_refs"][0]
    assert ref["archive_format"]=="tar" and ref["files"]==[]
    assert ref["content_hash"]==version.content_hash and ref["version_id"]==str(version.id)
    assert ("rows",761) in calls and any(c[0]=="compose" for c in calls)
    collected={}
    for index, volume in enumerate(ref["volumes"]):
        assert volume["volume_index"]==index
        assert volume["presigned_url"].startswith("http://127.0.0.1:")
        with urlopen(volume["presigned_url"],timeout=10) as response:
            body=response.read()
        assert len(body)==volume["size_bytes"] and sha256(body).hexdigest()==volume["sha256"]
        with tarfile.open(fileobj=io.BytesIO(body),mode="r:") as archive:
            for member in archive:
                assert member.isfile() and member.name not in collected
                assert member.mode == 0o644 and member.uid == member.gid == 0
                collected[member.name]=archive.extractfile(member).read()
    assert collected==expected
    assert len(collected)==761
    archive_idx=f"runner-archives/{version.dataset_id}/{version.content_hash}/index.json"
    index_data=json.loads(client.get_object(Bucket=bucket,Key="plugin/training-core/"+archive_idx)["Body"].read())
    assert index_data["format"]=="tenon.training.dataset.tar.v3"
    assert ref["volumes"][0]["sha256"]!=old_index["volumes"][0]["sha256"]
    assert index_data["file_count"]==761 and sum(x["file_count"] for x in index_data["volumes"])==761
    assert not any("_build-" in x["Key"] for x in client.list_objects_v2(Bucket=bucket,Prefix=f"plugin/training-core/runner-archives/{version.dataset_id}/").get("Contents",[]))
    before=len([x for x in calls if x[0]=="compose"])
    cached=job_query.api_job_get(actor,str(job.id))["dataset_version_refs"][0]
    assert [v["sha256"] for v in cached["volumes"]]==[v["sha256"] for v in ref["volumes"]]
    assert len([x for x in calls if x[0]=="compose"])==before
    print(f"native 761 complete archive {elapsed:.3f}s {sum(map(len,collected.values()))}B raw {len(ref['volumes'])} volume(s)")


def test_native_manifest_missing_repeat_wrong_scope_and_cap_reject(real_storage, monkeypatch):
    """验证清单缺失、重复版本、错误项目范围、文件数超限、索引不完整/重复及 blob 损坏/缺失均被拒绝且不产生归档。"""
    from backend.services import dataset as ds
    from backend.repositories.datasets import DatasetRepository
    from backend.dtos import SchedulerServiceActor
    plugin,client,bucket=real_storage
    project,_exp,_job=_facts()
    other,_exp2,_job2=_facts()
    version,_expected=_native_fixture(project,client,bucket,count=4,omit_index=(2,),size=32)
    actor=SchedulerServiceActor(user_id=0,username="scheduler")
    with pytest.raises(ds.IDORError):
        ds.build_runner_dataset_refs(actor,[str(version.id)],project_id=str(other.id))
    with pytest.raises(ds.IDORError):
        ds.build_runner_dataset_refs(actor,[str(version.id)])
    with pytest.raises(ds.ValidationError,match="清单"):
        ds.build_runner_dataset_refs(actor,[str(version.id)],project_id=str(project.id))
    version2,_expected2=_native_fixture(project,client,bucket,count=4,size=32)
    with monkeypatch.context() as m:
        m.setattr(ds,"_RUNNER_DATASET_MAX_FILES",3)
        with pytest.raises(ds.RunnerDatasetLimitError,match="文件数"):
            ds.build_runner_dataset_refs(actor,[str(version2.id)],project_id=str(project.id))
    with pytest.raises(ds.ValidationError,match="重复"):
        ds.build_runner_dataset_refs(actor,[str(version2.id), str(version2.id)],project_id=str(project.id))
    # 既有仓库的严格分页会拒绝重复页或不足页；这里在真实 DB count 之后
    # 模拟一个自相矛盾的结果。
    original=DatasetRepository.all
    def incomplete(self,model,*args,**kwargs):
        rows=original(self,model,*args,**kwargs)
        return rows[:-1] if model=="DatasetFile" else rows
    with monkeypatch.context() as m:
        m.setattr(DatasetRepository,"all",incomplete)
        with pytest.raises(ds.ValidationError,match="索引不完整"):
            ds.build_runner_dataset_refs(actor,[str(version2.id)],project_id=str(project.id))
    def repeated(self,model,*args,**kwargs):
        rows=original(self,model,*args,**kwargs)
        return (rows[0], *rows[:-1]) if model=="DatasetFile" else rows
    with monkeypatch.context() as m:
        m.setattr(DatasetRepository,"all",repeated)
        with pytest.raises(ds.RunnerDatasetIntegrityError,match="索引非法"):
            ds.build_runner_dataset_refs(actor,[str(version2.id)],project_id=str(project.id))
    direct=ds.build_runner_dataset_refs(actor,[str(version2.id)],project_id=str(project.id))
    assert len(direct[0]["files"])==4 and "volumes" not in direct[0]
    # 真实缺失的 blob 与同尺寸的损坏 blob 都不得生成 ready 索引。
    mpath=F.get_model("DatasetFile").objects.filter(version_id=version2.id).order_by("path").first()
    raw_key="plugin/training-core/"+ds._cas_object_key(mpath.blob_hash)
    client.put_object(Bucket=bucket,Key=raw_key,Body=b"X"*mpath.size_bytes)
    with monkeypatch.context() as m:
        m.setattr(ds,"_RUNNER_TAR_FILE_THRESHOLD",1)
        with pytest.raises(ds.ValidationError,match="摘要"):
            ds.build_runner_dataset_refs(actor,[str(version2.id)],project_id=str(project.id))
    assert not client.list_objects_v2(Bucket=bucket,Prefix=f"plugin/training-core/runner-archives/{version2.dataset_id}/").get("Contents")
    client.put_object(Bucket=bucket,Key=raw_key,Body=_expected2[mpath.path])
    version3,_expected3=_native_fixture(project,client,bucket,count=3,size=37)
    missing=F.get_model("DatasetFile").objects.filter(version_id=version3.id).order_by("path").last()
    client.delete_object(Bucket=bucket,Key="plugin/training-core/"+ds._cas_object_key(missing.blob_hash))
    with monkeypatch.context() as m:
        m.setattr(ds,"_RUNNER_TAR_FILE_THRESHOLD",1)
        with pytest.raises(ds.RunnerDatasetIntegrityError,match="缺失或大小"):
            ds.build_runner_dataset_refs(actor,[str(version3.id)],project_id=str(project.id))
    assert not client.list_objects_v2(Bucket=bucket,Prefix=f"plugin/training-core/runner-archives/{version3.dataset_id}/").get("Contents")


def test_scheduler_identity_metadata_only_and_per_job_limit_isolation(real_storage, monkeypatch):
    """验证调度器身份解析只取任务元数据、超限任务仅自身进入失败队列而无关任务正常准备、失败条目经持久化终态路径结算且不触碰存储。"""
    from backend.services import dataset as ds, job_query
    from backend.dtos import SchedulerServiceActor
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningConfig,plan_scheduler_cycle
    from backend.scheduler.services.scheduler_preparation_v3 import prepare_planned_single_entries
    from backend.scheduler.services.scheduler_tick_v3 import AuthoritativeSingleNodeJob,RunnerSelection
    from datetime import datetime,timezone
    plugin,client,bucket=real_storage
    project,_exp,bad=_facts("queued")
    project2,_exp2,good=_facts("queued")
    version,_expected=_native_fixture(project,client,bucket,count=4,size=32)
    bad.dataset_version_ids_json=[str(version.id)];bad.save(update_fields=["dataset_version_ids_json"])
    monkeypatch.setattr(ds,"_RUNNER_DATASET_MAX_FILES",3)
    actor=SchedulerServiceActor(user_id=0,username="scheduler")
    repository=SchedulerDataRepository(plugin.ctx.data)
    b=repository.enqueue_queue_entry(job_id=str(bad.id),priority=20)
    g=repository.enqueue_queue_entry(job_id=str(good.id),priority=10)
    calls=[]
    def core(name,**kwargs):
        assert name=="training.job.get"
        calls.append((kwargs["job_id"],kwargs.get("include_dataset_refs",True)))
        return job_query.api_job_get(actor,**kwargs)
    adapter=SchedulerHostAdapterV3(plugin,repository,call_training_core=core)
    assert adapter.resolve_candidate_identity(str(bad.id)).project_id==str(project.id)
    assert calls==[(str(bad.id),False)]
    planning=plan_scheduler_cycle(repository,now=g.submitted_at,
        config=SchedulerPlanningConfig(aging=None,fair_share=None,dispatch_limit=2,waiting_scan_limit=2),
        resolve_fair_share_job_identity=adapter.resolve_fair_share_identity,
        resolve_candidate_identity=adapter.resolve_candidate_identity)
    # 真实任务 API 在容量与 Runner 选择之前执行；只有坏任务会失败。
    # 本夹具不触碰真实 GPU 或远程进程。
    def resolve(job_id):
        payload=adapter._job_payload(job_id)
        assert payload["id"]==str(good.id)
        return AuthoritativeSingleNodeJob(
            job_id=job_id,project_id=str(good.project_id),job_version=int(payload["version"]),
            state="queued",runner_kind="venv",gpu_count=1,gpu_vendor="cpu",
            min_gpu_memory_bytes=0,online_node_uuids=("node-a",),gpu_request_kind="cpu")
    batch=prepare_planned_single_entries(planning,repository,resolve_job=resolve,
        resolve_runner=lambda job: RunnerSelection(job.job_id,"venv","training-runner-venv"))
    assert len(batch.failures)==1 and batch.failures[0].candidate.job_id==str(bad.id)
    assert batch.failures[0].error_code=="dataset_dispatch_limit"
    assert batch.failures[0].entry.last_error=="dataset_dispatch_limit"
    assert (str(good.id),True) in calls
    assert len(batch.outcomes)==1 and batch.outcomes[0].status=="prepared"
    assert batch.outcomes[0].intent.job_id==str(good.id)
    assert repository.get_queue_entry_by_job(str(good.id)).state=="allocating"
    # 仅通过真实持久化队列终态路径消费被拒绝的候选；
    # 无关的已准备 CPU 条目保持不动。
    from backend.scheduler.services.scheduler_preparation_v3 import SchedulerPreparationBatch,SchedulerPreparationCounts
    from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
    failed=batch.failures[0]
    isolated=SchedulerPreparationBatch((failed.candidate,), (failed,), SchedulerPreparationCounts(1,0,0,0,0,0,1))
    core_calls=[]
    deliver_prepared_single_entries(isolated,repository,
        build_envelope=lambda _intent: pytest.fail("invalid dataset must not launch"),
        deliver_core=lambda name,payload:core_calls.append((name,payload)),
        deliver_runner=lambda *_args:pytest.fail("invalid dataset must not dispatch"))
    assert [name for name,_ in core_calls]==["training.job.update_state","training.budget.settle"]
    assert "数据集" in core_calls[0][1]["failure_reason"]
    assert repository.get_queue_entry_by_job(str(bad.id)).state=="done"
    assert repository.get_queue_entry_by_job(str(good.id)).state=="allocating"



def test_actual_loaded_sandbox_api_builds_first_tar(real_storage):
    """验证真实注册的宿主沙箱 API 在不多授 SDK 能力的前提下成功构建首个 tar 归档。"""
    from src.apps.plugin.core.manager import plugin_manager
    plugin,client,bucket=real_storage
    project,_exp,job=_facts("queued")
    version,expected=_native_fixture(project,client,bucket,count=513,size=256)
    job.dataset_version_ids_json=[str(version.id)];job.save(update_fields=["dataset_version_ids_json"])
    registry=plugin_manager.registry
    actor={"user_id":0,"service_caller_plugin_id":"training-scheduler"}
    result=registry.call_plugin_api("training-core","training-core","training.job.get",
        actor_context=actor,job_id=str(job.id))
    ref=result["dataset_version_refs"][0]
    assert ref["archive_format"]=="tar" and not ref["files"]
    got={}
    for volume in ref["volumes"]:
        with urlopen(volume["presigned_url"],timeout=10) as response:
            content=response.read()
        assert len(content)==volume["size_bytes"] and sha256(content).hexdigest()==volume["sha256"]
        with tarfile.open(fileobj=io.BytesIO(content),mode="r:") as archive:
            for member in archive:
                got[member.name]=archive.extractfile(member).read()
    assert got==expected and len(got)==513
