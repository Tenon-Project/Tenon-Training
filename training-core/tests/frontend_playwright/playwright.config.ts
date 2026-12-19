import hostConfig from '@host/playwright.config'

export default {
  ...hostConfig,
  testDir: '.',
  testMatch: ['**/*.spec.ts'],
}
