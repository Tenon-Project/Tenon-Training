const assert = require('node:assert/strict');
const Module = require('node:module');
const net = require('node:net');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {randomUUID} = require('node:crypto');
const identity = {workspace_id:randomUUID(),lease_id:randomUUID(),fencing_epoch:3};
const dir = fs.mkdtempSync(path.join(os.tmpdir(),'tenon-prepare-'));
const ipc = path.join(dir,'ipc.sock');
Object.assign(process.env,{SM_WORKSPACE_ID:identity.workspace_id,SM_WORKSPACE_LEASE_ID:identity.lease_id,SM_WORKSPACE_FENCING_EPOCH:'3',SM_WORKSPACE_IPC_SOCKET:ipc});
const noop = ()=>({dispose(){}}); const commands = new Map();
let docs, mode, gitMode, breakDocuments, saveCalls, warnings=[];
const origWarn=console.warn;
console.warn=(message)=>{warnings.push(message);origWarn(message);};
const fixtureError='NEVER_LOG_PRIVATE_FIXTURE';
const never=()=>new Promise(()=>{});
function doc(dirty=false){return {isDirty:dirty,isUntitled:false,uri:{}};}
function reset(){docs=[doc()];mode='true';gitMode='ok';breakDocuments=false;saveCalls=0;process.env.SM_WORKSPACE_LEASE_ID=identity.lease_id;warnings=[];}
reset();
const repo={rootUri:{},state:{HEAD:{name:'main',commit:'a'.repeat(40)},workingTreeChanges:[{}]}};
const vs={
 workspace:{get textDocuments(){if(breakDocuments)throw new Error(fixtureError);return docs;},asRelativePath:()=> 'train.py',onDidChangeTextDocument:noop,saveAll:async(includeUntitled)=>{
   assert.equal(includeUntitled,true);saveCalls++;
   if(mode==='timeout')return never();
   if(mode==='throw')throw new Error(fixtureError);
   if(mode==='false')return false;
   if(mode==='collection')breakDocuments=true;
   if(mode==='identity')process.env.SM_WORKSPACE_LEASE_ID=randomUUID();
   if(mode==='save')docs.forEach(d=>d.isDirty=false);
   return true;
 }},
 window:{terminals:[],onDidChangeWindowState:noop,onDidOpenTerminal:noop,registerWebviewViewProvider:noop,createStatusBarItem:()=>({show(){},hide(){},dispose(){}})},
 tasks:{taskExecutions:[],onDidStartTask:noop},debug:{activeDebugSession:undefined,onDidStartDebugSession:noop},
 commands:{registerCommand:(name,fn)=>{commands.set(name,fn);return noop();}},
 extensions:{getExtension:()=>({isActive:false,activate:()=>{
   if(gitMode==='timeout')return never();
   if(gitMode==='throw')throw new Error(fixtureError);
   if(gitMode==='new-edit'){docs[0].isDirty=true;return never();}
   if(gitMode==='identity'){process.env.SM_WORKSPACE_LEASE_ID=randomUUID();return never();}
   return Promise.resolve({getAPI:()=>({repositories:[repo]})});
 }})},
 StatusBarAlignment:{Right:1},ThemeColor:class{},env:{language:'en'}
};
const origLoad=Module._load;Module._load=function(request,...args){return request==='vscode'?vs:origLoad.call(this,request,...args);};
const {activate}=require('../../extension/dist/extension.js');Module._load=origLoad;
let client, registeredResolve;const sessions=[], pending=new Map();
const registered=new Promise(resolve=>registeredResolve=resolve);
const server=net.createServer(sock=>{let buffer='';sock.on('data',data=>{buffer+=data.toString();while(buffer.includes('\n')){const [line,...rest]=buffer.split('\n');buffer=rest.join('\n');const message=JSON.parse(line);for(const [k,v] of Object.entries(identity))assert.equal(message[k],v);
 if(message.type==='register'){client=sock;assert.match(message.payload.session_id,/^[0-9a-f-]{36}$/);sessions.push({sock,session:message.payload.session_id,nonce:message.nonce});sock.write(JSON.stringify({...identity,nonce:message.nonce,ok:true})+'\n');registeredResolve();}
 else if(message.type==='activity'){assert.equal(message.payload.kind,'editor');assert.ok(['clean','dirty'].includes(message.payload.status.dirty_state));sock.write(JSON.stringify({...identity,nonce:message.nonce,ok:true})+'\n');}
 else{assert.equal(message.type,'prepare_stop_result');const req=pending.get(message.nonce);assert.ok(req);assert.equal(sock,req.sock);assert.equal(message.deadline,req.deadline);req.resolve(message.payload);pending.delete(message.nonce);}
}});});
async function prepare(ttl=8000,sock=client){const nonce=randomUUID();const deadline=Date.now()+ttl;const result=new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('prepare_stop_result missing')),ttl);pending.set(nonce,{deadline,sock,resolve:r=>{clearTimeout(timer);resolve(r);}});});sock.write(JSON.stringify({...identity,nonce,deadline,type:'prepare_stop',payload:{reason:'user_requested'}})+'\n');return result;}
async function run(){
 const context={extensionUri:{},subscriptions:[]}, second={extensionUri:{},subscriptions:[]};
 try{
  await new Promise(r=>server.listen(ipc,r));activate(context);await registered;
  reset();mode='timeout';gitMode='timeout';let out=await prepare();assert.equal(saveCalls,0);assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.equal(out.dirty.repositories_collection_failed,true);assert.deepEqual(out.dirty.dirty_documents,[]);assert.equal(out.dirty.collection_failed,undefined);assert.match(warnings[0],/GIT_UNKNOWN:timeout/);console.log('PASS: clean documents with actual timeout waiting for Git activation');
  reset();gitMode='throw';out=await prepare();assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.equal(out.dirty.repositories_collection_failed,true);console.log('PASS: Git acquisition failure independent of save');
  reset();out=await prepare();assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.equal(out.dirty.repositories[0].working_tree_changes,1);console.log('PASS: saved uncommitted Git changes preserved in summary');
  reset();docs=[doc(true)];mode='save';out=await prepare();assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.deepEqual(out.dirty.dirty_documents,[]);console.log('PASS: initial dirty documents actually saved');
  reset();docs=[doc(true)];out=await prepare();assert.equal(out.saved,false);assert.deepEqual(out.dirty.dirty_documents,['train.py']);assert.equal(out.dirty.save_check_reason,'dirty_documents');console.log('PASS: residual dirty document blocked');
  reset();docs=Array.from({length:129},()=>doc(true));out=await prepare();assert.equal(out.saved,false);assert.equal(out.dirty.dirty_documents_truncated,true);assert.equal(out.dirty.save_check_reason,'dirty_documents');assert.equal(out.dirty.dirty_documents.length,128);console.log('PASS: truncated dirty documents blocked');
  reset();docs=[doc(true)];mode='false';out=await prepare();assert.equal(out.saved,false);assert.match(warnings[0],/save_rejected/);assert.equal(out.dirty.save_check_reason,'save_rejected');
  reset();docs=[doc(true)];mode='throw';out=await prepare();assert.equal(out.saved,false);assert.match(warnings[0],/save_failed/);assert.equal(out.dirty.save_check_reason,'save_failed');
  reset();docs=[doc(true)];mode='timeout';out=await prepare();assert.equal(out.saved,false);assert.match(warnings[0],/save_timeout/);assert.equal(out.dirty.save_check_reason,'save_timeout');console.log('PASS: save return false, exception and timeout blocked');
  reset();docs=[{}];out=await prepare();assert.equal(out.saved,false);assert.equal(out.dirty.collection_failed,true);assert.equal(out.dirty.save_check_reason,'documents_unavailable');assert.equal(saveCalls,0);
  reset();breakDocuments=true;out=await prepare();assert.equal(out.saved,false);assert.equal(saveCalls,0);assert.equal(out.dirty.collection_failed,true);assert.equal(out.dirty.save_check_reason,'documents_unavailable');
  reset();docs=[doc(true)];mode='collection';out=await prepare();assert.equal(out.saved,false);assert.equal(out.dirty.collection_failed,true);assert.equal(out.dirty.save_check_reason,'documents_unavailable');console.log('PASS: document collection before/after save fails closed');
  reset();gitMode='new-edit';out=await prepare();assert.equal(out.saved,false);assert.deepEqual(out.dirty.dirty_documents,['train.py']);assert.equal(out.dirty.save_check_reason,'dirty_documents');console.log('PASS: edits during Git timeout detected by final document read');
  reset();docs=[doc(true)];mode='identity';out=await prepare();assert.equal(out.saved,false);assert.match(warnings[0],/identity_changed/);assert.equal(out.dirty.save_check_reason,'identity_changed');
  reset();gitMode='identity';out=await prepare();assert.equal(out.saved,false);assert.match(warnings.at(-1),/identity_changed/);assert.equal(out.dirty.save_check_reason,'identity_changed');console.log('PASS: identity changed during save/Git wait blocked');
  reset();gitMode='timeout';out=await prepare(1300);assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.equal(out.dirty.repositories_collection_failed,true);console.log('PASS: soft Git timeout respects short outer IPC deadline');
  reset();mode='timeout';out=await prepare();assert.equal(out.saved,true);assert.equal(out.dirty.save_check_reason,undefined);assert.equal(saveCalls,0);console.log('PASS: clean disconnected workbench Save All RPC never called');
  const first=sessions.at(-1);const reconnected=new Promise(r=>registeredResolve=r);first.sock.destroy();await reconnected;const reconnect=sessions.at(-1);assert.equal(reconnect.session,first.session);assert.notEqual(reconnect.nonce,first.nonce);
  const secondReady=new Promise(r=>registeredResolve=r);activate(second);await secondReady;const other=sessions.at(-1);assert.notEqual(reconnect.session,other.session);
  reset();mode='timeout';const results=await Promise.all([prepare(8000,reconnect.sock),prepare(8000,other.sock)]);assert.ok(results.every(r=>r.saved&&r.dirty.dirty_documents.length===0));assert.equal(saveCalls,0);console.log('PASS: two real registered Unix connections with unique activation IDs; same-host reconnect retains stable ID; both clean snapshots independent of Save All RPC');
  assert.ok(warnings.every(w=>!w.includes(fixtureError)&&!w.includes('train.py')));
 }finally{context.subscriptions.forEach(s=>s.dispose());second.subscriptions.forEach(s=>s.dispose());for(const s of sessions)s.sock.destroy();client?.destroy();await new Promise(r=>server.close(r));fs.rmSync(dir,{recursive:true,force:true});}
}
run().catch(error=>{console.error(error);process.exitCode=1;});
