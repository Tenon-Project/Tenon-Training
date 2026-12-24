// Local fixture: real extension IPC client talking to a Unix socket.
const assert=require('node:assert/strict'), Module=require('node:module'), net=require('node:net'), fs=require('node:fs'), os=require('node:os'), path=require('node:path');
const id='12345678-1234-4234-8234-123456789abc', lease='22345678-1234-4234-8234-123456789abc';
const identity={workspace_id:id,lease_id:lease,fencing_epoch:2};
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'native-stop-')), socket=path.join(dir,'ipc.sock');
Object.assign(process.env,{SM_WORKSPACE_ID:id,SM_WORKSPACE_LEASE_ID:lease,SM_WORKSPACE_FENCING_EPOCH:'2',SM_WORKSPACE_IPC_SOCKET:socket});
let gitUnknown=false, initialProof, mode='succeeded', confirm=true, save=true, dirty=false, active=false, calls=[], errors=[], infos=[], opened=0, saveCalls=0;
const docs=[{isDirty:false,isUntitled:false,uri:{}}];
const vs={
 workspace:{textDocuments:docs,asRelativePath:()=> 'train.py',saveAll:async(includeUntitled)=>{assert.equal(includeUntitled,true);saveCalls++;docs[0].isDirty=save?dirty:true;return save;}},
 window:{terminals:[],showWarningMessage:async(_msg,opts,label)=>{assert.equal(opts.modal,true);return confirm?label:undefined;},showInformationMessage:async(msg)=>{infos.push(msg);},showErrorMessage:async(msg)=>{errors.push(msg);}},
 tasks:{taskExecutions:[]},debug:{activeDebugSession:undefined},
 extensions:{getExtension:()=>gitUnknown?({isActive:false,activate:()=>new Promise(()=>{})}):({isActive:true,exports:{getAPI:()=>({repositories:[{rootUri:{},state:{HEAD:{name:'main',commit:'a'.repeat(40)},workingTreeChanges:[{}]}}]})}})},
 env:{openExternal:async()=>{opened++;return true;}}
};
const load=Module._load;Module._load=function(request,...args){return request==='vscode'?vs:load.call(this,request,...args);};
const {endWorkspace}=require('../../extension/dist/extension.js');Module._load=load;
let lastOp;
function verifyProof(proof){
 assert.deepEqual(Object.keys(proof).sort(),['checked_at','dirty_documents_truncated','document_collection_failed','fencing_epoch','git_summary_state','lease_id','save_all_succeeded','unsaved_file_count','version','workspace_id'].sort());
 assert.deepEqual({...proof,checked_at:undefined},{version:1,...identity,checked_at:undefined,unsaved_file_count:0,dirty_documents_truncated:false,document_collection_failed:false,save_all_succeeded:true,git_summary_state:'unknown'});
 assert.match(proof.checked_at,/Z$/);assert.ok(Math.abs(Date.parse(proof.checked_at)-Date.now())<1000);
 if(initialProof)assert.ok(Date.parse(proof.checked_at)>=Date.parse(initialProof.checked_at));else initialProof=proof;
}

