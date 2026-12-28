"""P18 流水线触发-派发链路专项回归（D1-D11 缺陷修复验收）。

覆盖:
- D1  触发必须真实派发入口任务；派发失败收敛运行终态（不产生断链 pending）
- D2  下游补派以运行触发者身份提交；成员资格失效时 fail-closed
- D3  取消回收已派发任务
- D4  终态守卫：终态运行的推进/失败/取消请求被拒绝或忽略
- D6  步骤任务 submitted_via=human（由触发者代提交）
- D7  幂等键按 (run, step, retry) 确定性生成；重复补派命中幂等回放；
      retry 预算内回 pending 后 reconcile 补派产生 `:1` 新任务（不回放旧 job）
- D8  触发必须选择实验；跨项目实验被拒绝
- D9  运行事件经 outbox 与状态原子提交
- D10 失败传递跳过全部后代（隔层后代不卡在 waiting_deps）
- D11 触发者超管标志随运行持久化，worker 侧补派下游可走超管旁路
"""
from __future__ import annotations

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _spec(env) -> dict:
    """可真实派发的步骤 job spec（含环境版本引用）。"""
    return {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}


def _create_two_step_pipeline(user_id: int, project, env, name: str, *, pre_retry_limit: int = 0):
    """创建 pre → train 两步流水线，返回 pipeline_id 与 step_key→step_id 映射。"""
    from backend.services.pipeline import create_pipeline, get_pipeline

    result = create_pipeline(
        actor_user_id=user_id,
        project_id=str(project.id),
        name=name,
        steps=[
            {'step_key': 'pre', 'name': '预处理', 'job_spec_json': _spec(env),
             'order_index': 0, 'retry_limit': pre_retry_limit},
            {'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env), 'order_index': 1},
        ],
        edges=[{'from_step_key': 'pre', 'to_step_key': 'train'}],
    )
    detail = get_pipeline(result['pipeline_id'])
    step_ids = {s['step_key']: s['step_id'] for s in detail['steps']}
    return result['pipeline_id'], step_ids


def _job_ids_in_project(project) -> set[str]:
    """收集指定项目内的全部训练任务标识。

    Args:
        project: 目标项目记录。

    Returns:
        set: 项目内任务 ID 的字符串集合。
    """
    TrainingJob = F.get_model('TrainingJob')
    return {str(job.id) for job in TrainingJob.objects.filter(project_id=project.id)}


@pytest.mark.django_db(transaction=True)
def test_trigger_dispatches_entry_job_with_human_via_and_deterministic_key():
    """入口任务真实提交：submitted_via=human、幂等键确定性、事件进 outbox。"""
    from backend.services.pipeline import get_pipeline_run, trigger_pipeline_run

    project, exp, env = F.make_dispatch_ready_project(6001)
    pipeline_id, step_ids = _create_two_step_pipeline(6001, project, env, 'D1 Dispatch')

    run = trigger_pipeline_run(
        actor_user_id=6001, pipeline_id=pipeline_id, experiment_id=str(exp.id))
    assert run['state'] == 'running'
    assert run['dispatched_jobs'], '触发后必须真实派发入口任务'
    job_id = run['dispatched_jobs'][0]
    assert len(_job_ids_in_project(project)) == 1

    # 步骤任务以触发者身份提交。
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=job_id)
    assert job.submitted_via == 'human'
    assert not job.agent_session_id
    # 幂等键由运行 ID、步骤 ID 和重试次数确定。
    assert job.idempotency_key == f"pipeline-step:{run['run_id']}:{step_ids['pre']}:0"

    # run_started 事件与运行状态在同一事务提交。
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.filter(
        event_type='training.pipeline.run_started',
    ).exists()

    detail = get_pipeline_run(run['run_id'])
    states = {s['step_key']: s['state'] for s in detail['steps']}
    assert states['pre'] == 'running'
    assert states['train'] == 'waiting_deps'


