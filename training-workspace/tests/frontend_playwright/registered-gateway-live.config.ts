import { defineConfig, devices } from '@playwright/test'
import { resolve } from 'node:path'

const rawURL = process.env.TENON_REGISTERED_GATEWAY_TEST_URL
const candidate = rawURL ? new URL(rawURL) : undefined
if (process.env.TENON_REGISTERED_GATEWAY_TEST_ISOLATED !== '1'
  || !candidate || candidate.protocol !== 'https:' || !candidate.hostname.endsWith('.test')
  || candidate.pathname !== '/' || candidate.username || candidate.password || candidate.search || candidate.hash) {
  throw new Error('Run only against an explicitly isolated .test HTTPS gateway')
}
if (!process.env.TENON_REGISTERED_GATEWAY_TEST_USER || !process.env.TENON_REGISTERED_GATEWAY_TEST_PASSWORD
  || !process.env.TENON_REGISTERED_GATEWAY_TEST_TICKET || !process.env.TENON_REGISTERED_GATEWAY_TEST_ROUTE
  || !/^gw[A-Za-z0-9_-]+-code$/.test(process.env.TENON_REGISTERED_GATEWAY_TEST_CODE_CONTAINER || '')) {
  throw new Error('Set isolated account, fresh runtime fixture ticket, workspace route and dedicated code-server container')
}

export default defineConfig({
  testDir: '.',
  testMatch: 'registered-gateway-live.spec.ts',
  outputDir: resolve(__dirname, '../../../../../../web_develop/test-results/registered-workspace-gateway'),
  timeout: 120_000,
  workers: 1,
  retries: 0,
  use: {
    ...devices['Desktop Chrome'],
    baseURL: candidate.origin,
    // The dedicated test Nginx uses its ephemeral local CA. Never use this configuration against production.
    ignoreHTTPSErrors: true,
    launchOptions: { args: [`--host-resolver-rules=MAP ${candidate.hostname} 127.0.0.1`, '--no-proxy-server'] },
    trace: 'off', screenshot: 'off', video: 'off',
  },
})
