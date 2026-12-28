"""数据集分支/标签删除的审批门控、事务内冲突复核与执行器重放闭环。

E39：delete_tag/delete_branch 此前丢弃 service 返回值、视图无条件 200 谎报成功，
且两个 operation 未声明 Guard kind 导致审批门控恒 unavailable——删除从未真正执行。
本文件固定修复后的契约：

- pending / unavailable 返回 ``{deleted: False, state: ...}``，资源保留；
- 仅 approved 时执行删除；main / 锁定 / 标签引用 / parent 引用 / 活跃任务引用
  在事务内复核，防止审批与执行之间的时间差造成越权或破坏引用；
- 执行器重放（审批中心批准后的 replay）按 operation 分发物理删除，
  subject 与 pending_context 不一致时拒绝，重复重放幂等。
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

import training_core_test_factories as F

# 注意：backend.exceptions 必须在测试函数内导入。插件加载会在 setup 期二次导入
# backend 包并产生新的异常类对象，模块顶层 import 会绑定到旧类，
# 导致 pytest.raises 捕获不到服务抛出的异常（与 test_delete_endpoints.py 同约定）。


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    """绑定已声明的 worker 插件数据网关。"""
    F.bind_declared_worker_plugin(monkeypatch)


def _stub_gate(decision):
    """把审批门控桩为返回指定决策。"""
    from backend.services import approval_gate as G
    return patch.object(G, 'request_approval', return_value=decision)


def _decision(status, approval_id='APP-REFS', reason=''):
    """构造门控决策结果。"""
    from backend.services.approval_gate import DecisionResult
    return DecisionResult(status=status, approval_id=approval_id, reason=reason)


def _make_branch(dataset_id, name='exp-1', *, is_locked=False, head_version_id='',
                 parent_version_id='', created_by_id=1):
    """创建数据集分支行。"""
    Branch = F.get_model('DatasetBranch')
    return Branch.objects.create(
        id=uuid.uuid4(), dataset_id=dataset_id, name=name,
        head_version_id=head_version_id, parent_version_id=parent_version_id,
        is_locked=is_locked, created_by_id=created_by_id,
    )


def _make_tag(dataset_id, version_id, name='release-1', *, is_locked=False, created_by_id=1):
    """创建数据集标签行。"""
    Tag = F.get_model('DatasetTag')
    return Tag.objects.create(
        id=uuid.uuid4(), dataset_id=dataset_id, version_id=version_id,
        name=name, message='', is_locked=is_locked, created_by_id=created_by_id,
    )


def _version_on_branch(dsv, branch, *, version='v2', content_hash='b' * 64):
    """在指定分支上创建一个数据集版本。"""
    DatasetVersion = F.get_model('DatasetVersion')
    return DatasetVersion.objects.create(
        id=uuid.uuid4(), dataset_id=dsv.dataset_id, project_id=dsv.project_id,
        version=version, content_hash=content_hash,
        manifest_object_key=f'plugin/training-core/dataset/{dsv.dataset_id}/{version}',
        total_size_bytes=1024, created_by_id=1, branch_id=str(branch.id),
    )


def _refs_request(*, operation, subject_id, requester_id, project_id, dataset_id,
                  tag_id=None, branch_id=None):
    """构造分支/标签删除的审批重放请求。"""
    context = {
        'project_id': str(project_id),
        'dataset_id': str(dataset_id),
        'actor_is_superuser': False,
    }
    if tag_id is not None:
        context['tag_id'] = str(tag_id)
    if branch_id is not None:
        context['branch_id'] = str(branch_id)
    return {
        'approval_id': str(uuid.uuid4()),
        'subject_type': operation,
        'subject_id': str(subject_id),
        'requester_id': requester_id,
        'decision': 'approved',
        'pending_context': context,
    }


def _wire_approved(monkeypatch) -> None:
    """把审批决策查询桩为已批准。"""
    from backend.services import approval_gate
    monkeypatch.setattr(
        approval_gate,
        'get_decision',
        lambda approval_id: approval_gate.DecisionResult(
            status=approval_gate.STATUS_APPROVED, approval_id=str(approval_id),
        ),
    )


# ---------------------------------------------------------------------------
# 标签删除
# ---------------------------------------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_delete_tag_pending_returns_pending_payload():
    """验证标签删除待审批时返回 pending 包络且资源保留。"""
    project = F.make_project(owner_user_id=1001)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1001)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=1001)
    from backend.services.dataset import delete_tag
    with _stub_gate(_decision('pending', approval_id='APPR-TAG')):
        result = delete_tag(F.actor(1001), str(tag.id))
    assert result == {'deleted': False, 'state': 'pending_approval', 'approval_id': 'APPR-TAG'}
    Tag = F.get_model('DatasetTag')
    assert Tag.objects.filter(id=tag.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_tag_approved_deletes_row_and_keeps_version():
    """验证批准后标签行被物理删除而版本保留。"""
    project = F.make_project(owner_user_id=1002)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1002)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=1002)
    from backend.services.dataset import delete_tag
    with _stub_gate(_decision('approved')):
        result = delete_tag(F.actor(1002), str(tag.id))
    assert result['deleted'] is True
    assert result['tag_id'] == str(tag.id)
    Tag = F.get_model('DatasetTag')
    assert not Tag.objects.filter(id=tag.id).exists()
    DatasetVersion = F.get_model('DatasetVersion')
    assert DatasetVersion.objects.filter(id=dsv.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_tag_locked_rejected_in_transaction():
    """验证事务内复核锁定标签：已批准也被 Conflict 拒绝且行保留。"""
    project = F.make_project(owner_user_id=1003)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1003)
    tag = _make_tag(dsv.dataset_id, dsv.id, is_locked=True, created_by_id=1003)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_tag
    with _stub_gate(_decision('approved')):
        with pytest.raises(Conflict, match='已锁定'):
            delete_tag(F.actor(1003), str(tag.id))
    Tag = F.get_model('DatasetTag')
    assert Tag.objects.filter(id=tag.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_tag_unavailable_degraded_state():
    """验证门控不可用时返回降级包络，标签保留。"""
    project = F.make_project(owner_user_id=1004)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1004)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=1004)
    from backend.services.dataset import delete_tag
    with _stub_gate(_decision('unavailable', approval_id='', reason='gate down')):
        result = delete_tag(F.actor(1004), str(tag.id))
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval_unavailable'
    Tag = F.get_model('DatasetTag')
    assert Tag.objects.filter(id=tag.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_tag_denied_reports_approval_rejection():
    """验证审批拒绝映射为 403 ApprovalRejected 且标签保留。"""
    project = F.make_project(owner_user_id=1005)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1005)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=1005)
    from backend.exceptions import ApprovalRejected
    from backend.services.dataset import delete_tag
    with _stub_gate(_decision('denied', reason='not allowed')):
        with pytest.raises(ApprovalRejected) as rejected:
            delete_tag(F.actor(1005), str(tag.id))
    assert rejected.value.code == 'training.approval_rejected'
    assert rejected.value.http_status == 403
    Tag = F.get_model('DatasetTag')
    assert Tag.objects.filter(id=tag.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_tag_idor_non_admin_refused():
    """验证非管理员删除他人标签被 IDORError 拒绝。"""
    project = F.make_project(owner_user_id=1006)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1006)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=1006)
    from backend.exceptions import IDORError
    from backend.services.dataset import delete_tag
    with pytest.raises(IDORError):
        delete_tag(F.actor(7777), str(tag.id))


# ---------------------------------------------------------------------------
# 分支删除
# ---------------------------------------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_delete_branch_pending_keeps_branch_and_versions():
    """验证分支删除待审批时分支与分支上版本全部保留。"""
    project = F.make_project(owner_user_id=1101)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1101)
    branch = _make_branch(dsv.dataset_id, created_by_id=1101)
    on_branch = _version_on_branch(dsv, branch)
    from backend.services.dataset import delete_branch
    with _stub_gate(_decision('pending', approval_id='APPR-BR')):
        result = delete_branch(F.actor(1101), str(branch.id))
    assert result == {'deleted': False, 'state': 'pending_approval', 'approval_id': 'APPR-BR'}
    Branch = F.get_model('DatasetBranch')
    DatasetVersion = F.get_model('DatasetVersion')
    assert Branch.objects.filter(id=branch.id).exists()
    assert DatasetVersion.objects.filter(id=on_branch.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_approved_cascades_only_branch_versions():
    """验证批准后仅级联删除该分支上的版本，其它版本保留。"""
    project = F.make_project(owner_user_id=1102)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1102)
    branch = _make_branch(dsv.dataset_id, created_by_id=1102)
    on_branch = _version_on_branch(dsv, branch)
    # 同数据集但不在该分支上的版本必须保留
    DatasetVersion = F.get_model('DatasetVersion')
    other = DatasetVersion.objects.create(
        id=uuid.uuid4(), dataset_id=dsv.dataset_id, project_id=dsv.project_id,
        version='v3', content_hash='c' * 64,
        manifest_object_key=f'plugin/training-core/dataset/{dsv.dataset_id}/v3',
        total_size_bytes=1024, created_by_id=1, branch_id='',
    )
    from backend.services.dataset import delete_branch
    with _stub_gate(_decision('approved')):
        result = delete_branch(F.actor(1102), str(branch.id))
    assert result['deleted'] is True
    assert result['branch_id'] == str(branch.id)
    Branch = F.get_model('DatasetBranch')
    assert not Branch.objects.filter(id=branch.id).exists()
    assert not DatasetVersion.objects.filter(id=on_branch.id).exists()
    assert DatasetVersion.objects.filter(id=other.id).exists()
    assert DatasetVersion.objects.filter(id=dsv.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_main_refused():
    """验证 main 分支不可删除（Conflict）。"""
    project = F.make_project(owner_user_id=1103)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1103)
    branch = _make_branch(dsv.dataset_id, name='main', created_by_id=1103)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_branch
    with pytest.raises(Conflict, match='main'):
        delete_branch(F.actor(1103), str(branch.id))
    Branch = F.get_model('DatasetBranch')
    assert Branch.objects.filter(id=branch.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_locked_refused():
    """验证锁定分支不可删除。"""
    project = F.make_project(owner_user_id=1104)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1104)
    branch = _make_branch(dsv.dataset_id, is_locked=True, created_by_id=1104)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_branch
    with pytest.raises(Conflict, match='已锁定'):
        delete_branch(F.actor(1104), str(branch.id))
    Branch = F.get_model('DatasetBranch')
    assert Branch.objects.filter(id=branch.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_refused_when_version_tagged():
    """验证分支版本被标签引用时删除被拒。"""
    project = F.make_project(owner_user_id=1105)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1105)
    branch = _make_branch(dsv.dataset_id, created_by_id=1105)
    on_branch = _version_on_branch(dsv, branch)
    _make_tag(dsv.dataset_id, on_branch.id, name='rel-1', created_by_id=1105)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_branch
    with _stub_gate(_decision('approved')):
        with pytest.raises(Conflict, match='标签'):
            delete_branch(F.actor(1105), str(branch.id))
    Branch = F.get_model('DatasetBranch')
    DatasetVersion = F.get_model('DatasetVersion')
    assert Branch.objects.filter(id=branch.id).exists()
    assert DatasetVersion.objects.filter(id=on_branch.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_refused_when_other_branch_parent_points_to_it():
    """验证其它分支的 parent 引用指向该分支时删除被拒。"""
    project = F.make_project(owner_user_id=1106)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1106)
    branch = _make_branch(dsv.dataset_id, created_by_id=1106)
    on_branch = _version_on_branch(dsv, branch)
    _make_branch(dsv.dataset_id, name='exp-2', parent_version_id=str(on_branch.id),
                 created_by_id=1106)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_branch
    with _stub_gate(_decision('approved')):
        with pytest.raises(Conflict, match='parent'):
            delete_branch(F.actor(1106), str(branch.id))
    Branch = F.get_model('DatasetBranch')
    assert Branch.objects.filter(id=branch.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_branch_refused_when_active_job_references_version():
    """验证活跃任务引用分支版本时删除被拒。"""
    project = F.make_project(owner_user_id=1107)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=1107)
    branch = _make_branch(dsv.dataset_id, created_by_id=1107)
    on_branch = _version_on_branch(dsv, branch)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.exceptions import Conflict
    from backend.services.dataset import delete_branch
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=1107,
        state='running',
        gpu_request_json={'count': 0, 'kind': 'cpu'},
        estimated_gpu_hours=Decimal('0'),
        reserved_gpu_hours=Decimal('0'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
        dataset_version_ids_json=[str(on_branch.id)],
    )
    with _stub_gate(_decision('approved')):
        with pytest.raises(Conflict, match='活跃任务'):
            delete_branch(F.actor(1107), str(branch.id))
    Branch = F.get_model('DatasetBranch')
    assert Branch.objects.filter(id=branch.id).exists()


# ---------------------------------------------------------------------------
# 执行器重放（审批中心批准后的 replay 路径）
# ---------------------------------------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_replay_approved_tag_delete_physically_deletes_and_is_idempotent(monkeypatch):
    """验证标签删除重放物理删除且幂等（重复重放返回 already_deleted）。"""
    project = F.make_project(owner_user_id=2011)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=2011)
    tag = _make_tag(dsv.dataset_id, dsv.id, created_by_id=2011)
    _wire_approved(monkeypatch)
    request = _refs_request(
        operation='training.delete.dataset_tag',
        subject_id=tag.id,
        requester_id=2011,
        project_id=project.id,
        dataset_id=dsv.dataset_id,
        tag_id=tag.id,
    )
    from backend.services.approval_callback import replay_approved_dataset_delete
    result = replay_approved_dataset_delete(request)
    assert result['success'] is True
    assert result['deleted'] is True
    assert result['tag_id'] == str(tag.id)
    Tag = F.get_model('DatasetTag')
    assert not Tag.objects.filter(id=tag.id).exists()
    # 幂等：已删除的标签再次重放返回 already_deleted
    again = replay_approved_dataset_delete(request)
    assert again['success'] is True
    assert again['state'] == 'already_deleted'


@pytest.mark.django_db(transaction=True)
def test_replay_approved_branch_delete_physically_deletes(monkeypatch):
    """验证分支删除重放级联物理删除分支与分支版本。"""
    project = F.make_project(owner_user_id=2012)
    dsv = F.make_dataset_version(project_id=project.id, created_by_id=2012)
    branch = _make_branch(dsv.dataset_id, created_by_id=2012)
    on_branch = _version_on_branch(dsv, branch)
    _wire_approved(monkeypatch)
    request = _refs_request(
        operation='training.delete.dataset_branch',
        subject_id=branch.id,
        requester_id=2012,
        project_id=project.id,
        dataset_id=dsv.dataset_id,
        branch_id=branch.id,
    )
    from backend.services.approval_callback import replay_approved_dataset_delete
    result = replay_approved_dataset_delete(request)
    assert result['success'] is True
    assert result['deleted'] is True
    Branch = F.get_model('DatasetBranch')
    DatasetVersion = F.get_model('DatasetVersion')
    assert not Branch.objects.filter(id=branch.id).exists()
    assert not DatasetVersion.objects.filter(id=on_branch.id).exists()


def test_replay_refs_subject_context_mismatch_rejected():
    """pending_context 的 tag_id/branch_id 与 subject_id 不一致必须拒绝。"""
    from backend.services.approval_callback import _parse_dataset_request
    tag_id = str(uuid.uuid4())
    tag_request = _refs_request(
        operation='training.delete.dataset_tag',
        subject_id=str(uuid.uuid4()),
        requester_id=1,
        project_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        tag_id=tag_id,
    )
    with pytest.raises(ValueError, match='标签审批对象'):
        _parse_dataset_request(tag_request)

    branch_id = str(uuid.uuid4())
    branch_request = _refs_request(
        operation='training.delete.dataset_branch',
        subject_id=str(uuid.uuid4()),
        requester_id=1,
        project_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        branch_id=branch_id,
    )
    with pytest.raises(ValueError, match='分支审批对象'):
        _parse_dataset_request(branch_request)
