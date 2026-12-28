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
agent_host = root / 'lib/vscode/out/vs/platform/agentHost/node/agentHostMain.js'
expected = {
    browser: '8d582d428043a96f797208c388c7235e211fb2feb7ef4e63988b319fef4dd66c',
    server: '1f038d17706fd4bb9aaf2ea50838c28807a97e4a39c119c7563e767e1ee57724',
    routes: 'a21a5d3f0b577ef08e658bf0a9efdcb7334fd5be3099be777d3d1292975b6d24',
    html: '191898ebfeb090d51e2870a9348558594e4b70fec9e3f59cd4a57b5ef621d006',
    agent_host: '9b17c30a339606d5a7cf58561cfc8308d29f99e710cf6c9d8a958a4517ff02d0',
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
# The remote extension registers configurationDefaults after first draw;
# change the built-in configuration default itself so a fresh browser
# immediately resolves Dark Modern. Persisted user/profile/workspace
# configuration and explicitly enabled color-scheme detection still win.
replace(browser,
    'default:Wt?pu.COLOR_THEME_LIGHT:pu.COLOR_THEME_DARK,tags:[Dqe]',
    'default:"Dark Modern",tags:[Dqe]')
# Keep the native remote Process Explorer but open its real editor in the
# authenticated primary workbench rather than an auxiliary browser window.
# Embedded browser popup handling cannot carry an independent IDE lease.
replace(browser,
    'async run(o){let e=o.get(be),t=o.get(qt),i=o.get(yU),n=o.get(Se),r=await e.openEditor({resource:M8.RESOURCE,options:{pinned:!0,revealIfOpened:!0,auxiliary:{...this.loadState(n),compact:!0,alwaysOnTop:!0}}},NI);if(r){let a=r.input?.onWillDispose(()=>{a?.dispose(),this.saveState(r.group.id,n,t,i)})}}',
    'async run(o){let e=o.get(be);await e.openEditor({resource:M8.RESOURCE,options:{pinned:!0,revealIfOpened:!0}})}')

# code-server already registers the native languagePacks RPC channel. In
# the browser it only uses that channel to enumerate locales; extension-host
# l10n otherwise queries the external gallery once per built-in extension
# with a hardcoded 1 s deadline. Our zh-cn pack is reconciled on the server
# before code-server listens. Read the installed registry using the existing
# authenticated remote file provider, and retain upstream for other locales.
# Missing bundled translations follow native VS Code's absent-bundle fallback.
replace(browser,
    'this.languagePackService=fze.toService(e.getConnection().getChannel("languagePacks"))}async getBuiltInExtensionTranslationsUri(e,t){let i=new Ae;',
    'this.languagePackService=fze.toService(e.getConnection().getChannel("languagePacks"));this.__tenonLanguagePackAuthority=e.getConnection().remoteAuthority}async getBuiltInExtensionTranslationsUri(e,t){if(t==="zh-cn"&&this.__tenonLanguagePackAuthority){let __tenonLocal=L.revive(await this.languagePackService.getBuiltInExtensionTranslationsUri(e,t));if(!__tenonLocal)return;if(__tenonLocal.scheme!=="file"||__tenonLocal.authority||!__tenonLocal.path.startsWith("/"))throw new Error("Invalid installed language pack URI");return __tenonLocal.with({scheme:re.vscodeRemote,authority:this.__tenonLanguagePackAuthority})}let i=new Ae;')

# The Copilot SDK inventory requires a verified github.com policy session.
# A pristine code-server may have no GitHub account. Avoid asking the
# protected backend for receipts until the authentication provider has a
# real session. This is only an availability check, not admission:
# signed-in requests still run the unchanged backend policy checks.
# Linked external hosts retain their own authentication, and the existing
# catalogue sign-in recovery action stays available.
replace(browser,
    'KPe=class extends T{constructor(e,t,i,n,r,a,c,l,u,p,h,g,f){super();this.providerId=e;',
    'KPe=class extends T{constructor(e,t,i,n,r,a,c,l,u,p,h,g,f,__tenonAuth){super();this.__tenonAuthenticationService=__tenonAuth;this.providerId=e;')
replace(browser,
    'this.catalogAuthenticationRequired=new Set;this.registryNames=new Map;',
    'this.catalogAuthenticationRequired=new Set;this.registryNames=new Map;this.__tenonAuthGeneration=0;const __tenonAuthChanged=()=>{if(this.target)return;this.__tenonAuthGeneration++;this.receiptInstallations.clear();this.catalogAuthenticationRequired.delete("__tenon-sdk-receipts");this._onDidChange.fire()};this._register(__tenonAuth.onDidChangeSessions(x=>{if(x.providerId==="github")__tenonAuthChanged()}));this._register(__tenonAuth.onDidRegisterAuthenticationProvider(x=>{if(x.id==="github")__tenonAuthChanged()}));this._register(__tenonAuth.onDidUnregisterAuthenticationProvider(x=>{if(x.id==="github")__tenonAuthChanged()}));')
replace(browser,
    'if(i?.receipts===!1||!this.agentHostService.listCustomizationInstallations)return n;let r;',
    'if(i?.receipts===!1||!this.agentHostService.listCustomizationInstallations)return n;let __tenonAuthGeneration=this.__tenonAuthGeneration;if(!this.target){let __tenonGithub=this.__tenonAuthenticationService.isAuthenticationProviderRegistered("github")&&await this.__tenonAuthenticationService.getSessions("github",void 0,{silent:!0}).then(x=>x.length>0);this.throwIfCancelled(t);if(__tenonAuthGeneration!==this.__tenonAuthGeneration)return n;if(!__tenonGithub){this.receiptInstallations.clear();this.catalogAuthenticationRequired.add("__tenon-sdk-receipts");return n}this.catalogAuthenticationRequired.delete("__tenon-sdk-receipts")}let r;')
# Fence in-flight inventory results across sign-out/account changes. Never
# restore a cached receipt after the local authentication generation changed.
replace(browser,
    'catch(l){return this.throwIfCancelled(t),this.logService.error("[AgentHostCustomizationMarketplace] Unable to load session-bound SDK installation receipts",l),[...this.receiptInstallations.get(r)??[],...n]}this.throwIfCancelled(t),this.resolveRegistryNames(a);',
    'catch(l){this.throwIfCancelled(t);if(!this.target&&__tenonAuthGeneration!==this.__tenonAuthGeneration)return n;return this.logService.error("[AgentHostCustomizationMarketplace] Unable to load session-bound SDK installation receipts",l),[...this.receiptInstallations.get(r)??[],...n]}this.throwIfCancelled(t);if(!this.target&&__tenonAuthGeneration!==this.__tenonAuthGeneration)return n;this.resolveRegistryNames(a);')
replace(browser,
    'KPe=C([m(3,ns),m(4,vr),m(5,rd),m(6,Lt),m(7,me),m(8,Eai),m(9,Rr),m(10,rp),m(11,Pz),m(12,fT)],KPe);',
    'KPe=C([m(3,ns),m(4,vr),m(5,rd),m(6,Lt),m(7,me),m(8,Eai),m(9,Rr),m(10,rp),m(11,Pz),m(12,fT),m(13,hs)],KPe);')

# Agent-host-backed sessions have their own registered provider and
# server-managed queue. Opening one must not eagerly activate the unrelated
# location-wide Copilot Chat extension. Keep actual local Chat activation
# and policy checks unchanged.
replace(browser,
    '(!d5(e.sessionResource,e.initialLocation)||!this.managedPolicy.get())&&await this.activateDefaultAgent(e.initialLocation)}async activateDefaultAgent(e)',
    '(!d5(e.sessionResource,e.initialLocation)||!this.managedPolicy.get())&&!this._hasAgentHostContribution(e.sessionResource)&&await this.activateDefaultAgent(e.initialLocation)}async activateDefaultAgent(e)')

# The upstream Agent Host Throttler can start a new active promise between
# resolving the former promise and draining its queued task. Clear the old
# queue slot BEFORE re-entering queue(): otherwise that re-entry stores the
# next task and the old callback clears it, causing TypeError/null factory.
replace(agent_host,
    'let t=this.queue(this.queuedPromiseFactory);return this.queuedPromiseFactory=null,t',
    'let t=this.queuedPromiseFactory;return this.queuedPromiseFactory=null,this.queue(t)')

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
