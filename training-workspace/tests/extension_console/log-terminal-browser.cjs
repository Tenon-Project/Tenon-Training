/* Real Chromium, exact local vendor assets, nonce-only webview CSP. */
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');
const media = path.resolve(__dirname,'../../extension/media');
const nonce = 'training-terminal-fixture';
const styles = ['training-console.css','vendor/xterm-5.5.0.css','training-log-terminal.css'];
const scripts = ['vendor/xterm-5.5.0.js','vendor/xterm-addon-fit-0.10.0.js','training-log-terminal.js'];
const fixture = `<!doctype html><html lang="zh-CN"><head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'self' 'nonce-${nonce}'; script-src 'nonce-${nonce}'; img-src 'self'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">${styles.map(s=>`<link rel="stylesheet" href="/${s}">`).join('')}<style nonce="${nonce}">body{--vscode-editor-background:#fff;--vscode-terminal-foreground:#222;--vscode-terminal-ansiRed:#b00020;--vscode-terminal-background:#fff}.vscode-dark{--vscode-terminal-foreground:#eee;--vscode-terminal-ansiRed:#ff7777;--vscode-terminal-background:#181818}#host{width:650px;height:280px}</style></head><body class="vscode-light"><div id="host" class="log-box"></div><script nonce="${nonce}">window.violations=[];window.openCalls=0;window.clipboardCalls=0;window.open=()=>{openCalls++};document.addEventListener('securitypolicyviolation',e=>violations.push(e.violatedDirective+':'+e.blockedURI));navigator.clipboard.writeText=()=>{clipboardCalls++};</script>${scripts.map(s=>`<script nonce="${nonce}" src="/${s}"></script>`).join('')}<script nonce="${nonce}">window.renderer=TenonTrainingLogTerminal.create(document.querySelector('#host'));</script></body></html>`;
const server=http.createServer((req,res)=>{const name=req.url.slice(1);if(!name){res.writeHead(200,{'content-type':'text/html'});res.end(fixture);return;} if(![...styles,...scripts].includes(name)){res.writeHead(404);res.end();return;} res.writeHead(200,{'content-type':name.endsWith('.js')?'application/javascript':'text/css'});res.end(fs.readFileSync(path.join(media,name)));});
(async()=>{
 await new Promise(r=>server.listen(0,'127.0.0.1',r));
 const browser=await chromium.launch({headless:true,...(process.env.TENON_CHROME_EXECUTABLE?{executablePath:process.env.TENON_CHROME_EXECUTABLE}:{})});
 try {
  const page=await browser.newPage(); const errors=[]; page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForSelector('.xterm-rows');
  const write=async(...chunks)=>page.evaluate(parts=>parts.forEach(p=>renderer.write(p)),chunks);
  const rows=()=>page.locator('.xterm-rows').innerText();
  const waitText=async text=>page.waitForFunction(text=>document.querySelector('.xterm-rows')?.textContent.includes(text),text);
  await write('\x1b[3','1mRED\x1b[0m\r\nProgress 1%\rProgress 42%\rProgress 100%\x1b[K\nComplete');await waitText('Complete');
  assert.match(await rows(),/Progress 100%/);assert.doesNotMatch(await rows(),/Progress 42%/);assert.doesNotMatch(await rows(),/Progress 1%/);
  const color=()=>page.evaluate(()=>[...document.querySelectorAll('.xterm-rows span')].find(e=>e.textContent.includes('RED')) && getComputedStyle([...document.querySelectorAll('.xterm-rows span')].find(e=>e.textContent.includes('RED'))).color);
  assert.equal(await color(),'rgb(176, 0, 32)');
  await page.evaluate(()=>document.body.className='vscode-dark');await page.waitForFunction(()=>[...document.querySelectorAll('.xterm-rows span')].some(e=>e.textContent.includes('RED')&&getComputedStyle(e).color==='rgb(255, 119, 119)'));
  await write('\r\n\x1b]52;c;Y','WJj\x07','\x1b]8;;https://example.invalid','\x1b\\LINK\x1b]8;;\x07','\x1bPignored','\x1b\\\x1b[2J\x1b]0;badtitle\x07\r\n<img src=x onerror=alert(1)>\r\nSAFE');await waitText('SAFE');
  assert.match(await rows(),/LINK/);assert.match(await rows(),/<img src=x onerror=alert\(1\)>/);assert.match(await rows(),/Complete/);assert.doesNotMatch(await rows(),/badtitle|ignored|example.invalid|YWJj/);assert.equal(await page.locator('.xterm img,.xterm a').count(),0);
  assert.equal(await page.locator('.xterm-helper-textarea').evaluate(e=>e.readOnly),true);
  assert.deepEqual(await page.evaluate(()=>({violations,openCalls,clipboardCalls})),{violations:[],openCalls:0,clipboardCalls:0});
  await write('\r\n'+Array.from({length:120},(_,i)=>'line '+i).join('\r\n'));await waitText('line 119');
  await page.evaluate(()=>renderer.setAutoScroll(false));const viewport=page.locator('.xterm-viewport');const bottom=await viewport.evaluate(e=>e.scrollTop);await write('\r\nMORE ONE\r\nMORE TWO');await page.waitForTimeout(180);assert.equal(await viewport.evaluate(e=>e.scrollTop),bottom);
  await viewport.evaluate(e=>e.scrollTop=100);await page.waitForTimeout(80);const current=await viewport.evaluate(e=>e.scrollTop);await write('\r\nMORE THREE');await page.waitForTimeout(150);assert.ok(Math.abs((await viewport.evaluate(e=>e.scrollTop))-current)<=16);
  await page.evaluate(()=>renderer.setAutoScroll(true));await waitText('MORE THREE');assert.ok(await viewport.evaluate(e=>e.scrollTop>100));
  const measured=await page.locator('.xterm-screen').evaluate(e=>e.clientWidth);await page.evaluate(()=>document.querySelector('#host').style.width='420px');await page.waitForFunction(w=>document.querySelector('.xterm-screen').clientWidth<w,measured);
  await page.evaluate(()=>renderer.reset());await write('reset marker');await waitText('reset marker');assert.doesNotMatch(await rows(),/MORE THREE/);
  await write('\r\n'+Array.from({length:5250},(_,i)=>'bounded '+i).join('\r\n'));await waitText('bounded 5249');await page.waitForTimeout(200);
  await page.evaluate(()=>renderer.setAutoScroll(false));await viewport.evaluate(e=>e.scrollTop=0);await page.waitForFunction(()=>document.querySelector('.xterm-rows')?.textContent.includes('bounded 2')&&!document.querySelector('.xterm-rows')?.textContent.includes('bounded 5249')); assert.doesNotMatch(await rows(),/bounded 0(?:\s|$)/);assert.match(await rows(),/bounded 2[0-9][0-9]/);
  await page.evaluate(()=>renderer.dispose());assert.equal(await page.locator('.xterm').count(),0);
  assert.deepEqual(errors,[]);assert.deepEqual(await page.evaluate(()=>violations),[]);
  console.log('PASS: xterm ANSI light/dark, CR overwrite, multiline, safe split controls, literal HTML, read-only, CSP, auto scroll off/on, resize, reset and dispose');
 } finally {await browser.close();server.close();}
})().catch(e=>{console.error(e);server.close();process.exitCode=1;});
