"""校验 Runtime 镜像准备器的并发去重、失败关闭与拉取重试策略。

以假 Docker runner 替身驱动 ``RuntimeImagePreparer``，覆盖镜像引用白名单、
架构匹配、在途任务合并、宿主忙时排队、缓存淘汰重拉、拉取超时退避以及
关闭时的任务取消等边界。
"""

from __future__ import annotations

import asyncio
import json
import pytest
from workspace_runtime_agent.adapters import CommandResult

from workspace_runtime_agent.image_preparation import RuntimeImagePreparer, RuntimeImagePreparationError

A='sha256:'+'a'*64
B='sha256:'+'b'*64
C='sha256:'+'c'*64

def ref(digest):
    """返回摘要对应的可信镜像引用；不在白名单内则返回 None 表示拒绝。"""
    return f'registry.internal:5000/tenon/runtime@{digest}' if digest in {A,B} else None

class Runner:
    """假 Docker 命令执行器：用内存缓存模拟本地镜像，并记录全部调用。"""

    def __init__(self):
        self.cache={};self.calls=[];self.pull_entered=asyncio.Event();self.pull_release=asyncio.Event()
        self.pull_error=None;self.inspection_error=None;self.cancelled=False

    async def run(self,argv,*,timeout):
        """按 argv 分派 image inspect 或 pull 伪命令，记录调用与超时参数。"""
        self.calls.append((argv,timeout));image=argv[-1]
        if argv[1:3]==('image','inspect'):
            if self.inspection_error:return self.inspection_error
            value=self.cache.get(image)
            if value is None:return CommandResult(1,'','Error: No such image')
            digest,architecture,os=value
            return CommandResult(0,json.dumps([f'registry.internal:5000/tenon/runtime@{digest}'])+'\n'+os+'\n'+architecture+'\n','')
        if argv[1]=='pull':
            self.pull_entered.set()
            try:await self.pull_release.wait()
            except asyncio.CancelledError:self.cancelled=True;raise
            if self.pull_error:raise self.pull_error
            self.cache[image]=(image.split('@')[1],argv[-2].split('/')[1],'linux')
            return CommandResult(0,'','')
        raise AssertionError(f'Unexpected Docker operation {argv[1]}')


def preparer(runner,**overrides):
    """构造一个架构固定为 amd64 的镜像准备器，允许按需覆盖构造参数。"""
    return RuntimeImagePreparer(runtime_executable='/usr/bin/docker',architecture='AMD64'.lower(),reference_for_digest=ref,runner=runner,**overrides)


@pytest.mark.asyncio
async def test_parallel_ready_checks_share_only_inflight_work():
    """验证并行的就绪检查只在途中共享一次工作，取消首个任务不影响其余任务。"""
    runner = Runner()
    runner.cache[ref(A)] = (A, "amd64", "linux")
    runner.cache[ref(B)] = (B, "amd64", "linux")
    entered, release = asyncio.Event(), asyncio.Event()
    run = runner.run

    async def delayed(argv, *, timeout):
        if argv[-1] == ref(A):
            entered.set()
            await release.wait()
        return await run(argv, timeout=timeout)

    runner.run = delayed
    p = preparer(runner)
    pending = [asyncio.create_task(p.prepare(A, "x86_64")) for _ in range(20)]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        pending[0].cancel()
        other = await asyncio.wait_for(p.prepare(B, "x86_64"), 1)
        assert other.state == "ready"
        release.set()
        assert all(item.state == "ready" for item in await asyncio.gather(*pending[1:]))
        assert len(runner.calls) == 2
        runner.cache.pop(ref(A))
        assert not await p.cached(A, "x86_64")
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        await p.close()


@pytest.mark.asyncio
async def test_close_cancels_blocked_inspection_before_returning():
    """验证关闭会先取消仍在阻塞的镜像检查任务，再清空在途状态标记。"""
    runner = Runner()
    entered = asyncio.Event()

    async def blocked(argv, *, timeout):
        entered.set()
        await asyncio.Event().wait()

    runner.run = blocked
    p = preparer(runner)
    request = asyncio.create_task(p.prepare(A, "x86_64"))
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(p.close(), 1)
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not p._checking and not p._pulling


async def poll(preparer,digest,expected):
    """轮询准备结果直到达到期望状态，超时则断言失败。"""
    for _ in range(100):
        result=await preparer.prepare(digest,'x86_64')
        if result.state==expected:return result
        await asyncio.sleep(.001)
    raise AssertionError('Image preparation did not reach expected state')


