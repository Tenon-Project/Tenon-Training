import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const overlaySource = readFileSync(
  resolve(process.cwd(), '../src/plugins/training/training-workspace/deploy/code-server/workspace_disconnect_overlay.js'),
  'utf8',
)

async function flushObserver(): Promise<void> {
  await new Promise<void>(resolve => queueMicrotask(resolve))
  await new Promise<void>(resolve => setTimeout(resolve, 20))
}

function lifecycleResponse(status: number, payload: object): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

describe('workspace disconnect overlay', () => {
  beforeEach(() => {
    ;(window as unknown as { __tenonWorkspaceDisconnectOverlayCleanup?: () => void }).__tenonWorkspaceDisconnectOverlayCleanup?.()
    document.body.innerHTML = ''
    window.localStorage.clear()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.spyOn(window.location, 'replace').mockImplementation(() => {})
    vi.spyOn(window, 'close').mockImplementation(() => {})
  })

  it('replaces a reconnect dialog only after Gateway confirms the workspace ended', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(lifecycleResponse(410, {
      state: 'ended',
      panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
    })))
    window.localStorage.setItem('tenon-theme', 'light')
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
    document.body.append(dialog)
    await flushObserver()

    const overlay = document.getElementById('tenon-workspace-disconnected')
    expect(overlay?.getAttribute('role')).toBe('alertdialog')
    expect(overlay?.textContent).toContain('工作区已关闭')
    expect(overlay?.textContent).toContain('返回面板')
    expect(dialog.hidden).toBe(true)
    expect(dialog.inert).toBe(true)
    expect(dialog.classList.contains('tenon-workspace-reconnect-dialog')).toBe(true)
    expect(document.body.classList.contains('tenon-workspace-lifecycle-ended')).toBe(true)
    expect(document.body.classList.contains('tenon-panel-light')).toBe(true)
    expect(document.documentElement.style.colorScheme).not.toBe('light')
    expect(document.body.classList.contains('vs-light')).toBe(false)
    const card = overlay?.querySelector<HTMLElement>('.tenon-workspace-disconnected__card')
    expect(card?.textContent).toContain('工作区已关闭')
    expect(card?.querySelectorAll('p')).toHaveLength(0)
    expect(document.head.textContent).toContain('background: #ffffff')
    expect(document.head.textContent).toContain('color: #111827')
    expect(document.head.textContent).toContain('display: none !important')
    await vi.waitFor(() => expect(window.close).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect(window.location.replace).toHaveBeenCalledWith(
      'http://localhost:3000/panel/plugins/training/project-1/workspaces/workspace-1/code-server/_tenon/ended?theme=light',
    ))
  })

  it('keeps the real workbench user theme and uses it for the terminal handoff', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(lifecycleResponse(410, {
      state: 'ended', panel_url: 'https://panel.example.test/projects/project-1',
    })))
    window.localStorage.setItem('tenon-theme', 'light')
    document.body.classList.remove('vs-light', 'vs-dark')
    const workbench = document.createElement('div')
    workbench.className = 'monaco-workbench vs-dark vscode-theme-defaults-themes-dark_modern-json'
    document.body.append(workbench)
    window.eval(overlaySource)
    expect(workbench.classList.contains('vs-dark')).toBe(true)
    expect(document.body.classList.contains('vs-light')).toBe(false)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
    document.body.append(dialog)
    await flushObserver()
    expect(document.body.classList.contains('tenon-panel-dark')).toBe(true)
    expect(workbench.classList.contains('vs-dark')).toBe(true)
    await vi.waitFor(() => expect(window.location.replace).toHaveBeenCalledWith(expect.stringContaining('theme=dark')))
  })

  it('keeps a confirmed-ended reconnect dialog suppressed when code-server mutates its inline style', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(lifecycleResponse(410, {
      state: 'ended',
      panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
    })))
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reconnect Now'
    document.body.append(dialog)
    await flushObserver()

    dialog.hidden = false
    dialog.inert = false
    dialog.style.display = 'block'
    dialog.classList.remove('tenon-workspace-reconnect-dialog')
    dialog.setAttribute('aria-hidden', 'false')
    await flushObserver()

    expect(dialog.hidden).toBe(true)
    expect(dialog.inert).toBe(true)
    expect(dialog.classList.contains('tenon-workspace-reconnect-dialog')).toBe(true)
    expect(dialog.getAttribute('aria-hidden')).toBe('true')
  })

  it('leaves the native reconnect dialog available for a transient Gateway recovery', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(lifecycleResponse(200, { state: 'recovering' })))
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
    document.body.append(dialog)
    await flushObserver()

    expect(document.getElementById('tenon-workspace-disconnected')).toBeNull()
    expect(dialog.hidden).toBe(false)
    expect(dialog.inert).toBe(false)
    expect(window.close).not.toHaveBeenCalled()
    expect(window.location.replace).not.toHaveBeenCalled()
  })

  it('rechecks the same dialog when recovery later becomes an intentional stop', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
      .mockResolvedValueOnce(lifecycleResponse(410, {
        state: 'ended',
        panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
      }))
    vi.stubGlobal('fetch', fetch)
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
    document.body.append(dialog)
    await flushObserver()
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(dialog.hidden).toBe(false)

    await new Promise(resolve => setTimeout(resolve, 1050))
    await flushObserver()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(dialog.hidden).toBe(true)
    expect(document.getElementById('tenon-workspace-disconnected')).not.toBeNull()
  })

  it('retries a failed lifecycle request for the same still-mounted dialog', async () => {
    const fetch = vi.fn()
      .mockRejectedValueOnce(new Error('temporary gateway failure'))
      .mockResolvedValueOnce(lifecycleResponse(410, {
        state: 'ended',
        panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
      }))
    vi.stubGlobal('fetch', fetch)
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const dialog = document.createElement('div')
    dialog.className = 'monaco-dialog-modal-block'
    dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
    document.body.append(dialog)
    await flushObserver()
    expect(fetch).toHaveBeenCalledTimes(1)

    await new Promise(resolve => setTimeout(resolve, 1050))
    await flushObserver()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(dialog.hidden).toBe(true)
  })

  it('bounds recoverable lifecycle retries for a still-mounted reconnect dialog', async () => {
    vi.useFakeTimers()
    try {
      const fetch = vi.fn().mockResolvedValue(lifecycleResponse(200, { state: 'recovering' }))
      vi.stubGlobal('fetch', fetch)
      window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
      window.eval(overlaySource)
      const dialog = document.createElement('div')
      dialog.className = 'monaco-dialog-modal-block'
      dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(16000)

      // One immediate read plus five finite backoff reads; a persistent 200
      // must never keep a stopped IDE polling forever.
      expect(fetch).toHaveBeenCalledTimes(6)
      expect(dialog.hidden).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('starts a fresh bounded lifecycle budget when the same reconnect node recovers and reappears', async () => {
    vi.useFakeTimers()
    try {
      const fetch = vi.fn()
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(410, {
          state: 'ended',
          panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
        }))
      vi.stubGlobal('fetch', fetch)
      window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
      window.eval(overlaySource)
      const dialog = document.createElement('div')
      dialog.className = 'monaco-dialog-modal-block'
      dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(16000)
      expect(fetch).toHaveBeenCalledTimes(6)

      // A recovered dialog can retain the same DOM element.  A later visible
      // reconnect is a new episode, so it receives a fresh finite budget.
      dialog.hidden = true
      await new Promise<void>(resolve => queueMicrotask(resolve))
      dialog.hidden = false
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(16000)

      expect(fetch).toHaveBeenCalledTimes(7)
      expect(dialog.hidden).toBe(true)
      expect(document.getElementById('tenon-workspace-disconnected')).not.toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('disposes a reloaded script instance without multiplying its pending retry budget', async () => {
    vi.useFakeTimers()
    try {
      const fetch = vi.fn().mockResolvedValue(lifecycleResponse(200, { state: 'recovering' }))
      vi.stubGlobal('fetch', fetch)
      window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
      window.eval(overlaySource)
      const dialog = document.createElement('div')
      dialog.className = 'monaco-dialog-modal-block'
      dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(0)
      expect(fetch).toHaveBeenCalledTimes(1)

      window.eval(overlaySource)
      await vi.advanceTimersByTimeAsync(16000)

      // The second script continues the first episode's remaining budget;
      // its cleanup canceled the old timer and listener before it could add
      // another independent retry chain.
      expect(fetch.mock.calls.length).toBeGreaterThan(1)
      expect(fetch.mock.calls.length).toBeLessThanOrEqual(6)
    } finally {
      vi.useRealTimers()
    }
  })

  it('ignores a disposed generation when its in-flight lifecycle request ends late', async () => {
    vi.useFakeTimers()
    try {
      const first = deferred<Response>()
      const fetch = vi.fn()
        .mockReturnValueOnce(first.promise)
        .mockResolvedValueOnce(lifecycleResponse(410, {
          state: 'ended',
          panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
        }))
      vi.stubGlobal('fetch', fetch)
      window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
      window.eval(overlaySource)
      const dialog = document.createElement('div')
      dialog.className = 'monaco-dialog-modal-block'
      dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      expect(fetch).toHaveBeenCalledTimes(1)

      // The second evaluation disposes the first hook before its request
      // completes. Its late 410 must not create any UI or timer resources.
      window.eval(overlaySource)
      first.resolve(lifecycleResponse(410, {
        state: 'ended',
        panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
      }))
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await new Promise<void>(resolve => queueMicrotask(resolve))
      expect(document.getElementById('tenon-workspace-disconnected')).toBeNull()
      expect(window.location.replace).not.toHaveBeenCalled()

      // The current generation owns the remaining episode and creates the
      // single legitimate handoff when it receives its own 410.
      await vi.advanceTimersByTimeAsync(1000)
      await vi.advanceTimersByTimeAsync(16000)
      expect(fetch).toHaveBeenCalledTimes(2)
      expect(document.querySelectorAll('#tenon-workspace-disconnected')).toHaveLength(1)
      expect(window.location.replace).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('starts a new bounded episode when the same reconnect node is removed and reinserted', async () => {
    vi.useFakeTimers()
    try {
      const fetch = vi.fn()
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(200, { state: 'recovering' }))
        .mockResolvedValueOnce(lifecycleResponse(410, {
          state: 'ended',
          panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
        }))
      vi.stubGlobal('fetch', fetch)
      window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
      window.eval(overlaySource)
      const dialog = document.createElement('div')
      dialog.className = 'monaco-dialog-modal-block'
      dialog.textContent = 'Disconnected. Attempting to reconnect... Reload Window'
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(16000)
      expect(fetch).toHaveBeenCalledTimes(6)

      dialog.remove()
      document.body.append(dialog)
      await new Promise<void>(resolve => queueMicrotask(resolve))
      await vi.advanceTimersByTimeAsync(16000)

      // The reinserted node starts a new episode: one recoverable response
      // consumes its first retry slot, then the next read owns the terminal
      // handoff. It must not revive any timer from the exhausted episode.
      expect(fetch).toHaveBeenCalledTimes(8)
      expect(dialog.hidden).toBe(true)
      expect(document.querySelectorAll('#tenon-workspace-disconnected')).toHaveLength(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not duplicate the handoff and returns to the Gateway-provided Panel URL', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(lifecycleResponse(410, {
      state: 'ended',
      panel_url: 'https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces',
    })))
    window.localStorage.setItem('tenon-theme', 'dark')
    window.history.replaceState({}, '', '/panel/plugins/training/project-1/workspaces/workspace-1/code-server/')
    window.eval(overlaySource)
    const first = document.createElement('div')
    first.className = 'monaco-dialog-modal-block'
    first.textContent = '重新连接 重新加载窗口'
    const second = first.cloneNode(true)
    document.body.append(first, second)
    await flushObserver()
    expect(document.querySelectorAll('#tenon-workspace-disconnected')).toHaveLength(1)

    const assign = vi.spyOn(window.location, 'assign').mockImplementation(() => {})
    const button = document.querySelector<HTMLButtonElement>('[data-action="panel"]')
    button?.click()
    expect(assign).toHaveBeenCalledWith('https://panel.example.test/plugins/training-workspace/projects/project-1/workspaces')
  })
})


it('closes a script-opened editor on confirmed terminal lifecycle even without a reconnect dialog', async () => {
  const prior = (window as unknown as { __tenonWorkspaceDisconnectOverlayCleanup?: () => void }).__tenonWorkspaceDisconnectOverlayCleanup
  prior?.()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
  vi.useFakeTimers()
  const close = vi.spyOn(window, 'close').mockImplementation(() => {})
  vi.spyOn(window.location, 'replace').mockImplementation(() => {})
  const fetch = vi.fn().mockResolvedValueOnce(lifecycleResponse(200, { state: 'active' }))
    .mockResolvedValueOnce(lifecycleResponse(410, { state: 'ended', panel_url: 'https://panel.example.test/projects/project-1' }))
  vi.stubGlobal('fetch', fetch)
  try {
    window.eval(overlaySource)
    await vi.advanceTimersByTimeAsync(15001)
    expect(close).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(15010)
    expect(close).toHaveBeenCalledTimes(1)
    expect(document.getElementById('tenon-workspace-disconnected')).not.toBeNull()
  } finally {
    ;(window as unknown as { __tenonWorkspaceDisconnectOverlayCleanup?: () => void }).__tenonWorkspaceDisconnectOverlayCleanup?.()
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }
})
