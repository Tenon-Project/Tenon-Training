import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { exchangeWorkspaceSession, type WorkspaceIdeTicket } from '../../frontend/composables/workspaceSession.ts'

const PROJECT_ID = '43ebdddd-8bf3-4631-8c4f-00f3561e6a9e'
const WORKSPACE_ID = 'c1b7ffb5-179d-4ae4-83f6-66354dc6c6e0'
const BASE_PATH_IDE =
  `http://127.0.0.1/panel/plugins/training/${PROJECT_ID}/workspaces/${WORKSPACE_ID}/code-server`
const BASE_PATH_EXCHANGE = `${BASE_PATH_IDE}/_session`

function baseTicket(overrides: Partial<WorkspaceIdeTicket> = {}): WorkspaceIdeTicket {
  return {
    ticket: 'wrt2.e2e-key-1.c2Vzc2lvbi10aWNrZXQ',
    workspace_id: WORKSPACE_ID,
    expires_at: Math.floor(Date.now() / 1000) + 59,
    session_exchange_url: BASE_PATH_EXCHANGE,
    ide_url: BASE_PATH_IDE,
    ...overrides,
  }
}

describe('exchangeWorkspaceSession', () => {
  let submitSpy: ReturnType<typeof vi.spyOn>

  beforeEach(() => {
    document.body.innerHTML = ''
    submitSpy = vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(() => undefined)
  })

  afterEach(() => {
    submitSpy.mockRestore()
    document.body.innerHTML = ''
  })

  it('submits the ticket as a top-level form post for base-path style endpoints', async () => {
    await expect(exchangeWorkspaceSession(WORKSPACE_ID, baseTicket())).resolves.toBeUndefined()

    expect(submitSpy).toHaveBeenCalledTimes(1)
    const forms = document.body.querySelectorAll('form')
    expect(forms.length).toBe(1)
    const form = forms[0]
    expect(form.method).toBe('post')
    expect(form.action).toBe(BASE_PATH_EXCHANGE)
    const input = form.querySelector('input[name="ticket"]')
    expect(input?.getAttribute('type')).toBe('hidden')
    expect(input?.getAttribute('value')).toBe('wrt2.e2e-key-1.c2Vzc2lvbi10aWNrZXQ')
  })

  it('posts a preview ticket from a separate document rather than the admin page', async () => {
    const previewDocument = document.implementation.createHTMLDocument('Isolated preview')
    await exchangeWorkspaceSession(WORKSPACE_ID, baseTicket(), previewDocument)
    expect(document.body.querySelector('form')).toBeNull()
    const form = previewDocument.body.querySelector('form')!
    expect(form.method).toBe('post')
    expect(form.action).toBe(BASE_PATH_EXCHANGE)
    expect(form.querySelector('input[name="ticket"]')?.getAttribute('value')).toBe(baseTicket().ticket)
    expect(submitSpy).toHaveBeenCalledTimes(1)
  })

  it('accepts subdomain style endpoints with matching /_session exchange', async () => {
    const host = `ws-${WORKSPACE_ID.replaceAll('-', '')}.example.test`
    await expect(
      exchangeWorkspaceSession(WORKSPACE_ID, baseTicket({
        ide_url: `http://${host}/`,
        session_exchange_url: `http://${host}/_session`,
      })),
    ).resolves.toBeUndefined()
    expect(submitSpy).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['rejects a pre-hardening wrt1 ticket', { ticket: 'wrt1.e2e-key-1.c2Nvcml1cy10aWNrZXQ' }],
    ['rejects an unknown ticket version', { ticket: 'wrt3.e2e-key-1.c2Vzc2lvbi10aWNrZXQ' }],
    ['rejects a non-prefixed ticket', { ticket: 'unsigned-ticket' }],
    ['rejects an expired ticket', { expires_at: Math.floor(Date.now() / 1000) - 1 }],
    ['rejects a ticket for another workspace', { workspace_id: '11111111-2222-4333-8444-555555555555' }],
    ['rejects an ide url on an explicit non-standard port', {
      ide_url: BASE_PATH_IDE.replace('http://127.0.0.1', 'http://127.0.0.1:8080'),
      session_exchange_url: BASE_PATH_EXCHANGE.replace('http://127.0.0.1', 'http://127.0.0.1:8080'),
    }],
    ['rejects an exchange url on a different origin', {
      session_exchange_url: BASE_PATH_EXCHANGE.replace('127.0.0.1', '127.0.0.2'),
    }],
    ['rejects an ide url whose base path does not embed the project and workspace', {
      ide_url: 'http://127.0.0.1/panel/plugins/training/deadbeef-0000-4000-8000-000000000000/workspaces/deadbeef-0000-4000-8000-000000000001/code-server',
    }],
    ['rejects an exchange url on the wrong path', {
      session_exchange_url: `${BASE_PATH_IDE}/session`,
    }],
  ])('%s', async (_label, overrides) => {
    await expect(exchangeWorkspaceSession(WORKSPACE_ID, baseTicket(overrides))).rejects.toThrow(
      'Workspace IDE 票据响应无效',
    )
    expect(submitSpy).not.toHaveBeenCalled()
  })
})
