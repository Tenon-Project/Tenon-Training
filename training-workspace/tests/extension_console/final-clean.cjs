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
const {activate,deactivate}=require('../../extension/dist/extension.js');Module._load=origLoad;

const sessions=[];
let registration;
const server=net.createServer(socket=>{
 const record={socket,events:[],closed:false};
 sessions.push(record);
 let buffer='';
 socket.on('close',()=>record.closed=true);
 socket.on('data',data=>{
  buffer+=data.toString();
  while(buffer.includes('\n')){
   const pos=buffer.indexOf('\n'), message=JSON.parse(buffer.slice(0,pos));buffer=buffer.slice(pos+1);
   for(const [k,v] of Object.entries(identity))assert.equal(message[k],v);
   record.events.push(message);
   if(message.type==='register'){
     record.registerMessage=message;
     socket.write(JSON.stringify({...identity,nonce:message.nonce,ok:true})+'\n');
     registration(record);
   }else if(message.type==='activity'){
     assert.equal(message.payload.kind,'editor');
     assert.ok(['clean','dirty'].includes(message.payload.status.dirty_state));
     assert.ok(Number.isSafeInteger(message.payload.status.unsaved_file_count));
     socket.write(JSON.stringify({...identity,nonce:message.nonce,ok:true})+'\n');
   }else if(message.type==='session_final_clean'){
     setTimeout(()=>socket.write(JSON.stringify({...identity,nonce:message.nonce,ok:true})+'\n'),75);
   }else throw Error('unexpected message '+message.type);
  }
 });
});
function wait(ms){return new Promise(resolve=>setTimeout(resolve,ms))}
async function start(dirty=false){
 docs=[doc(dirty)];
 const renderer_id=randomUUID(),management_id=randomUUID(),extension_id=randomUUID(),session_id=randomUUID();
 Object.assign(process.env,{SM_WORKSPACE_RENDERER_ID:renderer_id,SM_WORKSPACE_MANAGEMENT_ID:management_id,
   SM_WORKSPACE_RENDERER_GENERATION:'1',SM_WORKSPACE_EXTENSION_CONNECTION_ID:extension_id,
   SM_WORKSPACE_EXTENSION_SESSION_ID:session_id});
 const context={extensionUri:{},subscriptions:[]};
 const ready=new Promise(resolve=>registration=resolve);
 activate(context);const record=await ready;
 await wait(30);
 assert.deepEqual(record.registerMessage.payload,{renderer_id,management_id,generation:1,extension_id,session_id,
   protocol_version:1,extension_version:'0.2.0'});
 return {context,record,session_id};
}
async function run(){
 await new Promise(r=>server.listen(ipc,r));
 try {
  let f=await start(false);
  // Shipped VS Code invokes deactivate() then synchronously disposes all
  // subscriptions before awaiting the returned promise.
  let shutdown=deactivate();
  f.context.subscriptions.forEach(s=>s.dispose());
  await shutdown;await wait(30);
  assert.deepEqual(f.record.events.map(e=>e.type),['register','session_final_clean']);
  assert.deepEqual(f.record.events[1].payload,{session_id:f.session_id,unsaved_file_count:0,collection_complete:true});
  assert.equal(f.record.closed,true);
  console.log('PASS: real Unix final-clean ACK before socket closes despite immediate subscription disposal');
  f=await start(true);shutdown=deactivate();f.context.subscriptions.forEach(s=>s.dispose());
  await shutdown;await wait(30);
  assert.deepEqual(f.record.events.map(e=>e.type),['register']);
  assert.equal(f.record.closed,true);
  console.log('PASS: dirty documents produce no final-clean proof');
 }finally{for(const r of sessions)r.socket.destroy();await new Promise(r=>server.close(r));fs.rmSync(dir,{recursive:true,force:true})}
}
run().catch(err=>{console.error(err);process.exitCode=1})
