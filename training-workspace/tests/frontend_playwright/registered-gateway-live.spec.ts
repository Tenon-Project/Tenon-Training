import { expect, test, type Page } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'

/** Real HTTPS → Go registered gateway → existing signed workspace runtime → code-server.
 * The runtime route/ticket is emitted by an isolated fixture, not by a production
 * workspace creation, and the terminal filesystem assertion is in its own container.
 */
async function focusTerminal(page: Page) {
  const terminal = page.locator('.xterm-screen').first()
  const input = page.locator('.xterm-helper-textarea').first()
  const trust = page.locator('.monaco-dialog-box').getByText('Trust Folder & Continue', { exact: true })
  await expect(terminal).toBeVisible({ timeout: 20_000 })
  // Code-server may create terminal DOM before the workspace trust prompt arrives.
  if (await trust.waitFor({ state: 'visible', timeout: 10_000 }).then(() => true, () => false)) {
    await trust.click()
  }
  await expect.poll(async () => {
    if (await trust.isVisible().catch(() => false)) await trust.click()
    try {
      await terminal.click({ timeout: 700 })
      await input.focus({ timeout: 700 })
      return await page.evaluate(() => document.activeElement?.classList.contains('xterm-helper-textarea'))
    } catch { return false }
  }, { timeout: 15_000 }).toBe(true)
  return input
}

test('real registered IDE and terminal preserve the signed runtime session and actual execution', async ({ browser, page }, info) => {
  const route = process.env.TENON_REGISTERED_GATEWAY_TEST_ROUTE!
  expect(route).toMatch(/^\/panel\/plugins\/training\/[0-9a-f-]{36}\/workspaces\/[0-9a-f-]{36}\/code-server\/$/)
  const codeContainer = process.env.TENON_REGISTERED_GATEWAY_TEST_CODE_CONTAINER!
  const ticket = process.env.TENON_REGISTERED_GATEWAY_TEST_TICKET!
  let wsCount = 0; let framesSent = 0; let framesReceived = 0
  page.on('websocket', socket => {
    wsCount++
    socket.on('framesent', () => framesSent++)
    socket.on('framereceived', () => framesReceived++)
  })
  // Anonymous traffic cannot read code-server through the registered gateway.
  const anon = await browser.newContext({ ignoreHTTPSErrors: true })
  try {
    const anonPage = await anon.newPage()
    const response = await anonPage.goto(new URL(route, process.env.TENON_REGISTERED_GATEWAY_TEST_URL!).href)
    expect(response).not.toBeNull()
    let origin = response!.request()
    while (origin.redirectedFrom()) origin = origin.redirectedFrom()!
    const first = await origin.response()
    expect([302, 303, 401, 403]).toContain(first?.status())
    await expect(anonPage.locator('.monaco-workbench')).toHaveCount(0)
  } finally { await anon.close() }

  await page.goto('/login')
  await page.locator('input').first().fill(process.env.TENON_REGISTERED_GATEWAY_TEST_USER!)
  await page.locator('input[type=password]').first().fill(process.env.TENON_REGISTERED_GATEWAY_TEST_PASSWORD!)
  await page.locator('.login-submit').first().click()
  await page.waitForURL(url => url.pathname !== '/login')
  // The existing workspace ticket exchange is intentionally distinct from the
  // generic gateway login exchange. Never put the ticket in a URL or logs.
  await page.evaluate(({ route, ticket }) => {
    const form = document.createElement('form')
    form.method = 'POST'; form.action = route + '_session'
    const input = document.createElement('input')
    input.type = 'hidden'; input.name = 'ticket'; input.value = ticket
    form.append(input); document.body.append(form); form.submit()
  }, { route, ticket })
  await page.waitForURL(url => url.pathname === route)
  await expect(page.locator('.monaco-workbench')).toBeVisible({ timeout: 30_000 })
  await page.keyboard.press('Control+Backquote')
  let input = await focusTerminal(page)
  await page.keyboard.press('Control+c')
  input = await focusTerminal(page)
  const proof = '/tmp/tenon-registered-gateway-' + randomUUID() + '.txt'
  // Fixed arithmetic, unique test file; no user-controlled shell components.
  await page.keyboard.insertText('echo $((530*137)) | tee ' + proof)
  await input.press('Enter')
  try {
    await expect.poll(() => {
      try { return execFileSync('docker', ['exec', codeContainer, 'cat', proof], { encoding: 'utf8', stdio: ['ignore','pipe','ignore'] }).trim() }
      catch { return '' }
    }, { timeout: 15_000 }).toBe('72610')
    expect(wsCount).toBeGreaterThan(0)
    expect(framesSent).toBeGreaterThan(0); expect(framesReceived).toBeGreaterThan(0)
    console.log('Real terminal result 72610; WebSocket connections/frames', wsCount, framesSent, framesReceived)
    await page.screenshot({ path: info.outputPath('registered-workspace-terminal.png') })
  } finally {
    execFileSync('docker', ['exec', codeContainer, 'rm', '-f', proof], { stdio: 'ignore' })
  }
})
