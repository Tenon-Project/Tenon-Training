// Mocked host settings integration only. The actual runtime data-plane browser
// acceptance remains in tests/e2e under the project's existing handoff policy.
// Run from web_develop:
// NODE_PATH="$PWD/node_modules" node_modules/.bin/playwright test --config ../src/plugins/training/training-workspace/tests/frontend_playwright/host-settings.config.ts
import { defineConfig, devices } from '@playwright/test'
import { resolve } from 'node:path'

const webRoot = resolve(__dirname, '../../../../../../web_develop')
const baseURL = 'http://127.0.0.1:4197'

export default defineConfig({
  testDir: '.',
  testMatch: ['workspace-settings-host.spec.ts', 'workspace-stop-dialog.spec.ts'],
  outputDir: resolve(webRoot, 'test-results/workspace-settings-host'),
  timeout: 60_000,
  workers: 1,
  expect: { timeout: 15_000 },
  use: {
    baseURL,
    locale: 'zh-CN',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: 'npm run dev -- --host 127.0.0.1 --port 4197',
    cwd: webRoot,
    url: baseURL,
    reuseExistingServer: false,
    timeout: 120_000,
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
})
