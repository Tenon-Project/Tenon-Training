import assert from 'node:assert/strict';
import {test} from 'node:test';
import {randomUUID,webcrypto} from 'node:crypto';
import {RendererLifecycle,runtimeAuthority,parseChildStart} from '../../deploy/code-server/renderer_lifecycle_server.mjs';
function newAuthority() {
  const events=[];
  const state=new RendererLifecycle(async event=>events.push(event));
  return {events,state};
}
function opening() {return {renderer_id:randomUUID(),management_id:null,capability:null};}
async function setup() {
  const {events,state}=newAuthority(), management=randomUUID(), extension=randomUUID();
  const record=await state.managementOpen(management,opening(),false);
  const claims=state.claims(record);
  const {generation,env}=await state.generationOpen(extension,claims,false,{
    SM_WORKSPACE_RENDERER_ID:'wrong',SM_WORKSPACE_EXTENSION_SESSION_ID:'wrong',
  });
  const terminal={...claims,modified_count:0,working_copies_complete:true,terminal:true};
  return {events,state,management,extension,record,claims,generation,env,terminal};
}
test('bound server generation overrides client env, only exact reconnect',async()=>{
  const f=await setup();
  assert.equal(f.env.SM_WORKSPACE_RENDERER_ID,f.record.renderer_id);
  assert.equal(f.env.SM_WORKSPACE_EXTENSION_SESSION_ID,f.generation.session_id);
  assert.equal(await f.state.managementOpen(f.management,f.claims,true),f.record);
  assert.equal(await f.state.generationOpen(f.extension,f.claims,true,{}),f.generation);
  await assert.rejects(f.state.generationOpen(f.extension,{...f.claims,capability:randomUUID()},true,{}));
  assert.deepEqual(f.events.map(x=>x.event),['renderer_open','generation_open']);
});
test('ordinary close waits true management+extension closure; replay cannot attach',async()=>{
  const f=await setup();
  await f.state.terminal(f.terminal,id=>f.state.managementClosed(id));
  assert.equal(f.record.closed,false); // Beacon cannot close a live transport.
  assert.equal(f.record.terminal,false);
  await f.state.managementTransportClosed(f.management);
  await assert.rejects(f.state.managementOpen(f.management,f.claims,true));
  await assert.rejects(f.state.generationOpen(f.extension,f.claims,true,{}));
  assert.equal(f.events.some(x=>x.event==='renderer_terminal'),false);
  await f.state.generationClosed(f.extension);
  assert.deepEqual(f.events.map(x=>x.event),['renderer_open','generation_open','generation_quiesced','generation_fenced','renderer_terminal']);
  await f.state.terminal(f.terminal,id=>f.state.managementClosed(id));
  assert.equal(f.events.filter(x=>x.event==='renderer_terminal').length,1);
});
test('live transport plus beacon is not terminal; reconnect invalidates candidate',async()=>{
  const f=await setup();
  let forced=0;
  await f.state.terminal(f.terminal,()=>{forced++});
  assert.equal(forced,0);
  assert.equal(f.record.terminal,false);
  await f.state.managementOpen(f.management,f.claims,true);
  await f.state.managementTransportClosed(f.management);
  assert.equal(forced,0);
  assert.equal(f.record.terminal,false);
  assert.equal(f.events.some(x=>x.event==='renderer_terminal'),false);
});
test('crash, dirty, incomplete and foreign terminal do not retire',async()=>{
  const f=await setup();
  for (const bad of [
    {...f.terminal,modified_count:1},{...f.terminal,working_copies_complete:false},
    {...f.terminal,terminal:false},{...f.terminal,capability:randomUUID()},
    {...f.terminal,renderer_id:randomUUID()},{...f.terminal,foreign:true}
  ]) await assert.rejects(f.state.terminal(bad,()=>{throw Error('unexpected close')}));
  await f.state.generationClosed(f.extension);
  await f.state.managementClosed(f.management);
  assert.equal(f.events.some(x=>x.event==='renderer_terminal'),false);
});
test('restart is not renderer terminal; two renderer identities stay independent',async()=>{
  const f=await setup();
  await f.state.generationClosed(f.extension);
  const replacement=await f.state.generationOpen(randomUUID(),f.claims,false,{});
  assert.equal(replacement.generation.generation,2);
  const other=await f.state.managementOpen(randomUUID(),opening(),false);
  assert.notEqual(other.renderer_id,f.record.renderer_id);
  await assert.rejects(f.state.generationOpen(randomUUID(),{...f.claims,management_id:other.management_id},false,{}));
  assert.equal(f.events.some(x=>x.event==='renderer_terminal'),false);
});
test('Agent failure is not ignored; portable bridge never attests',async()=>{
  const denied=new RendererLifecycle(async()=>{throw Error('no authority')});
  const management=randomUUID(),input=opening();
  await assert.rejects(denied.managementOpen(management,input,false));
  const record=denied.renderers.get(input.renderer_id);
  await assert.rejects(denied.generationOpen(randomUUID(),denied.claims(record),false,{}));
  assert.equal(runtimeAuthority({SM_WORKSPACE_IPC_BRIDGE_HOST:'test'}),null);
  assert.equal(runtimeAuthority({}),null);
});
test('client emits only trusted pagehide after complete clean working copies and backups',async()=>{
  globalThis.crypto??=webcrypto;
  globalThis.location=new URL('https://example.invalid/workspace/abc/?folder=/workspace/project');
  const beacons=[];
  Object.defineProperty(globalThis,'navigator',{value:{sendBeacon:(url,body)=>{beacons.push({url,body});return true}},configurable:true});
  const client=await import('../../deploy/code-server/renderer_lifecycle_client.mjs?test');
  const initial=await client.claims(1,false), management=randomUUID(),capability=randomUUID();
  client.managementAccepted({tenonRenderer:{renderer_id:initial.renderer_id,management_id:management,capability}},management);
  const claims=await client.claims(2,false);
  assert.equal(claims.capability,capability);
  const workbench={isRestored:()=>true};
  const tracker={isReady:true,unrestoredBackups:new Set(),pendingBackupOperations:new Map(),suspended:false,
    workingCopyService:{dirtyCount:0,modifiedCount:0,workingCopies:[]},
    workingCopyBackupService:{pendingOperations:new Set(),impl:{model:{__tenonBackupScanComplete:true,count:()=>0}}}};
  client.setWorkbench(workbench);client.setTracker(tracker);
  client.terminal({type:'beforeunload',isTrusted:true});
  client.terminal({type:'pagehide',isTrusted:false});
  client.terminal({type:'pagehide',isTrusted:true,persisted:true});
  tracker.workingCopyBackupService.impl.model.__tenonBackupScanComplete=false; client.terminal({type:'pagehide',isTrusted:true,persisted:false}); tracker.workingCopyBackupService.impl.model.__tenonBackupScanComplete=true;
  tracker.unrestoredBackups.add('synthetic');client.terminal({type:'pagehide',isTrusted:true,persisted:false});tracker.unrestoredBackups.clear();
  tracker.workingCopyService.modifiedCount=1;client.terminal({type:'pagehide',isTrusted:true,persisted:false});tracker.workingCopyService.modifiedCount=0;
  assert.equal(beacons.length,0);
  client.terminal({type:'pagehide',isTrusted:true,persisted:false});
  assert.equal(beacons.length,1);
  assert.equal(beacons[0].url.pathname,'/workspace/abc/tenon-renderer-terminal');
  assert.deepEqual(JSON.parse(await beacons[0].body.text()),{...claims,modified_count:0,working_copies_complete:true,terminal:true});
  client.terminal({type:'pagehide',isTrusted:true,persisted:false});assert.equal(beacons.length,1);
});

