export interface WorkspaceIdeTicket {
  ticket: string
  workspace_id: string
  expires_at: number
  session_exchange_url: string
  ide_url: string
}

export async function exchangeWorkspaceSession(
  workspaceId: string,
  value: WorkspaceIdeTicket,
  navigationDocument: Document = document,
): Promise<void> {
  const ide = workspaceEndpoint(value.ide_url, workspaceId, '/')
  const exchange = workspaceEndpoint(
    value.session_exchange_url,
    workspaceId,
    '/_session',
    ide,
  )
  if (!exchange || !ide || exchange.origin !== ide.origin
    || value.workspace_id !== workspaceId
    || !value.ticket.startsWith('wrt2.')
    || !Number.isSafeInteger(value.expires_at)
    || value.expires_at <= Math.floor(Date.now() / 1000)) {
    throw new Error('Workspace IDE 票据响应无效')
  }

  // 顶层表单导航让浏览器在独立 Workspace 域名上写入 host-only 会话 Cookie。
  // 票据始终在请求体中，不进入 URL、历史记录或前端存储。
  const form = navigationDocument.createElement('form')
  form.method = 'post'
  form.action = exchange.href
  const ticket = navigationDocument.createElement('input')
  ticket.type = 'hidden'
  ticket.name = 'ticket'
  ticket.value = value.ticket
  form.append(ticket)
  navigationDocument.body.append(form)
  form.submit()
}

function workspaceEndpoint(
  value: string,
  workspaceId: string,
  pathname: '/_session' | '/',
  ide: URL | null = null,
): URL | null {
  try {
    const url = new URL(value)
    const expectedLabel = `ws-${workspaceId.replaceAll('-', '')}.`
    if (!['https:', 'http:'].includes(url.protocol)
      || url.username
      || url.password
      || url.search
      || url.hash
      || (url.origin !== window.location.origin && ![80, 443, 18443, 0].includes(url.port ? Number(url.port) : 0))) return null

    if (pathname === '/') {
      const isSubdomain = url.pathname === '/'
        && url.hostname.toLowerCase().startsWith(expectedLabel)
      const projectUuid = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
      const isBasePath = new RegExp(
        `^/.+/${projectUuid}/workspaces/${workspaceId}/code-server$`,
        'i',
      ).test(url.pathname)
      if (!isSubdomain && !isBasePath) return null
    } else if (ide === null) {
      if (url.pathname !== '/_session'
        || !url.hostname.toLowerCase().startsWith(expectedLabel)) return null
    } else if (url.origin !== ide.origin
      || url.pathname !== (ide.pathname === '/' ? '/_session' : `${ide.pathname}/_session`)) {
      return null
    }
    return url
  } catch {
    return null
  }
}
