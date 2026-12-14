// 真实浏览器登录（training 插件域）：登录页表单 + 2FA 双因子面板，不绕过 UI。
// 凭据一律来自验收参数桥；admin 已绑定 2FA 时自动取 TOTP 码。
import { type Page } from '../../../../../../../../web_develop/node_modules/@playwright/test'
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

/** 在真实登录页完成登录（2FA 绑定与否自适应）。 */
export async function loginAs(page: Page, role: AcceptanceRole = 'admin'): Promise<void> {
  const cred = credFor(role)
  await page.goto('/login', { waitUntil: 'domcontentloaded' })
  await page.getByPlaceholder(/用户名|Enter username/i).first().fill(cred.username)
  await page.getByPlaceholder(/密码|Enter password/i).first().fill(cred.password)
  await submitButton(page).click()

  const otpField = page.locator('.two-factor-panel .v-otp-input__field').first()
  const needOtp = cred.probeTotp
    ? await otpField.waitFor({ state: 'visible', timeout: 20_000 })
        .then(() => true).catch(() => false)
    : false
  if (!needOtp) {
    await page.waitForURL((u) => !String(u).includes('/login'), { timeout: 20_000 })
    return
  }
  const code = totpCodeOrNull()
  if (!code) {
    throw new Error('面板要求 2FA 但验收参数缺 totp_secret（先执行 acceptance discover）')
  }
  await otpField.click()
  await page.keyboard.type(code, { delay: 60 })
  await submitButton(page).click()
  await page.waitForURL((u) => !String(u).includes('/login'), { timeout: 30_000 })
}
