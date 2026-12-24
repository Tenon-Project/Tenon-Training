import { describe, expect, it } from 'vitest'
import { formatPreparationLog } from '@plugin/composables/preparationLogLocale.ts'
import zh from '@plugin/i18n/zh-CN.json'
import en from '@plugin/i18n/en.json'

function translator(locale: typeof zh | typeof en) {
  return (key: string, fallbackOrParams: string | Record<string, string | number> = key,
    explicitParams: Record<string, string | number> = {}) => {
    const fallback = typeof fallbackOrParams === 'string' ? fallbackOrParams : key
    const params = typeof fallbackOrParams === 'string' ? explicitParams : fallbackOrParams
    const value = key.split('.').reduce<unknown>((obj, part) =>
      obj && typeof obj === 'object' ? (obj as Record<string, unknown>)[part] : undefined, locale)
    return (typeof value === 'string' ? value : fallback).replace(/\{([^}]+)\}/g, (_, name) => String(params[name] ?? ''))
  }
}

const marker = (value: Record<string, unknown>) => '[TENON_PREP_V1] ' + JSON.stringify(value)

describe('actual code preparation stages', () => {
  it('localizes exact verified bytes and completion only', () => {
    expect(formatPreparationLog(marker({ stage: 'code_verified', size_bytes: 12345 }), translator(zh)))
      .toBe('[环境准备] 代码下载及摘要校验完成 — 12345 字节')
    expect(formatPreparationLog(marker({ stage: 'code_extracted' }), translator(en)))
      .toBe('[Preparation] Code extracted')
    expect(formatPreparationLog(marker({ stage: 'code_download_failed' }), translator(en)))
      .toContain('checksum verification failed')
  })
  it('does not fabricate Docker byte counts or display injected data', () => {
    expect(formatPreparationLog(marker({ stage: 'docker_code_requested' }), translator(zh)))
      .toContain('正在请求节点')
    expect(formatPreparationLog(marker({ stage: 'docker_code_ready' }), translator(zh)))
      .toContain('代码校验与解包、容器准备完成')
    expect(formatPreparationLog(marker({ stage: 'docker_prepare_unconfirmed' }), translator(en)))
      .toContain('result unconfirmed')
    expect(formatPreparationLog(marker({ stage: 'docker_code_ready', size_bytes: 10 }), translator(en)))
      .toContain('Unrecognized')
    expect(formatPreparationLog(marker({ stage: 'code_verified', size_bytes: 'https://private/?token=secret' }), translator(en)))
      .not.toContain('secret')
  })
})

describe('primary preparation log presentation', () => {
  const t = translator(zh)
  const summary = (overrides: Record<string, unknown> = {}) => ({
    stage: 'venv_create', state: 'finished', elapsed: 3, stdout: 0, stderr: 0, skipped: 0, exit: 0, timeout: false,
    ...overrides,
  })
  it('hides trusted routine stages and summaries only in primary view', () => {
    for (const stage of ['code_extracted', 'archive_extract', 'venv_create', 'venv_verify', 'requirements', 'wheelhouse_extract']) {
      expect(formatPreparationLog(marker({ stage }), t, 'primary')).toBeNull()
      expect(formatPreparationLog(marker({ stage }), t, 'detail')).not.toBeNull()
    }
    expect(formatPreparationLog(marker(summary()), t, 'primary')).toBeNull()
    expect(formatPreparationLog(marker(summary()), t)).toContain('退出码 0')
    expect(formatPreparationLog(marker(summary({ state: 'active', exit: null })), t, 'primary')).toBeNull()
    expect(formatPreparationLog(marker(summary({ stage: 'pip_install', stdout: 1200, stderr: 20 })), t, 'primary')).toBeNull()
    expect(formatPreparationLog('[环境准备 / Preparation] 创建 Python 虚拟环境 / Creating Python virtual environment。', t, 'primary')).toBeNull()
  })
  it('preserves exact critical stages, actual verified sizes, omitted output counts and errors', () => {
    expect(formatPreparationLog(marker({ stage: 'code_verified', size_bytes: 512 }), t, 'primary')).toContain('512 字节')
    expect(formatPreparationLog(marker({ stage: 'pip_complete' }), t, 'primary')).toContain('依赖安装成功')
    expect(formatPreparationLog(marker({ stage: 'docker_code_ready' }), t, 'primary')).toContain('容器准备完成')
    expect(formatPreparationLog(marker({ stage: 'launch_start' }), t, 'primary')).toContain('启动')
    expect(formatPreparationLog(marker(summary({ exit: 3 })), t, 'primary')).toContain('失败（退出码 3）')
    expect(formatPreparationLog(marker(summary({ exit: 0, timeout: true })), t, 'primary')).toContain('执行超时')
    expect(formatPreparationLog(marker(summary({ skipped: 4 })), t, 'primary')).toContain('4 行输出未展示')
    expect(formatPreparationLog(marker(summary({ extra: 'secret-string' })), t, 'primary')).toContain('无法识别')
    const projected = marker({ stage: 'pip_install', state: 'projection', kind: 3, tokens: ['torch'] })
    expect(formatPreparationLog(projected, t, 'primary')).toContain('torch')
  })
  it('localizes only exact known preparation failure reasons', () => {
    const reasons = ['package_install', 'venv_create', 'venv_verify', 'requirements_invalid', 'requirements_direct', 'wheel_metadata', 'wheel_unverified', 'installer_unavailable', 'installer_output', 'code_download', 'code_extract', 'quota', 'generic']
    for (const reason of reasons) {
      expect(formatPreparationLog(marker({ stage: 'prepare_failed', reason }), t, 'primary')).not.toContain('无法识别')
    }
    expect(formatPreparationLog(marker({ stage: 'prepare_failed', reason: 'package_install' }), t, 'primary')).toBe('[环境准备] Python 依赖安装失败')
    expect(formatPreparationLog(marker({ stage: 'prepare_failed', reason: 'private token secret' }), t, 'primary')).toBe('[环境准备] 无法识别的准备日志')
    expect(formatPreparationLog(marker({ stage: 'prepare_failed', reason: 'package_install', extra: 'secret' }), t, 'primary')).toBe('[环境准备] 无法识别的准备日志')
  })
})
