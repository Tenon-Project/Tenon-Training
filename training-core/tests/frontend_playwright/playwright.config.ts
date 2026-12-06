import hostConfig from '../../../../web_develop/playwright.config'

export default {
  ...hostConfig,
  testDir: '.',
  testMatch: ['**/*.spec.ts'],
}
