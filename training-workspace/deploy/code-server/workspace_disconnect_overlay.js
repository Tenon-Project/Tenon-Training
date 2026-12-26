/*
 * Lifecycle-aware UX for a Workspace-scoped code-server page.
 *
 * VS Code Web normally treats every WebSocket close as a transient network
 * failure and opens a reconnect modal.  A Workspace stop/delete is an
 * intentional lifecycle transition, so that modal is both noisy and
 * misleading.  This small immutable page hook replaces only that dialog with
 * a clear, non-retrying handoff back to the Panel.
 */
(() => {
  'use strict';

  // code-server may reload this injected asset without replacing the document.
  // Dispose the previous document-wide observer before installing the current
  // one, otherwise each reload would multiply lifecycle requests.
  if (typeof window.__tenonWorkspaceDisconnectOverlayCleanup === 'function') {
    window.__tenonWorkspaceDisconnectOverlayCleanup();
  }

  const OVERLAY_ID = 'tenon-workspace-disconnected';
  const PANEL_THEME_KEY = 'tenon-theme';
  const LIFECYCLE_ENDED_CLASS = 'tenon-workspace-lifecycle-ended';
  const RECONNECT_DIALOG_CLASS = 'tenon-workspace-reconnect-dialog';
  const MAX_LIFECYCLE_RETRIES = 5;

  function panelTheme() {
    const value = window.localStorage.getItem(PANEL_THEME_KEY);
    return value === 'dark' || value === 'light' ? value : null;
  }

  function syncPanelTheme() {
    const theme = panelTheme();
    if (!theme) return;
    document.body.classList.toggle('tenon-panel-dark', theme === 'dark');
    document.body.classList.toggle('tenon-panel-light', theme === 'light');
    // VS Code Web uses these body classes as the root theme selectors. Keep
    // them in sync with the Panel preference, including live storage changes.
    document.body.classList.toggle('vs-dark', theme === 'dark');
    document.body.classList.toggle('vs-light', theme === 'light');
    document.documentElement.style.colorScheme = theme;
  }

  function isReconnectDialog(node) {
    if (!(node instanceof HTMLElement)) return false;
    const text = (node.innerText || '').replace(/\s+/g, ' ');
    return /(reconnect|重新连接|重连)/i.test(text) &&
      /(reload window|reconnect now|重新加载|连接)/i.test(text);
  }

  function suppressReconnectDialog(node) {
    if (
      document.body &&
      !document.body.classList.contains(LIFECYCLE_ENDED_CLASS)
    ) {
      document.body.classList.add(LIFECYCLE_ENDED_CLASS);
    }
    if (!node.classList.contains(RECONNECT_DIALOG_CLASS)) {
      node.classList.add(RECONNECT_DIALOG_CLASS);
    }
    // code-server can rewrite its inline `display` while it schedules another
    // connection attempt. `hidden` is independent from that style and the
    // matching stylesheet below remains effective if the dialog is rendered
    // again. `inert` also prevents an obscured native button receiving focus.
    if (!node.hidden) node.hidden = true;
    if (!node.inert) node.inert = true;
    if (node.getAttribute('aria-hidden') !== 'true') {
      node.setAttribute('aria-hidden', 'true');
    }
  }

  function showLifecycleHandoff(panelUrl) {
    if (document.getElementById(OVERLAY_ID)) return;
    const overlay = document.createElement('div');
    overlay.id = OVERLAY_ID;
    overlay.setAttribute('role', 'alertdialog');
    overlay.setAttribute('aria-live', 'polite');
    overlay.innerHTML = `
      <div class="tenon-workspace-disconnected__card">
        <div class="tenon-workspace-disconnected__icon" aria-hidden="true">⌁</div>
        <h1>工作区连接已关闭</h1>
        <p>工作区可能已暂停或销毁。代码、Git 仓库和持久化配置不会因此丢失。</p>
        <p class="tenon-workspace-disconnected__hint">请返回面板查看工作区状态；需要继续使用时，从面板重新启动并打开 code-server。</p>
        <div class="tenon-workspace-disconnected__actions">
          <button type="button" data-action="panel">返回面板</button>
        </div>
      </div>`;
    const style = document.createElement('style');
    style.textContent = `
      #${OVERLAY_ID} {
        position: fixed; inset: 0; z-index: 2147483647; display: grid;
        place-items: center; background: #1e1e1e; color: #f1f1f1;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      }
      body.${LIFECYCLE_ENDED_CLASS} .monaco-dialog-modal-block.${RECONNECT_DIALOG_CLASS} {
        display: none !important; visibility: hidden !important; pointer-events: none !important;
      }
      body.tenon-panel-light #${OVERLAY_ID} {
        background: #f5f7fa; color: #1f2937;
      }
      #${OVERLAY_ID} .tenon-workspace-disconnected__card {
        width: min(520px, calc(100vw - 40px)); padding: 32px;
        border: 1px solid #454545; border-radius: 10px; background: #252526;
        box-shadow: 0 16px 48px #0008;
      }
      #${OVERLAY_ID} h1 { margin: 0 0 16px; font-size: 22px; font-weight: 600; }
      #${OVERLAY_ID} p { margin: 8px 0; color: #d4d4d4; line-height: 1.6; }
      #${OVERLAY_ID} .tenon-workspace-disconnected__hint { color: #9cdcfe; }
      #${OVERLAY_ID} .tenon-workspace-disconnected__icon { margin-bottom: 12px; color: #4fc1ff; font-size: 30px; }
      #${OVERLAY_ID} .tenon-workspace-disconnected__actions { display: flex; gap: 10px; margin-top: 24px; }
      #${OVERLAY_ID} button { border: 0; border-radius: 4px; padding: 8px 16px; cursor: pointer; color: #fff; background: #0e639c; }
      body.tenon-panel-light #${OVERLAY_ID} .tenon-workspace-disconnected__card {
        border-color: #d1d5db; background: #ffffff; box-shadow: 0 16px 48px #64748b44;
      }
      body.tenon-panel-light #${OVERLAY_ID} h1 { color: #111827; }
      body.tenon-panel-light #${OVERLAY_ID} p { color: #374151; }
      body.tenon-panel-light #${OVERLAY_ID} .tenon-workspace-disconnected__hint { color: #075985; }
      body.tenon-panel-light #${OVERLAY_ID} .tenon-workspace-disconnected__icon { color: #0369a1; }
    `;
    overlay.querySelector('[data-action="panel"]').addEventListener('click', () => {
      window.location.assign(panelUrl);
    });
    document.head.append(style);
    document.body.append(overlay);
  }

  function terminalPageUrl() {
    const endpoint = new URL('./_tenon/ended', window.location.href);
    endpoint.searchParams.set(
      'theme',
      document.body.classList.contains('tenon-panel-light') ? 'light' : 'dark',
    );
    return endpoint.toString();
  }

  function leaveWorkbenchForTerminalPage() {
    // The transient overlay prevents the native dialog from flashing while
    // navigation begins.  The Gateway terminal page is deliberately static,
    // which also terminates code-server's reconnect timers and network loop.
    const timer = window.setTimeout(() => {
      activeTimers.delete(timer);
      if (disposed) return;
      // The Gateway already proved this exact route lease ended (HTTP 410).
      // Script-opened tabs can close themselves; manually opened/reloaded tabs
      // may be blocked by the browser, in which case the static terminal page
      // still terminates reconnect loops and leaves a clear return action.
      try { window.close(); } catch { /* browser disallows script-close */ }
      if (!window.closed) window.location.replace(terminalPageUrl());
    }, 0);
    activeTimers.add(timer);
  }

  let disposed = false;
  let endedHandled = false;
  let heartbeatInFlight = false;
  const pendingDialogs = new WeakSet();
  const endedDialogs = new WeakSet();
  const retryTimers = new WeakMap();
  // Preserve each dialog's episode budget across code-server's in-place
  // script reload.  The entries are weak and therefore cannot retain a
  // detached workbench node.
  const retryAttempts = window.__tenonWorkspaceDisconnectRetryAttempts
    || new WeakMap();
  const lifecycleReads = window.__tenonWorkspaceDisconnectLifecycleReads
    || new WeakSet();
  const ownedLifecycleReads = new WeakSet();
  window.__tenonWorkspaceDisconnectRetryAttempts = retryAttempts;
  window.__tenonWorkspaceDisconnectLifecycleReads = lifecycleReads;
  const endedObservers = new WeakMap();
  const candidateObservers = new WeakMap();
  const candidateStates = new WeakMap();
  const activeTimers = new Set();
  const ownedNodeObservers = new Set();

  function reconnectDialogIsVisible(node) {
    if (!node.isConnected || node.hidden || node.getAttribute('aria-hidden') === 'true') return false;
    const style = window.getComputedStyle(node);
    return style.display !== 'none' && style.visibility !== 'hidden';
  }

  function clearRetryTimer(node) {
    const timer = retryTimers.get(node);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      activeTimers.delete(timer);
      retryTimers.delete(node);
    }
  }

  function resetReconnectEpisode(node) {
    clearRetryTimer(node);
    retryAttempts.delete(node);
    lifecycleReads.delete(node);
    ownedLifecycleReads.delete(node);
    const state = candidateStates.get(node);
    if (state) state.sawHidden = false;
    inspectDialog(node);
  }

  function observeReconnectCandidate(node) {
    if (candidateObservers.has(node)) return;
    const state = { sawHidden: !reconnectDialogIsVisible(node) };
    const observer = new MutationObserver(() => {
      if (disposed || endedDialogs.has(node) || !node.isConnected) return;
      const visible = reconnectDialogIsVisible(node);
      if (!visible) {
        state.sawHidden = true;
        return;
      }
      if (state.sawHidden) {
        resetReconnectEpisode(node);
      }
    });
    observer.observe(node, {
      attributes: true,
      attributeFilter: ['aria-hidden', 'class', 'hidden', 'style'],
      childList: true,
      subtree: true,
    });
    candidateStates.set(node, state);
    candidateObservers.set(node, observer);
    ownedNodeObservers.add(observer);
  }

  function keepDialogSuppressed(node) {
    suppressReconnectDialog(node);
    if (endedObservers.has(node)) return;
    const observer = new MutationObserver(() => suppressReconnectDialog(node));
    observer.observe(node, {
      attributes: true,
      attributeFilter: ['aria-hidden', 'class', 'hidden', 'style'],
    });
    endedObservers.set(node, observer);
    ownedNodeObservers.add(observer);
  }

  function scheduleLifecycleRetry(node) {
    if (disposed || retryTimers.has(node) || endedDialogs.has(node)) return;
    const attempts = retryAttempts.get(node) || 0;
    if (attempts >= MAX_LIFECYCLE_RETRIES) return;
    retryAttempts.set(node, attempts + 1);
    const delay = Math.min(4000, 1000 * (2 ** attempts));
    const timer = window.setTimeout(() => {
      activeTimers.delete(timer);
      retryTimers.delete(node);
      if (!disposed && node.isConnected) inspectDialog(node);
    }, delay);
    retryTimers.set(node, timer);
    activeTimers.add(timer);
  }

  async function lifecycleEnded() {
    const endpoint = new URL('./_tenon/lifecycle', window.location.href);
    const response = await window.fetch(endpoint, {
      cache: 'no-store',
      credentials: 'same-origin',
    });
    if (response.status !== 410) return null;
    const payload = await response.json();
    if (!payload || payload.state !== 'ended' || typeof payload.panel_url !== 'string') return null;
    const panelUrl = new URL(payload.panel_url);
    if (!/^https?:$/.test(panelUrl.protocol) || panelUrl.username || panelUrl.password) return null;
    return panelUrl.toString();
  }

  function inspectDialog(node) {
    if (disposed || !isReconnectDialog(node)) return;
    observeReconnectCandidate(node);
    if (endedDialogs.has(node)) {
      keepDialogSuppressed(node);
      return;
    }
    if (pendingDialogs.has(node) || retryTimers.has(node)) return;
    // A newly evaluated hook resumes the previous episode instead of issuing
    // another immediate read.  The instance that owns the prior read keeps
    // performing its scheduled retries normally.
    if (lifecycleReads.has(node) && !ownedLifecycleReads.has(node)) {
      ownedLifecycleReads.add(node);
      scheduleLifecycleRetry(node);
      return;
    }
    lifecycleReads.add(node);
    ownedLifecycleReads.add(node);
    pendingDialogs.add(node);
    void lifecycleEnded().then((panelUrl) => {
      // A replacement hook has already taken ownership of this document.
      // Never let a late result from a disposed generation create overlay
      // state, observers, or a navigation timer after its cleanup ran.
      if (disposed || !node.isConnected) return;
      if (!panelUrl) return;
      endedDialogs.add(node);
      keepDialogSuppressed(node);
      handleConfirmedEnd(panelUrl);
    }).catch(() => undefined).finally(() => {
      // A 200/rejected request is a recoverable state, not a permanent
      // decision.  Keep this marker only while the request is in flight so a
      // later 410 for the same code-server dialog is observed.
      pendingDialogs.delete(node);
      if (disposed) return;
      if (!endedDialogs.has(node) && node.isConnected) scheduleLifecycleRetry(node);
    });
  }

  function handleConfirmedEnd(panelUrl) {
    if (disposed || endedHandled) return;
    endedHandled = true;
    showLifecycleHandoff(panelUrl);
    leaveWorkbenchForTerminalPage();
  }

  // A confirmed stop should not depend on VS Code showing a particular
  // localized reconnect dialog. The lightweight session-bound Gateway
  // check also handles an editor that never presents a disconnect modal.
  function scheduleLifecycleHeartbeat() {
    if (disposed || endedHandled) return;
    const timer = window.setTimeout(() => {
      activeTimers.delete(timer);
      if (disposed || endedHandled) return;
      // Reconnect dialogs already own their bounded retry episode.
      // Do not create a second request stream for the same disconnection.
      const hasReconnect = Array.from(document.querySelectorAll('.monaco-dialog-modal-block'))
        .some(node => isReconnectDialog(node) && reconnectDialogIsVisible(node));
      if (hasReconnect) { scheduleLifecycleHeartbeat(); return; }
      if (!heartbeatInFlight) {
        heartbeatInFlight = true;
        void lifecycleEnded().then((panelUrl) => {
          if (panelUrl) handleConfirmedEnd(panelUrl);
        }).catch(() => undefined).finally(() => {
          heartbeatInFlight = false;
          scheduleLifecycleHeartbeat();
        });
      }
    }, 15000);
    activeTimers.add(timer);
  }

  function inspectAddedNode(node) {
    if (!(node instanceof Element)) return;
    if (node.matches('.monaco-dialog-modal-block')) {
      if (candidateStates.has(node)) resetReconnectEpisode(node);
      inspectDialog(node);
    }
    for (const dialog of node.querySelectorAll('.monaco-dialog-modal-block')) {
      if (candidateStates.has(dialog)) resetReconnectEpisode(dialog);
      inspectDialog(dialog);
    }
  }

  const observer = new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.addedNodes) inspectAddedNode(node);
    }
  });
  observer.observe(document.documentElement, {
    childList: true,
    subtree: true,
  });
  function onStorage(event) {
    if (event.key === PANEL_THEME_KEY) syncPanelTheme();
  }
  window.__tenonWorkspaceDisconnectOverlayCleanup = () => {
    disposed = true;
    observer.disconnect();
    for (const timer of activeTimers) window.clearTimeout(timer);
    activeTimers.clear();
    for (const nodeObserver of ownedNodeObservers) nodeObserver.disconnect();
    ownedNodeObservers.clear();
    window.removeEventListener('storage', onStorage);
  };
  window.addEventListener('storage', onStorage);
  syncPanelTheme();
  scheduleLifecycleHeartbeat();
  for (const node of document.querySelectorAll('.monaco-dialog-modal-block')) {
    inspectDialog(node);
  }
})();
