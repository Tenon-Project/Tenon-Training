#!/usr/bin/env python3
"""Apply a checked integration to code-server 4.150.0's shipped VS Code bundle.

Every upstream artifact and anchor is pinned; a different upstream version must
be reviewed and receives no partially modified files.
"""
from hashlib import sha256
from pathlib import Path
import sys
import shutil

root = Path(sys.argv[1])
helper_root = Path(__file__).resolve().parent
browser = root / 'lib/vscode/out/vs/code/browser/workbench/workbench.js'
server = root / 'lib/vscode/out/server-main.js'
routes = root / 'out/node/routes/vscode.js'
html = root / 'lib/vscode/out/vs/code/browser/workbench/workbench.html'
expected = {
    browser: '8d582d428043a96f797208c388c7235e211fb2feb7ef4e63988b319fef4dd66c',
    server: '1f038d17706fd4bb9aaf2ea50838c28807a97e4a39c119c7563e767e1ee57724',
    routes: 'a21a5d3f0b577ef08e658bf0a9efdcb7334fd5be3099be777d3d1292975b6d24',
    html: '191898ebfeb090d51e2870a9348558594e4b70fec9e3f59cd4a57b5ef621d006',
}
transformed = {}
for path, digest in expected.items():
    assert sha256(path.read_bytes()).hexdigest() == digest, f'Unsupported upstream artifact {path}'
    transformed[path] = path.read_text(encoding='utf8')

def replace(path, old, new, count=1):
    actual = transformed[path].count(old)
    assert actual == count, f'Unexpected upstream anchors ({actual} != {count}) at {path}: {old[:50]}'
    transformed[path] = transformed[path].replace(old,new)

# Module-local renderer identity shared by authenticated management and EH handshakes.
client_digest = sha256((helper_root / "renderer_lifecycle_client.mjs").read_bytes()).hexdigest()
transformed[browser] = f'import * as __tenonRenderer from "../../../../tenon-renderer-lifecycle-client.js?v={client_digest}";\n' + transformed[browser]
replace(browser,
    'return e&&(g.args=e),s.logService.trace(`${i} 5/6. sending ConnectionTypeRequest control message.`)',
    'const __tenonClaims=await __tenonRenderer.claims(o,!!s.reconnectionProtocol);return __tenonClaims&&(g.tenonRenderer=__tenonClaims),e&&(g.args=e),s.logService.trace(`${i} 5/6. sending ConnectionTypeRequest control message.`)')
replace(browser,
    'async function FEs(s,o){let{protocol:e}=await OEs(s,1,void 0,o);return{protocol:e}}',
    'async function FEs(s,o){let{protocol:e,firstMessage:__tenonAck}=await OEs(s,1,void 0,o);return __tenonRenderer.managementAccepted(__tenonAck,s.reconnectionToken),{protocol:e}}')
replace(browser,'hr("code/willStartWorkbench"),this.registerErrorHandler(n)',
                '__tenonRenderer.setWorkbench(this),hr("code/willStartWorkbench"),this.registerErrorHandler(n)')
replace(browser,'constructor(o,e,t,i,n,r,a){super(o,t,n,i,e,r,a)}onFinalBeforeShutdown(o)',
                'constructor(o,e,t,i,n,r,a){super(o,t,n,i,e,r,a),__tenonRenderer.setTracker(this)}onFinalBeforeShutdown(o)')
# Distinguish a genuine empty backup directory from a failed scan which the
# upstream code intentionally ignores for ordinary editor startup.
replace(browser,
    'async resolve(){try{let o=await this.fileService.resolve(this.backupRoot);o.children&&await qr.settled(o.children.filter(e=>e.isDirectory).map(async e=>{let t=await this.fileService.resolve(e.resource);if(t.children)for(let i of t.children)!i.isDirectory&&!i.name.endsWith(W7o)&&this.add(i.resource)}))}catch{}}',
    'async resolve(){this.__tenonBackupScanComplete=false;try{let o=await this.fileService.resolve(this.backupRoot),__tenonScanned=Array.isArray(o.children)&&o.children.every(e=>e.isDirectory);o.children&&await qr.settled(o.children.filter(e=>e.isDirectory).map(async e=>{try{let t=await this.fileService.resolve(e.resource);if(t.children)for(let i of t.children)!i.isDirectory&&!i.name.endsWith(W7o)&&this.add(i.resource);if(!Array.isArray(t.children)||t.children.some(e=>e.isDirectory||e.name.endsWith(W7o)))__tenonScanned=false}catch(e){__tenonScanned=false;throw e}}));this.__tenonBackupScanComplete=__tenonScanned}catch(e){this.__tenonBackupScanComplete=bs(e)===1}}')
# Native beforeunload decides veto only. PAGE_HIDE performs actual terminal
# snapshot before any editor/backup service disposal. Programmatic shutdown
# retains original teardown behavior, but cannot manufacture terminal evidence.
replace(browser,'this.unloadListener=K(ft,oe.PAGE_HIDE,()=>this.onUnload())',
                'this.unloadListener=K(ft,oe.PAGE_HIDE,e=>this.onUnload(e))')
