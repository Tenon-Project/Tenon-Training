import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { once } from 'node:events';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';
const root='/usr/lib/code-server/lib/vscode/node_modules';
const req=createRequire(root+'/dummy.cjs');
assert.equal(process.version,'v24.24.0');
assert.equal(process.versions.modules,'137');
for(const [name,version] of Object.entries({tar:'8.0.2',undici:'7.30.1',ws:'8.23.0',zod:'4.6.6'})) {
  assert.equal(req(root+'/'+name+'/package.json').version,version);
}
const tar=req(root+'/tar');
for(const f of ['c','x','t','create','extract','list']) assert.equal(typeof tar[f],'function',f);
const t=await mkdtemp(join(tmpdir(),'tenon-sec-'));
try {
  await mkdir(join(t,'source')); await mkdir(join(t,'dest'));
  await writeFile(join(t,'source','hello.txt'),'Tenon preflight\n');
  await tar.c({cwd:join(t,'source'),file:join(t,'a.tar.gz'),gzip:true},['hello.txt']);
  const entries=[];
  await tar.t({file:join(t,'a.tar.gz'),onentry:e=>entries.push(e.path)});
  assert.deepEqual(entries,['hello.txt']);
  await tar.x({file:join(t,'a.tar.gz'),cwd:join(t,'dest')});
  assert.equal(await readFile(join(t,'dest','hello.txt'),'utf8'),'Tenon preflight\n');
} finally { await rm(t,{recursive:true,force:true}); }
console.log('NPM_TAR_CREATE_LIST_EXTRACT_OK');
const undici=req(root+'/undici');
const http=createServer((q,r)=>{r.writeHead(200,{'content-type':'text/plain'});r.end('ok');});
http.listen(0,'127.0.0.1'); await once(http,'listening');
try {const r=await undici.request('http://127.0.0.1:'+http.address().port+'/');assert.equal(r.statusCode,200);assert.equal(await r.body.text(),'ok');}
finally{http.close();}
console.log('UNDICI_LOCAL_HTTP_OK');
const ws=req(root+'/ws');
const wss=new ws.WebSocketServer({host:'127.0.0.1',port:0});await once(wss,'listening');
wss.on('connection',w=>w.on('message',v=>w.send(v)));
const client=new ws.WebSocket('ws://127.0.0.1:'+wss.address().port);
try{await once(client,'open'); const got=once(client,'message');client.send('tenon');assert.equal(String((await got)[0]),'tenon');}
finally{client.close();wss.close();}
console.log('WS_LOCAL_ECHO_OK');
const zod=req(root+'/zod');
assert.equal(zod.z.object({x:zod.z.string()}).parse({x:'ok'}).x,'ok');
assert.equal(zod.z.array(zod.z.string()).safeParse([1]).success,false);
const sandbox=await import(root+'/@vscode/sandbox-runtime/dist/sandbox/sandbox-config.js');
const record={network:{allowedDomains:['example.invalid'],deniedDomains:[]},filesystem:{denyRead:[],allowWrite:['/tmp'],denyWrite:[]}};
assert.deepEqual(sandbox.SandboxRuntimeConfigSchema.safeParse(record),{success:true,data:record});
for (const [input,paths] of [[{},['network','filesystem']],[{network:{},filesystem:{}},['network.allowedDomains','network.deniedDomains','filesystem.denyRead','filesystem.allowWrite','filesystem.denyWrite']]]) {
  const r=sandbox.SandboxRuntimeConfigSchema.safeParse(input);assert.equal(r.success,false);
  assert.deepEqual(r.error.issues.map(i=>i.path.join('.')),paths);
}
const nested=createRequire(root+'/@vscode/sandbox-runtime/dist/sandbox/sandbox-config.js');
assert.equal(nested('zod/package.json').version,'4.6.6');
console.log('SANDBOX_ZOD_V4_SCHEMA_COMPAT_OK');
for(const pkg of ['@vscode/spdlog','node-pty']) {
    try { req.resolve(pkg); } catch { console.log('NATIVE_PACKAGE_NOT_PRESENT',pkg);continue; }
    req(pkg);console.log('NATIVE_LOAD_OK',pkg);
}
console.log('SECURITY_PREFLIGHT_OK');
