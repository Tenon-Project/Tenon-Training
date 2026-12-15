// 真实浏览器登录（training 插件域）：登录页表单 + 2FA 双因子面板，不绕过 UI。
// 凭据一律来自验收参数桥；admin 已绑定 2FA 时自动取 TOTP 码。
import { type Locator, type Page } from '../../../../../../../../web_develop/node_modules/@playwright/test'
import { loadParams, pStr } from './params'
import { totp } from './totp'

export type AcceptanceRole = 'admin' | 'dev1' | 'viewer1'

interface RoleCred {
  username: string
  password: string
  probeTotp: boolean
}

function credFor(role: AcceptanceRole): RoleCred {
  const userKey = role === 'admin' ? 'admin_username' : `${role}_username`
  const passKey = role === 'admin' ? 'admin_password' : `${role}_password`
  return {
    username: pStr(userKey),
    password: pStr(passKey),
    probeTotp: role === 'admin',
  }
}

function totpCodeOrNull(): string | null {
  const secret = loadParams()['totp_secret']
  return typeof secret === 'string' && secret ? totp(secret) : null
}

function submitButton(page: Page) {
  return page.locator('.login-submit').first()
}

/**
 * 等待登录提交的终态：离开 /login（直接成功）或 2FA 面板出现。
 * 统一 deadline 轮询两种终态——高负载下登录 POST 可达 20s+（宿主实测可
 * 超 60s，见宿主域 auth.ts 同口径），固定探测窗口会把「面板出现得晚」
 * 误判成「无 2FA」，使后续等待落空。预算 120s 与宿主域登录等待对齐。
 */
async function waitForLoginOutcome(
  page: Page, otpField: Locator, ms = 120_000,
): Promise<'done' | 'otp'> {
  const deadline = Date.now() + ms
  while (Date.now() < deadline) {
    if (!page.url().includes('/login')) return 'done'
    if (await otpField.isVisible().catch(() => false)) return 'otp'
    await page.waitForTimeout(500)
  }
  throw new Error(`登录未在 ${ms / 1000}s 内完成（仍停留 /login 且无 2FA 面板）`)
}

/** 在真实登录页完成登录（2FA 绑定与否自适应）。 */
export async function loginAs(page: Page, role: AcceptanceRole = 'admin'): Promise<void> {
  const cred = credFor(role)
  await page.goto('/login', { waitUntil: 'domcontentloaded' })
  await page.getByPlaceholder(/用户名|Enter username/i).first().fill(cred.username)
  await page.getByPlaceholder(/密码|Enter password/i).first().fill(cred.password)
  await submitButton(page).click()

  const otpField = page.locator('.two-factor-panel .v-otp-input__field').first()
  const outcome = cred.probeTotp
    ? await waitForLoginOutcome(page, otpField)
    : await page.waitForURL((u) => !String(u).includes('/login'), { timeout: 120_000 })
        .then(() => 'done' as const)
  if (outcome !== 'otp') return
  const code = totpCodeOrNull()
  if (!code) {
    throw new Error('面板要求 2FA 但验收参数缺 totp_secret（先执行 acceptance discover）')
  }
  await otpField.click()
  // 分段框 maxlength=1：整段 fill 会被截断，真实键入 + 组件按段自动前进
  await page.keyboard.type(code, { delay: 60 })
  await submitButton(page).click()
  await page.waitForURL((u) => !String(u).includes('/login'), { timeout: 120_000 })
}
