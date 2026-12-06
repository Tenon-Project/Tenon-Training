import { defineConfig } from '../../../../web_develop/node_modules/@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: 'training-projects-live.spec.ts',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  workers: 1,
  outputDir: '../../../../.codex-artifacts/training-audit-20261028/browser-results',
  use: { baseURL: 'http://127.0.0.1:4188', locale: 'zh-CN', trace: 'off' },
})
