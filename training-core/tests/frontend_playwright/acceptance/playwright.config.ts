// Training 插件域浏览器验收基线配置。
// 由 src/acceptance 运行器生成覆盖配置（baseURL/testDir/报告输出）后执行；
// testDir 锚定本目录（acceptance/），不会收集同目录上层的存量 live spec。
import { defineConfig, devices } from '../../../../../../../web_develop/node_modules/@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: ['**/*.spec.ts'],
  timeout: 300_000, // 训练类用例含真实任务轮询，超时从宽
  // 验收对象是共享的真实栈：串行执行避免多角色并发互踩。
  workers: 1,
  retries: 0,
  fullyParallel: false,
  expect: {
    timeout: 30_000,
  },
  use: {
    locale: 'zh-CN',
    trace: 'retain-on-failure',
    screenshot: 'on',
    video: 'retain-on-failure',
    actionTimeout: 30_000,
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
})