import net from 'node:net';
import os from 'node:os';
import fs from 'node:fs/promises';
import path from 'node:path';
test('server authority sends exact current identity over Unix and refuses malformed ACK',async()=>{
  const dir=await fs.mkdtemp(path.join(os.tmpdir(),'tenon-renderer-authority-'));
  const sockPath=path.join(dir,'agent.sock'), identity={workspace_id:randomUUID(),lease_id:randomUUID(),fencing_epoch:3};
  const seen=[];
  let invalid=false;
  const server=net.createServer(socket=>{
    let buffer='';
    socket.on('data',bytes=>{
      buffer+=bytes.toString();
      if(!buffer.includes('\n'))return;
      const frame=JSON.parse(buffer.slice(0,buffer.indexOf('\n')));
      seen.push(frame);
      socket.write(JSON.stringify({...identity,nonce:invalid?randomUUID():frame.nonce,ok:true})+'\n');
    });
  });
  try {
    await new Promise(resolve=>server.listen(sockPath,resolve));
    const send=runtimeAuthority({SM_WORKSPACE_ID:identity.workspace_id,SM_WORKSPACE_LEASE_ID:identity.lease_id,
      SM_WORKSPACE_FENCING_EPOCH:'3',SM_WORKSPACE_IPC_SOCKET:sockPath});
    const event={event:'renderer_open',renderer_id:randomUUID(),management_id:randomUUID()};
    await send(event);
    assert.equal(seen[0].type,'renderer_lifecycle');
    assert.deepEqual(seen[0].payload,event);
    for(const [k,v] of Object.entries(identity))assert.equal(seen[0][k],v);
    invalid=true;
    await assert.rejects(send(event));
  }finally{
    await new Promise(resolve=>server.close(resolve));
    await fs.rm(dir,{recursive:true,force:true});
  }
});

test('server process binding is exact fork child PID and Linux start ticks',async()=>{
  const events=[];
  const state=new RendererLifecycle(async event=>events.push(event),pid=>{
    assert.equal(pid,123);
    const fields=['S','9',...Array(17).fill('0'),'182736',...Array(12).fill('0')];
    return parseChildStart('123 (name with ) bracket) '+fields.join(' '),pid,9);
  });
  const record=await state.managementOpen(randomUUID(),opening(),false);
  const extension=randomUUID();
  const {generation}=await state.generationOpen(extension,state.claims(record),false,{});
  await state.generationProcess(extension,123);
  assert.deepEqual(events.at(-1),{event:'generation_process',renderer_id:record.renderer_id,
    management_id:record.management_id,generation:1,extension_id:extension,session_id:generation.session_id,
    process_id:123,process_started:182736});
  await assert.rejects(state.generationProcess(extension,123));
  await assert.rejects(state.generationProcess(randomUUID(),123));
  assert.throws(()=>parseChildStart('123 (fake) S 10 '+Array(50).fill('4').join(' '),123,9));
});
