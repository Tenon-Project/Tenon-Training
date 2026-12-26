// Local isolated regression: the server creates an operation, then the IPC reply is lost.
const assert = require('node:assert/strict');
const path = require('node:path');
const {TrainingSubmissionAttempt} = require(path.join(process.env.TENON_EXTENSION_TEST_DIST || path.resolve(__dirname, '../../extension/dist'), 'trainingSubmissionAttempt.js'));
(async () => {
  let record, sends=0, prepared=0, lost=true, writes=0;
  const operations=new Map();
  const controller=()=>new TrainingSubmissionAttempt(
    ()=>record,
    async value=>{writes++;record=structuredClone(value);},
    async payload=>{
      sends++;
      const id=payload.options.submission_id;
      const prior=operations.get(id);
      if(prior)assert.deepEqual(payload, prior.payload);
      else operations.set(id,{payload:structuredClone(payload),operation_id:'server-generated-operation'});
      if(lost){lost=false;throw new Error('IPC disconnected after commit');}
      return {operation_id:operations.get(id).operation_id};
    },
  );
  let attempt=controller();
  const prepare=async()=>{prepared++;return {options:{submission_id:'stable-client-id'},dirty:{commit:'a'.repeat(40)},snapshot_id:'original-snapshot'};};
  await assert.rejects(attempt.begin(prepare), /disconnected/);
  assert.equal(attempt.hasPending(),true);
  await assert.rejects(attempt.begin(prepare), /submission_uncertain/);
  assert.equal(prepared,1);
  // A replacement extension host rehydrates the same workspace state.
  attempt=controller();
  assert.deepEqual(await attempt.resume(),{operation_id:'server-generated-operation'});
  assert.equal(sends,2);assert.equal(operations.size,1);assert.equal(prepared,1);
  assert.equal(attempt.hasPending(),false);
  // Loss of the webview response after acceptance still cannot create a second task.
  attempt=controller();assert.equal(attempt.acceptedOperation().operation_id,'server-generated-operation');
  await assert.rejects(attempt.begin(prepare),/busy/);
  assert.equal((await attempt.resume()).operation_id,'server-generated-operation');assert.equal(sends,2);
  await attempt.finish('unrelated-operation');assert.ok(attempt.acceptedOperation());
  await attempt.finish('server-generated-operation');assert.equal(attempt.acceptedOperation(),undefined);
  await assert.rejects(attempt.resume(),/invalid_request/);
  const before=writes;await assert.rejects(attempt.begin(async()=>{throw new Error('save failed');}),/save failed/);assert.equal(writes,before);
  // Failed durable storage must not send the remote create operation.
  const storageFailure=new TrainingSubmissionAttempt(()=>undefined,async()=>{throw new Error('local storage unavailable');},async()=>{throw new Error('unexpected send');});
  await assert.rejects(storageFailure.begin(prepare),/local storage unavailable/);
  console.log('PASS: stable submit payload, lost reply/restart, accepted operation recovery, terminal retirement, persistence failure');
})().catch(error=>{console.error(error);process.exit(1);});
