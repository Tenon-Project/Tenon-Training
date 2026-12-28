const assert=require('node:assert/strict');
const {test}=require('node:test');
const Module=require('node:module');
const path=require('node:path');
const original=Module._load;
const groups=[{tabs:[]}];
let enabled=true,explicit;
const vscode={
 window:{tabGroups:{all:groups}},
 workspace:{getConfiguration(section){return section==='workbench'?{inspect(){return {globalValue:explicit}}}:{get(){return enabled}}}}
};
Module._load=function(request,...args){return request==='vscode'?vscode:original.call(this,request,...args)};
const {scheduleInitialTrainingConsole}=require(path.join(process.env.TENON_EXTENSION_TEST_DIST||path.resolve(__dirname,'../../extension/dist'),'extension.js'));
Module._load=original;
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function context() {
 const m=new Map();
 return {workspaceState:{get:(k,f)=>m.get(k)??f,update:async(k,v)=>{m.set(k,v)}},m};
}
function identity() {
 process.env.SM_WORKSPACE_PROJECT_ID='11111111-1111-4111-8111-111111111111';
 process.env.SM_WORKSPACE_ID='22222222-2222-4222-8222-222222222222';
 process.env.SM_WORKSPACE_LEASE_ID='33333333-3333-4333-8333-333333333333';
 process.env.SM_WORKSPACE_FENCING_EPOCH='1';
 delete process.env.SM_WORKSPACE_ENV_PREVIEW;
 groups[0].tabs=[];enabled=true;explicit=undefined;
}
test('first empty workspace opens the Tenon console once; later empty sessions are not interrupted',async()=>{
 identity();const ctx=context();let shows=0;
 scheduleInitialTrainingConsole(ctx,()=>shows++);await sleep(1100);
 assert.equal(shows,1);
 scheduleInitialTrainingConsole(ctx,()=>shows++);await sleep(1100);
 assert.equal(shows,1);
});
test('restored file and user startup preference take priority',async()=>{
 identity();let shows=0;const a=context(),b=context();
 groups[0].tabs=[{label:'README.md'}];scheduleInitialTrainingConsole(a,()=>shows++);await sleep(1100);
 assert.equal(shows,0);assert.equal(a.m.size,1);
 groups[0].tabs=[];explicit='welcomePage';scheduleInitialTrainingConsole(b,()=>shows++);await sleep(1100);
 assert.equal(shows,0);assert.equal(b.m.size,1);
});
test('no automatic console for opt-out, preview, disposed, and non-training context',async()=>{
 identity();let shows=0;enabled=false;const a=context();
 scheduleInitialTrainingConsole(a,()=>shows++);await sleep(1100);assert.equal(shows,0);
 enabled=true;process.env.SM_WORKSPACE_ENV_PREVIEW='1';const b=context();
 scheduleInitialTrainingConsole(b,()=>shows++);assert.equal(b.m.size,0);
 delete process.env.SM_WORKSPACE_ENV_PREVIEW;const c=context();
 scheduleInitialTrainingConsole(c,()=>shows++).dispose();
 delete process.env.SM_WORKSPACE_PROJECT_ID;const d=context();
 scheduleInitialTrainingConsole(d,()=>shows++);await sleep(1100);
 assert.equal(shows,0);assert.equal(b.m.size,0);assert.equal(c.m.size,0);assert.equal(d.m.size,0);
});