@pytest.mark.django_db(transaction=True)
def test_trigger_dispatch_failure_converges_run_to_failed():
    """D1 反向：非成员触发者派发被 IDOR 拒绝，运行必须收敛 failed 而非断链 pending。"""
    from backend.services.pipeline import get_pipeline_run, trigger_pipeline_run

    F.make_user_pool(user_id=6002, total='100')
    project, exp, env = F.make_dispatch_ready_project(6002)
    pipeline_id, _ = _create_two_step_pipeline(6002, project, env, 'D1 Fail')
    # 6003 不是项目成员：服务层触发不校验成员（视图层职责），派发必须 fail-closed
    run = trigger_pipeline_run(
        actor_user_id=6003, pipeline_id=pipeline_id, experiment_id=str(exp.id))

    assert run['dispatched_jobs'] == []
    detail = get_pipeline_run(run['run_id'])
    assert detail['state'] == 'failed'
    states = {s['step_key']: s['state'] for s in detail['steps']}
    assert states['pre'] == 'failed'
    # 入口失败时，隔层依赖步骤也应跳过。
    assert states['train'] == 'skipped'


@pytest.mark.django_db(transaction=True)
def test_redispatch_same_pending_step_hits_idempotent_replay():
    """D7 反向：同一 pending 步骤重复补派命中幂等回放，不产生重复任务。"""
    from backend.services.pipeline import dispatch_step_job, trigger_pipeline_run

    project, exp, env = F.make_dispatch_ready_project(6004)
    pipeline_id, step_ids = _create_two_step_pipeline(6004, project, env, 'D7 Replay')
    run = trigger_pipeline_run(
        actor_user_id=6004, pipeline_id=pipeline_id, experiment_id=str(exp.id))
    original_job = run['dispatched_jobs'][0]

    # 模拟 reconcile/事件重放：步骤回到 pending（retry 次数不变）后再次补派
    PipelineStepRun = F.get_model('PipelineStepRun')
    PipelineStepRun.objects.filter(
        pipeline_run_id=run['run_id'], pipeline_step_id=step_ids['pre'],
    ).update(state='pending')

    result = dispatch_step_job(
        6004, pipeline_run_id=run['run_id'], pipeline_step_id=step_ids['pre'])
    assert 'error' not in result
    assert result['job_id'] == original_job
    assert _job_ids_in_project(project) == {original_job}


@pytest.mark.django_db(transaction=True)
def test_retry_budget_redispatch_via_reconcile_creates_new_job_with_retry_key():
    """D7 正向+补派链路：retry 预算内失败回 pending 后，reconcile 的 pending
    补派分支以持久化触发者身份补派；幂等键 `:1` 不命中旧 job 回放，产生新任务。"""
    from backend.services.pipeline import (
        get_pipeline_run, mark_step_failed, reconcile_stale_runs, trigger_pipeline_run,
    )

    project, exp, env = F.make_dispatch_ready_project(6011)
    pipeline_id, step_ids = _create_two_step_pipeline(
        6011, project, env, 'D7 Retry', pre_retry_limit=1)
    run = trigger_pipeline_run(
        actor_user_id=6011, pipeline_id=pipeline_id, experiment_id=str(exp.id))
    first_job = run['dispatched_jobs'][0]

    # 入口失败在 retry 预算内：步骤回 pending，retry_attempt 0→1，运行保持非终态
    retry_result = mark_step_failed(
        run_id=run['run_id'], step_id=step_ids['pre'], error_message='boom')
    assert retry_result['action'] == 'retry'
    assert retry_result['retry_attempt'] == 1

    # reconcile 的 pending 补派分支：无上游且上游全 completed 的 pending 步骤被补派
    result = reconcile_stale_runs()
    assert result == {'reconciled_count': 0, 'dispatched_steps': 1, 'failed_steps': 0}

    # `:1` 幂等键不命中 `:0` 旧 job 回放 → 项目内恰好 2 个任务
    TrainingJob = F.get_model('TrainingJob')
    jobs = list(TrainingJob.objects.filter(project_id=project.id))
    assert len(jobs) == 2
    retried = next(job for job in jobs if str(job.id) != str(first_job))
    assert retried.idempotency_key == (
        f"pipeline-step:{run['run_id']}:{step_ids['pre']}:1"
    )
    assert retried.submitted_via == 'human'

    # 步骤携新 job 回到 running，下游仍等待，运行未收敛
    detail = get_pipeline_run(run['run_id'])
    assert detail['state'] == 'running'
    states = {s['step_key']: s for s in detail['steps']}
    assert states['pre']['state'] == 'running'
    assert states['pre']['job_id'] == str(retried.id)
    assert states['pre']['retry_attempt'] == 1
    assert states['train']['state'] == 'waiting_deps'


