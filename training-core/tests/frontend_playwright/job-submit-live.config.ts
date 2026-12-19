import { artifactPath } from './locations'
import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: 'training-job-submit-live.spec.ts',
  timeout: 420_000,
  expect: { timeout: 30_000 },
  workers: 1,
  outputDir: artifactPath('training-audit-20261102/job-submit-results'),
  use: {
    baseURL: process.env.TRAINING_E2E_UI_URL || 'http://127.0.0.1:4190',
    locale: 'zh-CN',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    actionTimeout: 30_000,
  },
})