const server=net.createServer(client=>{let buf='';client.on('data',data=>{buf+=data.toString();if(!buf.includes('\n'))return;const q=JSON.parse(buf.split('\n')[0]);calls.push(q);assert.equal(q.workspace_id,id);assert.equal(q.lease_id,lease);assert.equal(q.fencing_epoch,2);assert.ok(q.nonce);let value;
 if(q.type==='activity'){assert.equal(q.payload.status.unsaved_file_count,0);assert.equal(q.payload.status.git_change_count,gitUnknown?0:1);assert.equal(q.payload.status.dirty_state,gitUnknown?'unknown':'dirty');value={accepted:true};}
 else {assert.equal(q.type,'action');const {name,input}=q.payload;
   if(name==='workspace_stop_intent'){if(gitUnknown)verifyProof(input.document_proof);else assert.deepEqual(input,{});value=mode==='stale'?{ok:false,error_code:'stop_intent_stale'}:{ok:true,workspace:{state:'running',version:7},stop_intent:{workspace_version:7,token:'opaque-test-only'}};}
   else if(name==='workspace_stop_request'){assert.deepEqual(Object.keys(input).sort(),[...(gitUnknown?['document_proof']:[]),'expected_version','idempotency_key','operation_id','stop_intent']);if(gitUnknown)verifyProof(input.document_proof);assert.equal(input.expected_version,7);assert.equal(input.stop_intent,'opaque-test-only');lastOp=input.operation_id;value={ok:true,accepted:true,operation_id:lastOp,state:mode==='succeeded'?'succeeded':'pending'};}
   else if(name==='workspace_stop_status'){assert.deepEqual(input,{operation_id:lastOp});if(mode==='disconnect'){client.destroy();return;}value={ok:true,state:'failed',error_code:'runtime_stop_save_blocked'};}
   else throw new Error('Unexpected action');
 }
 if(mode==='edit-after-intent'&&q.payload.name==='workspace_stop_intent')docs[0].isDirty=true;
 if(mode==='rotate-after-activity'&&q.type==='activity')process.env.SM_WORKSPACE_LEASE_ID=lease.replace(/^2/,'3');
 client.end(JSON.stringify({...identity,nonce:q.nonce,ok:true,data:value,...(mode==='cross'&&q.type==='action'?{workspace_id:lease}:{})})+'\n');
 });});
function reset(){gitUnknown=false;initialProof=undefined;process.env.SM_WORKSPACE_LEASE_ID=lease;calls=[];errors=[];infos=[];saveCalls=0;confirm=true;save=true;dirty=false;docs[0].isDirty=false;mode='succeeded';}
async function run(){
 await new Promise(resolve=>server.listen(socket,resolve));
 reset();confirm=false;assert.equal(await endWorkspace(),false);assert.equal(saveCalls,0);assert.equal(calls.length,0);
 reset();save=false;assert.equal(await endWorkspace(),false);assert.equal(calls.length,0);assert.match(errors[0],/未保存/);
 reset();mode='stale';assert.equal(await endWorkspace(),false);assert.equal(calls.length,2);assert.match(errors[0],/状态已变化/);
 reset();mode='cross';assert.equal(await endWorkspace(),false);assert.equal(calls.length,2);assert.match(errors[0],/尚未确认/);
 reset();mode='failed';assert.equal(await endWorkspace(),false);assert.equal(calls.length,4);assert.match(errors[0],/未保存/);assert.equal(opened,0);
 reset();mode='disconnect';assert.equal(await endWorkspace(),false);assert.equal(calls.length,4);assert.match(infos.at(-1),/确认结果前断开/);assert.equal(opened,0);
 reset();assert.equal(await endWorkspace(),true);assert.equal(calls.length,3);assert.match(infos.at(-1),/已结束/);assert.equal(opened,0);
 reset();const one=endWorkspace();const two=endWorkspace();assert.equal(await two,false);assert.equal(await one,true);assert.equal(calls.length,3);
 reset();gitUnknown=true;assert.equal(await endWorkspace(),true);assert.equal(calls.length,3);assert.ok(initialProof);assert.match(infos.at(-1),/已结束/);
 reset();gitUnknown=true;mode='edit-after-intent';assert.equal(await endWorkspace(),false);assert.equal(calls.length,2);assert.match(errors[0],/未保存/);
 reset();gitUnknown=true;mode='rotate-after-activity';assert.equal(await endWorkspace(),false);assert.equal(calls.length,1);assert.match(errors[0],/未保存/);
 console.log('Native Git unknown: fresh proof twice, document edit and identity rotation reject before stop.');
 console.log('Native stop: cancellation, unsaved, stale, wrong workspace, failed save, accepted disconnect, success, duplicate invocation all passed');
}
run().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>server.close(()=>fs.rmSync(dir,{recursive:true,force:true})));