@pytest.mark.django_db(transaction=True)
def test_superuser_non_member_downstream_dispatch_uses_persisted_flag():
    """D11+D2：非成员超管触发，下游补派依赖运行记录的超管标志走提交层旁路。"""
    from backend.services.pipeline import (
        advance_linked_pipeline_for_job,
        get_pipeline_run,
        trigger_pipeline_run,
    )

    F.make_user_pool(user_id=6006, total='1000')  # 仅预算用，非项目成员
    project, exp, env = F.make_dispatch_ready_project(6005)
    pipeline_id, step_ids = _create_two_step_pipeline(6005, project, env, 'D11 Super')

    run = trigger_pipeline_run(
        actor_user_id=6006, pipeline_id=pipeline_id,
        experiment_id=str(exp.id), actor_is_superuser=True)
    assert run['dispatched_jobs'], '超管旁路下入口任务必须派发成功'

    # 入口任务完成事件 → 下游以触发者身份（含持久化超管标志）补派
    advance_linked_pipeline_for_job(
        run['dispatched_jobs'][0], {'state': 'completed', 'exit_code': 0})

    detail = get_pipeline_run(run['run_id'])
    states = {s['step_key']: s['state'] for s in detail['steps']}
    assert states['pre'] == 'completed'
    assert states['train'] == 'running'
    assert len(_job_ids_in_project(project)) == 2


@pytest.mark.django_db(transaction=True)
def test_downstream_dispatch_fails_closed_when_membership_lost():
    """D2 反向：触发后成员资格失效，下游补派必须 fail-closed 并收敛运行。"""
    from backend.services.pipeline import (
        advance_linked_pipeline_for_job,
        get_pipeline_run,
        trigger_pipeline_run,
    )

    # 属主 6009 持有项目资源；触发者为非属主成员 6010
    # （属主身份在 require_project 中独立放行，无法模拟成员资格失效）
    project, exp, env = F.make_dispatch_ready_project(6009)
    F.make_user_pool(user_id=6010, total='1000')
    F.add_member(project.id, 6010, role='developer')
    pipeline_id, step_ids = _create_two_step_pipeline(6009, project, env, 'D2 Lost')
    run = trigger_pipeline_run(
        actor_user_id=6010, pipeline_id=pipeline_id, experiment_id=str(exp.id))
    assert run['dispatched_jobs']

    # 入口任务运行期间触发者被移出项目
    ProjectMember = F.get_model('ProjectMember')
    ProjectMember.objects.filter(project_id=project.id, user_id=6010).delete()

    advance_linked_pipeline_for_job(
        run['dispatched_jobs'][0], {'state': 'completed', 'exit_code': 0})

    detail = get_pipeline_run(run['run_id'])
    states = {s['step_key']: s['state'] for s in detail['steps']}
    assert states['pre'] == 'completed'
    # 下游派发失败 → 步骤 failed → 运行 failed（不得停在 waiting_deps/pending）
    assert states['train'] == 'failed'
    assert detail['state'] == 'failed'


@pytest.mark.django_db(transaction=True)
def test_cancel_reclaims_job_and_terminal_guards_hold():
    """D3 取消回收任务；D4 终态运行的推进/失败/取消请求全部被拒或忽略。"""
    from backend.services.pipeline import (
        advance_pipeline_run,
        cancel_pipeline_run,
        get_pipeline_run,
        mark_step_failed,
        trigger_pipeline_run,
    )

    project, exp, env = F.make_dispatch_ready_project(6008)
    pipeline_id, step_ids = _create_two_step_pipeline(6008, project, env, 'D34 Cancel')
    run = trigger_pipeline_run(
        actor_user_id=6008, pipeline_id=pipeline_id, experiment_id=str(exp.id))
    job_id = run['dispatched_jobs'][0]

    cancel_result = cancel_pipeline_run(run_id=run['run_id'])
    assert cancel_result['state'] == 'cancelled'
    assert cancel_result['cancelled_jobs'] == [job_id]
    # 任务真实进入取消态
    TrainingJob = F.get_model('TrainingJob')
    assert TrainingJob.objects.get(id=job_id).state in ('cancelled', 'cancelling')

    # 终态运行忽略迟到的完成事件。
    advance_result = advance_pipeline_run(
        run_id=run['run_id'], completed_step_id=step_ids['pre'])
    assert advance_result.get('action') == 'ignored'
    assert advance_result.get('reason') == 'run_terminal'

    failed_result = mark_step_failed(
        run_id=run['run_id'], step_id=step_ids['train'], error_message='late')
    assert failed_result.get('action') == 'ignored'

    with pytest.raises(Exception, match='终态'):
        cancel_pipeline_run(run_id=run['run_id'])

    assert get_pipeline_run(run['run_id'])['state'] == 'cancelled'


