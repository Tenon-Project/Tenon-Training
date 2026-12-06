import { defineConfig } from '../../../../web_develop/node_modules/@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: 'training-job-logs-live.spec.ts',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  workers: 1,
  outputDir: '../../../../.codex-artifacts/training-audit-20261030/log-browser-results',
  use: { baseURL: 'http://127.0.0.1:4189', locale: 'zh-CN', trace: 'off' },
})
