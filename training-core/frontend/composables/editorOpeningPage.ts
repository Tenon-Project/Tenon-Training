// Keep this renderer identical in the two independently packaged plugins.
// Same presentation for holding and frontend loading; callers supply stage-specific copy.
// No dynamic markup, script, credentials or third-party network requests.
export function renderEditorOpeningPage(tab: Window, title: string, description: string, language: string): void {
  const doc = tab.document
  doc.documentElement.lang = language || 'en'
  const host = document.querySelector('.v-application')
  doc.documentElement.dataset.theme = host?.classList.contains('v-theme--dark') || (!host && window.matchMedia?.('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light'
  doc.title = title + ' | Tenon'
  const css = doc.createElement('style')
  css.textContent = `
    :root { color-scheme: light dark; font-family: system-ui, -apple-system, sans-serif; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; background: #f3f5f8; color: #172238; }
    main { width: min(100%, 430px); padding: 32px; text-align: center; border: 1px solid #dce2eb; border-radius: 14px; background: #fff; box-shadow: 0 12px 40px #17223812; }
    .brand { display: flex; align-items: center; justify-content: center; gap: 10px; color: #185fb3; font-weight: 650; font-size: 20px; }
    .mark { display: block; width: 36px; height: 36px; object-fit: contain; }
    h1 { font-size: 20px; font-weight: 600; line-height: 1.35; margin: 25px 0 8px; }
    p { margin: 0; color: #586579; font-size: 14px; line-height: 1.6; }
    progress { display: block; margin: 25px auto 0; width: 32px; height: 32px; appearance: none; border: 3px solid #dce7f5; border-top-color: #185fb3; border-radius: 50%; background: transparent; animation: spin 1s linear infinite; }
    progress::-webkit-progress-bar { display: none; }
    progress::-webkit-progress-value { display: none; }
    progress::-moz-progress-bar { display: none; }
    @keyframes spin { to { transform: rotate(1turn); } }
    @media (prefers-reduced-motion: reduce) { progress { animation-duration: 6s; } }
    :root[data-theme="dark"] body { background: #18191b; color: #e6edf7; } :root[data-theme="dark"] main { background: #252629; border-color: #354358; box-shadow: none; } :root[data-theme="dark"] .brand { color: #9bc6ff; } :root[data-theme="dark"] p { color: #bac5d5; } :root[data-theme="dark"] progress { border-color: #42536c; border-top-color: #9bc6ff; }
    @media (forced-colors: active) { progress { forced-color-adjust: none; border-color: Canvas; border-top-color: CanvasText; } }
  `
  doc.head.querySelector('style[data-tenon-editor-opening]')?.remove()
  css.dataset.tenonEditorOpening = ''
  doc.head.append(css)
  const main = doc.createElement('main')
  const brand = doc.createElement('div')
  brand.className = 'brand'
  const mark = doc.createElement('img')
  mark.className = 'mark'
  mark.setAttribute('aria-hidden', 'true')
  mark.alt = ''
  mark.src = new URL('/favicon.svg', window.location.origin).href
  mark.width = 36
  mark.height = 36
  brand.append(mark, doc.createTextNode('Tenon'))
  const heading = doc.createElement('h1')
  heading.textContent = title
  const progress = doc.createElement('progress')
  progress.setAttribute('aria-label', title)
  main.setAttribute('role', 'status')
  main.setAttribute('aria-live', 'polite')
  main.append(brand, heading)
  if (description) {
    const hint = doc.createElement('p')
    hint.textContent = description
    main.append(hint)
  }
  main.append(progress)
  doc.body.replaceChildren(main)
}
