/* Read-only xterm renderer for untrusted training output. */
(() => {
  'use strict';
  const nonce = document.currentScript?.nonce || '';
  const ESC = '\x1b';
  const MAX_PENDING = 4 * 1024 * 1024;
  // Keep only text, line movement, SGR and erase-line. All control strings are
  // stripped before xterm sees them, including split OSC hyperlinks/clipboard.
  function createFilter() {
    let mode = 'text', params = '';
    return {
      reset() { mode = 'text'; params = ''; },
      write(input) {
        let result = '';
        for (const ch of String(input)) {
          const code = ch.codePointAt(0);
          if (mode === 'string' || mode === 'stringEscape') {
            if (ch === '\x07' || code === 0x9c || (mode === 'stringEscape' && ch === '\\')) mode = 'text';
            else mode = ch === ESC ? 'stringEscape' : 'string';
            continue;
          }
          if (ch === ESC) { mode = 'escape'; params = ''; continue; }
          if ([0x90, 0x98, 0x9d, 0x9e, 0x9f].includes(code)) { mode = 'string'; continue; }
          if (code === 0x9b) { mode = 'csi'; params = ''; continue; }
          if (mode === 'escape' || mode === 'escapeIntermediate') {
            if (mode === 'escape' && ch === '[') { mode = 'csi'; params = ''; }
            else if (mode === 'escape' && ']PX^_'.includes(ch)) mode = 'string';
            else if (code >= 0x20 && code <= 0x2f) mode = 'escapeIntermediate';
            else mode = 'text';
            continue;
          }
          if (mode === 'csi' || mode === 'csiDiscard') {
            if (code >= 0x40 && code <= 0x7e) {
              if (mode === 'csi') {
                const sgr = ch === 'm' && /^[0-9;:]*$/.test(params) && params.split(/[;:]/).every(part => !part || (part.length <= 3 && Number(part) <= 255));
                if (sgr || (ch === 'K' && ['', '0', '1', '2'].includes(params))) result += ESC + '[' + params + ch;
              }
              mode = 'text'; params = '';
            } else if (mode === 'csi') {
              if (params.length < 80 && code >= 0x20 && code <= 0x3f) params += ch;
              else mode = 'csiDiscard';
            }
            continue;
          }
          if (ch === '\r' || ch === '\n' || ch === '\t' || ch === '\b' || (code >= 0x20 && !(code >= 0x7f && code <= 0x9f))) result += ch;
        }
        return result;
      },
    };
  }
  function readTheme(host) {
    const styles = getComputedStyle(host);
    const variable = (name, fallback) => styles.getPropertyValue('--vscode-' + name).trim() || fallback;
    const dark = document.body.classList.contains('vscode-dark') || document.body.classList.contains('vscode-high-contrast') || (!document.body.classList.contains('vscode-light') && !document.body.classList.contains('vscode-high-contrast-light') && matchMedia('(prefers-color-scheme: dark)').matches);
    const foreground = variable('terminal-foreground', variable('editor-foreground', variable('foreground', dark ? '#cccccc' : '#222222')));
    const background = variable('terminal-background', variable('editor-background', dark ? '#1e1e1e' : '#ffffff'));
    const theme = {foreground, background, cursor: foreground, selectionBackground: variable('terminal-selectionBackground', dark ? '#264f78' : '#add6ff')};
    const names = ['Black','Red','Green','Yellow','Blue','Magenta','Cyan','White','BrightBlack','BrightRed','BrightGreen','BrightYellow','BrightBlue','BrightMagenta','BrightCyan','BrightWhite'];
    names.forEach((name) => {const color = variable('terminal-ansi'+name, ''); if (color) theme[name[0].toLowerCase()+name.slice(1)] = color;});
    return theme;
  }
  // The xterm DOM renderer creates dynamic style sheets. Nonce only these
  // trusted elements rather than weakening the webview CSP with unsafe-inline.
  function nonceDocument() {
    if (!nonce) return document;
    return new Proxy(document, {
      get(target, property) {
        if (property === 'createElement') return (tag, ...args) => {
          const element = target.createElement(tag, ...args);
          if (String(tag).toLowerCase() === 'style') element.nonce = nonce;
          return element;
        };
        const value = Reflect.get(target, property, target);
        return typeof value === 'function' ? value.bind(target) : value;
      },
    });
  }
  function create(host, options = {}) {
    const filter = createFilter();
    let follow = options.autoScroll !== false, disposed = false, writing = false, resetPending = false, frame = 0;
    let queue = [], pendingSize = 0, viewEpoch = 0, anchor;
    const styles = getComputedStyle(host);
    const theme = readTheme(host);
    let themeKey = JSON.stringify(theme);
    const term = new window.Terminal({
      disableStdin: true, convertEol: true, scrollback: 5000, scrollOnUserInput: false,
      cursorBlink: false, cursorInactiveStyle: 'none',
      fontFamily: styles.getPropertyValue('--vscode-editor-font-family').trim() || 'monospace',
      fontSize: Math.min(18, Math.max(11, parseFloat(styles.getPropertyValue('--vscode-editor-font-size')) || 12)),
      theme, documentOverride: nonceDocument(), linkHandler: {activate() {}},
    });
    const fitAddon = new window.FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    host.classList.add('training-log-terminal');
    term.open(host);
    if (term.textarea) { term.textarea.readOnly = true; term.textarea.setAttribute('aria-readonly', 'true'); }
    const interaction = () => { viewEpoch++; };
    const events = ['wheel', 'pointerdown', 'touchstart', 'keydown'];
    for (const event of events) host.addEventListener(event, interaction, {capture: true, passive: true});
    function releaseAnchor() { anchor?.marker?.dispose(); anchor = undefined; }
    function captureAnchor() {
      releaseAnchor();
      if (follow || disposed) return;
      const buffer = term.buffer.active;
      anchor = {marker: term.registerMarker(buffer.viewportY - buffer.baseY - buffer.cursorY), line: buffer.viewportY, epoch: viewEpoch};
    }
    function restoreAnchor() {
      if (disposed) return;
      if (follow) term.scrollToBottom();
      else if (anchor && anchor.epoch === viewEpoch) term.scrollToLine(anchor.marker ? (anchor.marker.isDisposed ? 0 : anchor.marker.line) : anchor.line);
      releaseAnchor();
    }
    function fit() {
      if (disposed || !host.isConnected || !host.clientHeight || !host.clientWidth) return;
      if (!writing) captureAnchor();
      fitAddon.fit();
      if (!writing) restoreAnchor();
    }
    function updateLayout() {
      if (frame || disposed) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const next = readTheme(host), key = JSON.stringify(next);
        if (key !== themeKey) { term.options.theme = next; themeKey = key; }
        fit();
      });
    }
    const resize = new ResizeObserver(updateLayout);
    resize.observe(host);
    const mutation = new MutationObserver(updateLayout);
    mutation.observe(document.body, {attributes: true, attributeFilter: ['class', 'style']});
    mutation.observe(document.documentElement, {attributes: true, attributeFilter: ['class', 'style']});
    function drain() {
      if (disposed || writing) return;
      if (resetPending) { releaseAnchor(); term.reset(); resetPending = false; }
      if (!queue.length) return;
      const next = queue.shift(); pendingSize -= next.length;
      captureAnchor(); writing = true;
      term.write(next, () => {
        writing = false;
        if (disposed) return;
        if (!resetPending) restoreAnchor();
        else releaseAnchor();
        drain();
      });
    }
    function write(text) {
      if (disposed) return;
      let safe = filter.write(text);
      if (!safe) return;
      // Protect the webview from exceptionally large producers without silently
      // losing normal ordered chunks. The visible omission marker is localized.
      if (safe.length + pendingSize > MAX_PENDING) {
        queue = []; pendingSize = 0;
        const notice = document.documentElement.lang.startsWith('zh') ? '[日志渲染积压，已省略部分较早输出]' : '[Log rendering backlog: some earlier output omitted]';
        safe = ESC + '[0m\r\n' + notice + '\r\n' + safe.slice(-MAX_PENDING / 2);
        // A truncated string may start inside a valid SGR, but never inside OSC.
      }
      queue.push(safe); pendingSize += safe.length; drain();
    }
    function reset() {
      if (disposed) return;
      queue = []; pendingSize = 0; filter.reset(); resetPending = true; drain();
    }
    function setAutoScroll(enabled) {
      if (disposed || follow === Boolean(enabled)) return;
      follow = Boolean(enabled);
      if (follow) { releaseAnchor(); term.scrollToBottom(); }
      else if (writing) captureAnchor();
    }
    function dispose() {
      if (disposed) return;
      disposed = true; queue = []; releaseAnchor(); resize.disconnect(); mutation.disconnect();
      if (frame) cancelAnimationFrame(frame);
      for (const event of events) host.removeEventListener(event, interaction, true);
      term.dispose(); host.classList.remove('training-log-terminal');
    }
    updateLayout();
    return Object.freeze({write, reset, setAutoScroll, dispose, fit});
  }
  window.TenonTrainingLogTerminal = Object.freeze({create});
})();