@pytest.mark.asyncio
async def test_cache_only_prewarm_dedup_busy_host_and_eviction_retries():
    """验证缓存未命中时的异步拉取、并发去重、宿主忙时排队以及缓存淘汰后重拉。"""
    runner=Runner();p=preparer(runner)
    try:
        assert (await p.prepare(A,'x86_64')).state=='pulling'
        await runner.pull_entered.wait()
        statuses=await asyncio.gather(*(p.prepare(A,'x86_64') for _ in range(10)))
        assert all(r.state=='pulling' for r in statuses)
        assert (await p.prepare(B,'x86_64')).state=='busy'
        assert sum(argv[1]=='pull' for argv,timeout in runner.calls)==1
        pull=[(argv,timeout) for argv,timeout in runner.calls if argv[1]=='pull']
        assert pull==[(('/usr/bin/docker','pull','--quiet','--platform','linux/amd64',ref(A)),600)]
        runner.pull_release.set();await poll(p,A,'ready')
        assert await p.cached(A,'x86_64')
        assert (await p.prepare(A,'x86_64')).state=='ready'
        assert sum(argv[1]=='pull' for argv,timeout in runner.calls)==1
        runner.cache.pop(ref(A));assert not await p.cached(A,'x86_64')
        assert (await p.prepare(A,'x86_64')).state=='pulling';await poll(p,A,'ready')
        assert sum(argv[1]=='pull' for argv,timeout in runner.calls)==2
        assert all(argv[1:3]==('image','inspect') or argv[1]=='pull' for argv,timeout in runner.calls)
    finally:await p.close()


@pytest.mark.asyncio
async def test_unknown_digest_wrong_architecture_mutable_reference_and_mismatch_fail_closed():
    """验证未知摘要、架构不符、非摘要引用与 inspect 结果不一致均失败关闭且不触发拉取。"""
    r=Runner();p=preparer(r)
    try:
        with pytest.raises(RuntimeImagePreparationError,match='reference_denied'):await p.prepare(C,'x86_64')
        with pytest.raises(RuntimeImagePreparationError,match='architecture_mismatch'):await p.prepare(A,'arm64')
        with pytest.raises(RuntimeImagePreparationError,match='digest_invalid'):await p.prepare('latest','x86_64')
        assert not r.calls
        r.cache[ref(A)]=(B,'amd64','linux')
        assert (await p.prepare(A,'x86_64')).error_code=='image_prepare_digest_mismatch'
        r.cache[ref(A)]=(A,'arm64','linux')
        assert (await p.prepare(A,'x86_64')).error_code=='image_prepare_architecture_mismatch'
        assert not any(argv[1]=='pull' for argv,timeout in r.calls)
    finally:await p.close()
    for bad in ('-evil@'+A,'registry/runtime:latest','registry/runtime:latest@'+A,'https://registry/runtime@'+A,'registry/runtime@'+B):
        p=RuntimeImagePreparer(runtime_executable='/usr/bin/docker',architecture='x86_64',reference_for_digest=lambda digest:bad,runner=r)
        try:
            with pytest.raises(RuntimeImagePreparationError,match='reference_denied'):await p.prepare(A,'x86_64')
        finally:await p.close()


@pytest.mark.asyncio
async def test_pull_timeout_backoff_recovery_and_shutdown_cleanup():
    """验证拉取超时后进入退避冷却、冷却结束后重试成功，以及关闭时取消在途拉取。"""
    r=Runner();clock=[10.0];p=preparer(r,monotonic=lambda:clock[0],pull_timeout_seconds=30,retry_cooldown_seconds=10)
    try:
        r.pull_error=asyncio.TimeoutError();r.pull_release.set()
        assert (await p.prepare(A,'x86_64')).state=='pulling'
        result=await poll(p,A,'failed');assert result.error_code=='image_prepare_pull_timeout'
        for _ in range(5):assert (await p.prepare(A,'x86_64')).state=='failed'
        assert sum(argv[1]=='pull' for argv,timeout in r.calls)==1
        clock[0]+=11;r.pull_error=None
        assert (await p.prepare(A,'x86_64')).state=='pulling';await poll(p,A,'ready')
        assert sum(argv[1]=='pull' for argv,timeout in r.calls)==2
        r.pull_release.clear();r.pull_entered.clear();assert (await p.prepare(B,'x86_64')).state=='pulling'
        await r.pull_entered.wait();await p.close();assert r.cancelled
        with pytest.raises(RuntimeImagePreparationError,match='closed'):await p.prepare(B,'x86_64')
    finally:await p.close()

@pytest.mark.asyncio
async def test_trusted_version_tag_with_exact_digest_is_accepted():
    """验证可信仓库中带版本标签但摘要精确匹配的引用被接受，且只需 inspect 不需拉取。"""
    runner = Runner()
    tagged = 'registry.internal:5000/platform/runtime:1.2.3@' + A
    runner.cache[tagged] = (A, 'amd64', 'linux')
    p = RuntimeImagePreparer(runtime_executable='/usr/bin/docker',
        architecture='x86_64', reference_for_digest=lambda digest: tagged,
        runner=runner)
    try:
        assert (await p.prepare(A, 'x86_64')).state == 'ready'
        assert runner.calls[0][0][-1] == tagged
        assert await p.cached(A, 'x86_64')
        assert all(argv[1:3] == ('image', 'inspect') for argv, _ in runner.calls)
    finally:
        await p.close()
