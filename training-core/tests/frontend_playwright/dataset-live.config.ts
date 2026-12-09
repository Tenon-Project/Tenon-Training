import { defineConfig } from '../../../../../../web_develop/node_modules/@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: [
    'training-dataset-upload-live.spec.ts',
    'training-dataset-git-push-live.spec.ts',
  ],
  timeout: 240_000,
  expect: { timeout: 30_000 },
  workers: 1,
  outputDir: '../../../../.codex-artifacts/training-audit-20261102/browser-results',
  use: { baseURL: 'http://127.0.0.1:4190', locale: 'zh-CN', trace: 'retain-on-failure' },
})