replace(browser,'i&&typeof e=="function"?e():this.onUnload()}onUnload(){if(this.didUnload)return;',
                'typeof e=="function"?(i?e():void 0):this.onUnload()}onUnload(__tenonPageHide){if(this.didUnload)return;__tenonRenderer.terminal(__tenonPageHide);')

transformed[server] = 'import {RendererLifecycle as __TenonRendererLifecycle,runtimeAuthority as __tenonRuntimeAuthority} from "./tenon-renderer-lifecycle-server.mjs";\nconst __tenonLifecycle=new __TenonRendererLifecycle(__tenonRuntimeAuthority());\n' + transformed[server]
replace(server,
    'async _handleConnectionType(e,n,o,i,s,a,l){let c=',
    'async _handleConnectionType(e,n,o,i,s,a,l){let __tenonRecord;try{if(l.desiredConnectionType===1)__tenonRecord=await __tenonLifecycle.managementOpen(a,l.tenonRenderer,s);if(l.desiredConnectionType===2){const __tenonGen=await __tenonLifecycle.generationOpen(a,l.tenonRenderer,s,l.args?.env);if(__tenonGen?.env){l.args??={language:"en"};l.args.env=__tenonGen.env}}}catch{return this._rejectWebSocketConnection(n,o,"Renderer lifecycle binding rejected")}let c=')
replace(server,
    'o.sendControl(F.fromString(JSON.stringify({type:"ok"})));let u=o.readEntireBuffer();o.dispose(),this._managementConnections[a].acceptReconnection',
    'o.sendControl(F.fromString(JSON.stringify({type:"ok",tenonRenderer:__tenonLifecycle.claims(__tenonRecord)})));let u=o.readEntireBuffer();o.dispose(),this._managementConnections[a].acceptReconnection')
replace(server,
    'o.sendControl(F.fromString(JSON.stringify({type:"ok"})));let u=new jS',
    'o.sendControl(F.fromString(JSON.stringify({type:"ok",tenonRenderer:__tenonLifecycle.claims(__tenonRecord)})));let u=new jS')
replace(server,
    'u.onClose(()=>{delete this._managementConnections[a]})',
    'u.protocol.onSocketClose(()=>{void __tenonLifecycle.managementTransportClosed(a).catch(()=>{})}),u.onClose(()=>{delete this._managementConnections[a];void __tenonLifecycle.managementClosed(a).catch(()=>{})})')
replace(server,
    'g.onClose(()=>{g.dispose(),delete this._extHostConnections[a],this._extHostLifetimeTokens.deleteAndDispose(a)})',
    'g.onClose(()=>{g.dispose(),delete this._extHostConnections[a],this._extHostLifetimeTokens.deleteAndDispose(a);void __tenonLifecycle.generationClosed(a).catch(()=>{})})')
# Bind the generation to the kernel identity of the actual child fork, not
# environment values a same-user process can read or replay.
replace(server,
    'let c=this._extensionHostProcess.pid;this._log(`<${c}> Launched Extension Host Process.`)',
    'let c=this._extensionHostProcess.pid;void __tenonLifecycle.generationProcess(this._reconnectionToken,c).catch(()=>this._cleanResources());this._log(`<${c}> Launched Extension Host Process.`)')
# The code-server Express route enforces normal authentication/origin and
# parses JSON before it reaches this method.
replace(server,
    ' handleRequest(e,n){if(e.method!=="GET")',
    ' handleRequest(e,n){if(e.method==="POST"&&e.url==="/tenon-renderer-terminal"){void __tenonLifecycle.terminal(e.body,async id=>{const connection=this._managementConnections[id];if(connection)connection._cleanResources();else await __tenonLifecycle.managementClosed(id)}).then(()=>{n.writeHead(204);n.end()},()=>{n.writeHead(409);n.end()});return}if(e.method!=="GET")')

replace(routes,
    'exports.router.all(/.*/, http_1.ensureAuthenticated, exports.ensureVSCodeLoaded,',
    'exports.router.post("/tenon-renderer-terminal", http_1.ensureOrigin, http_1.ensureAuthenticated, exports.ensureVSCodeLoaded, (req, res) => {\n    if (!req.headers.origin || !req.is("application/json")) return res.sendStatus(403);\n    vscodeServer.handleRequest(req, res);\n});\nexports.router.all(/.*/, http_1.ensureAuthenticated, exports.ensureVSCodeLoaded,')
# Prevent the same upstream VS Code commit's immutable browser asset cache
# from loading an old workbench that cannot negotiate this protocol.
browser_digest = sha256(transformed[browser].encode('utf8')).hexdigest()
replace(html, '/out/vs/code/browser/workbench/workbench.js">',
    f'/out/vs/code/browser/workbench/workbench.js?v={browser_digest}">')
for path,text in transformed.items():
    path.write_text(text,encoding='utf8')
for mode in ('client','server'):
    shutil.copyfile(helper_root/f'renderer_lifecycle_{mode}.mjs',root/f'lib/vscode/out/tenon-renderer-lifecycle-{mode}.{"js" if mode=="client" else "mjs"}')
for path in transformed:
    print(sha256(path.read_bytes()).hexdigest(),path)
