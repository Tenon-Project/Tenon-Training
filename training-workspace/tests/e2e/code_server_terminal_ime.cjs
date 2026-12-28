/* Real Chromium + code-server PTY/readline, not an input DOM mock.
 * Run with a locally built IDE image:
 * NODE_PATH=web_develop/node_modules SM_CODE_SERVER_E2E_IMAGE=<image> node <this-file>
 * SM_CODE_SERVER_E2E_ENTRYPOINT is optional for testing the updated hook over
 * an older local base image; no real workspace volumes or credentials are used.
 */
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { chromium } = require('playwright');

const image = process.env.SM_CODE_SERVER_E2E_IMAGE;
assert.ok(image, 'Select a locally built IDE image with SM_CODE_SERVER_E2E_IMAGE');
const container = 'tenon-terminal-ime-' + randomUUID();
const docker = (...args) => execFileSync('docker', args, { encoding: 'utf8' }).trim();
const expected = '中文输入测试ABC末';

(async () => {
  let browser;
  try {
    const mount = process.env.SM_CODE_SERVER_E2E_ENTRYPOINT
      ? ['--mount', 'type=bind,src=' + process.env.SM_CODE_SERVER_E2E_ENTRYPOINT
        + ',dst=/opt/tenon/bin/code-server-entrypoint,readonly']
      : [];
    docker('run', '-d', '--rm', '--pull=never', '--name', container,
      '-p', '127.0.0.1::8080', '--tmpfs', '/workspace:rw,nosuid,nodev,mode=1777',
      '-e', 'SM_WORKSPACE_ENV_PREVIEW=1', ...mount, '--entrypoint', '/bin/sh', image, '-c',
      'mkdir -p /workspace/project /workspace/home /workspace/code-server/config '
      + '/workspace/code-server/user-data /workspace/code-server/extensions /workspace/runtime '
      + '&& exec /opt/tenon/bin/code-server-entrypoint');
    const port = docker('port', container, '8080/tcp').split(':').at(-1);
    assert.match(port, /^\d+$/);
    const url = 'http://127.0.0.1:' + port;
    for (let retries = 0; ; retries++) {
      try {
        if ((await fetch(url + '/healthz')).ok) break;
      } catch {}
      assert.ok(retries < 180, 'Disposable code-server did not become ready');
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    browser = await chromium.launch({
      headless: true,
      ...(process.env.CHROME_EXECUTABLE ? { executablePath: process.env.CHROME_EXECUTABLE } : {}),
    });
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    await page.goto(url + '/?folder=/workspace/project', { waitUntil: 'domcontentloaded' });
    await page.locator('.monaco-workbench').waitFor({ state: 'visible', timeout: 90000 });
    await page.waitForTimeout(4000);
    await page.keyboard.press('Control+Backquote');
    const input = page.locator('.xterm-helper-textarea').last();
    await input.waitFor({ state: 'attached', timeout: 30000 });
    await input.focus();
    await page.waitForTimeout(2000);

    await page.keyboard.type(': > /workspace/project/ready.txt', { delay: 10 });
    await page.keyboard.press('Enter');
    await page.waitForTimeout(1000);
    docker('exec', container, 'test', '-f', '/workspace/project/ready.txt');
    await input.evaluate(el => {
      window.__terminalImeEvents = [];
      for (const name of ['compositionstart', 'compositionupdate', 'compositionend'])
        el.addEventListener(name, event => window.__terminalImeEvents.push([name, event.data]));
    });
    const cdp = await page.context().newCDPSession(page);
    async function compose(text) {
      await cdp.send('Input.imeSetComposition', {
        text, selectionStart: text.length, selectionEnd: text.length,
      });
      await page.waitForTimeout(300);
      await cdp.send('Input.insertText', { text });
      await page.waitForTimeout(500);
    }
    await page.keyboard.type("printf '%s' '", { delay: 10 });
    await compose('中文输入测试');
    await page.keyboard.type('ABC', { delay: 10 });
    await compose('末尾');
    await page.keyboard.press('Backspace'); // Readline must remove one character, not one UTF-8 byte.
    await page.keyboard.type("' > /workspace/project/ime.txt", { delay: 10 });
    await page.keyboard.press('Enter');
    await page.waitForTimeout(1000);

    const events = await page.evaluate(() => window.__terminalImeEvents);
    assert.deepEqual(events.filter(([kind]) => kind === 'compositionend').map(([, text]) => text),
      ['中文输入测试', '末尾']);
    assert.equal(events.filter(([kind]) => kind === 'compositionstart').length, 2);
    assert.ok(events.some(([kind, text]) => kind === 'compositionupdate' && text === '中文输入测试'));
    const actual = execFileSync('docker', ['exec', container, 'cat', '/workspace/project/ime.txt']);
    assert.deepEqual(actual, Buffer.from(expected), 'The real shell must preserve exact UTF-8 bytes');
    const langs = docker('exec', container, '/bin/sh', '-c',
      'for p in /proc/[0-9]*; do if readlink "$p/exe" | grep -q /bash$; then '
      + 'tr "\\0" "\\n" < "$p/environ" | grep "^LANG="; fi; done');
    assert.ok(langs.split('\n').includes('LANG=C.UTF-8'), 'VS Code ptyHost must retain C.UTF-8');
    console.log('PASS: code-server IME composition, PTY byte fidelity and Bash character deletion');
  } finally {
    if (browser) await browser.close();
    try { docker('rm', '-f', container); } catch {}
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
