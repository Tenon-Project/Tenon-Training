import { describe, expect, it } from 'vitest'

import {
  DIAGNOSTIC_LOG_CODES,
  classifyTimelineActor,
  formatTimelineError,
  humanizeTimelineError,
  isRawEventIdentifier,
} from '../../../frontend/utils/timelinePresentation'

describe('formatTimelineError', () => {
  it('does not duplicate an error code already present in the summary', () => {
    expect(formatTimelineError('exit_code', 'exit_code=-1')).toBe('exit_code=-1')
  })

  it('keeps distinct code and summary readable', () => {
    expect(formatTimelineError('runner_failed', 'container exited')).toBe('runner_failed: container exited')
  })

  it('uses the supplied empty label when no error exists', () => {
    expect(formatTimelineError('', '', '暂无')).toBe('暂无')
  })
})

describe('humanizeTimelineError', () => {
  it('converts raw exit_code=N tokens into human-readable text', () => {
    expect(humanizeTimelineError('exit_code', 'exit_code=1')).toBe('退出码 1')
    expect(
      humanizeTimelineError('exit_code', 'exit_code=137', {
        formatExitCode: code => `Exit code ${code}`,
      }),
    ).toBe('Exit code 137')
  })

  it('suppresses internal object_key storage metadata from timeline notes', () => {
    expect(
      humanizeTimelineError('', 'object_key=logs/job-1/0001.log bytes=128 lines=4', { emptyText: '—' }),
    ).toBe('—')
  })

  it('ignores benign non-error status codes when summary is empty', () => {
    expect(humanizeTimelineError('completed', '', { emptyText: '—' })).toBe('—')
    expect(humanizeTimelineError('running', '', { emptyText: '—' })).toBe('—')
  })

  it('strips dotted raw event codes while retaining readable error summaries', () => {
    expect(humanizeTimelineError('runner.cleanup_failed', '磁盘权限不足')).toBe('磁盘权限不足')
  })
})

describe('classifyTimelineActor and isRawEventIdentifier', () => {
  it('classifies internal component slugs without exposing raw package names', () => {
    expect(classifyTimelineActor('')).toBe('none')
    expect(classifyTimelineActor('admin')).toBe('user')
    expect(classifyTimelineActor('zhang-san')).toBe('user')
    expect(classifyTimelineActor('ops-user-1')).toBe('user')
    expect(classifyTimelineActor('agent-li')).toBe('user')
    expect(classifyTimelineActor('张三 (@zhangsan)')).toBe('user')
    expect(classifyTimelineActor('service-scheduler')).toBe('scheduler')
    expect(classifyTimelineActor('compute-runner-env')).toBe('runner')
    expect(classifyTimelineActor('ops-agent-worker')).toBe('agent')
    expect(classifyTimelineActor('platform-core')).toBe('system')
  })

  it('identifies dotted machine event identifiers accurately', () => {
    expect(isRawEventIdentifier('training.observed.scheduler.gpu.allocated')).toBe(true)
    expect(isRawEventIdentifier('runner.exec.log_chunk')).toBe(true)
    expect(isRawEventIdentifier('任务已提交')).toBe(false)
    expect(isRawEventIdentifier('')).toBe(false)
    expect(DIAGNOSTIC_LOG_CODES.has('nonzero_exit')).toBe(true)
    expect(DIAGNOSTIC_LOG_CODES.has('disk_full')).toBe(false)
  })
})