from backend.errors import human_step_error


def test_step_error_conceals_raw_exception():
    """底层异常原文（badly formed UUID 等 Python 原文）不外泄，保留短线索。"""
    exc = ValueError('zzzz不是一个有效的UUID')
    text = human_step_error('任务提交失败，请检查任务配置后重试', exc)
    assert text.startswith('任务提交失败，请检查任务配置后重试')
    assert 'badly formed' not in text
    assert 'ValueError' not in text
    assert 'zzzz' in text


def test_step_error_redacts_urls_ips_tokens():
    """异常原文中的 URL 与内网地址被替换为占位标记，不泄漏网络细节。"""
    exc = RuntimeError('连接 http://10.0.0.5:9000/s3 失败，请检查网络')
    text = human_step_error('任务提交失败，请检查任务配置后重试', exc)
    assert '10.0.0.5' not in text
    assert 'http://' not in text
    assert '[链接]' in text


def test_step_error_redacts_dotted_token():
    """含点分段的长令牌（48+ 连续前段 + 点分尾段）整体脱敏，前段不泄漏。"""
    exc = RuntimeError(
        'token abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP.GHIJKL end'
    )
    text = human_step_error('任务提交失败，请检查任务配置后重试', exc)
    assert '[令牌]' in text
    assert 'GHIJKL' not in text
    assert 'abcdef' not in text
    # 短点分串（版本号、包版本）不得误伤
    version_text = human_step_error('任务提交失败，请检查任务配置后重试',
                                    ValueError('使用 v1.2.3.4 镜像'))
    assert 'v1.2.3.4' in version_text


def test_step_error_redacts_multi_segment_short_tail_and_padding():
    """多段短尾与紧邻 padding 整体脱敏（NEW-1 加固）；短点分串不误伤。"""
    # 48 前段 + 多段短尾（尾段 2 字符）
    exc = RuntimeError('tok ' + 'f' * 50 + '.g48.h48 end')
    text = human_step_error('任务提交失败，请检查任务配置后重试', exc)
    assert '[令牌]' in text
    assert 'g48' not in text and 'h48' not in text
    # 单段 48+ 紧邻 padding（base64 ==）
    exc2 = RuntimeError('tok ' + 'e' * 50 + '== end')
    text2 = human_step_error('任务提交失败，请检查任务配置后重试', exc2)
    assert '[令牌]' in text2
    assert '==' not in text2
    # 短点分串（abcdefgh.1234，前段不足 48）不误伤
    exc3 = ValueError('version abcdefgh.1234 正常')
    text3 = human_step_error('任务提交失败，请检查任务配置后重试', exc3)
    assert 'abcdefgh.1234' in text3


def test_step_error_truncates_long_detail():
    """过长的异常细节被截断并加省略号，整体长度受限。"""
    # 用短词拼接（含空格分隔）构造长文本，避免整段被 [令牌] 脱敏吞掉
    text = human_step_error('任务提交失败，请检查任务配置后重试',
                            ValueError(' '.join(['step', 'node', 'failed'] * 60)))
    assert '…' in text
    assert len(text) < 220


def test_step_error_falls_back_to_prefix_when_detail_empty():
    """异常细节为空白时只返回前缀文案，不追加多余内容。"""
    assert human_step_error('任务提交失败，请检查任务配置后重试', ValueError('   ')) == (
        '任务提交失败，请检查任务配置后重试'
    )
