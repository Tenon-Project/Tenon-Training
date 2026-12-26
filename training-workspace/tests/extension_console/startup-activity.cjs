const assert=require('node:assert/strict');
const {test}=require('node:test');
const Module=require('node:module');
const original=Module._load;
Module._load=function(request,...args){return request==='vscode'?{}:original.call(this,request,...args)};
const path=require('node:path');
const {StartupActivityProbe}=require(path.join(process.env.TENON_EXTENSION_TEST_DIST || path.resolve(__dirname, '../../extension/dist'), 'extension.js'));
Module._load=original;
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function waitFor(fn){for(let i=0;i<100;i++){if(fn())return;await sleep(2)}throw Error('timeout')}
test('startup unknown is retried; one confirmed report ends the probe',async()=>{
 let attempts=0,confirmed=0;
 const probe=new StartupActivityProbe(async alive=>{assert(alive());attempts++;if(attempts<3)return false;confirmed++;return true},[1,1,1,1]);
 probe.start();probe.start();
 await waitFor(()=>confirmed===1);await sleep(20);
 assert.equal(attempts,3);assert.equal(confirmed,1);probe.dispose();
});
test('persistent unknown remains bounded, not an idle heartbeat',async()=>{
 let attempts=0;
 const probe=new StartupActivityProbe(async ()=>{attempts++;return false},[1,1,1]);
 probe.start();await waitFor(()=>attempts===4);await sleep(20);assert.equal(attempts,4);probe.dispose();
});
test('disposed probe cannot authorize publication or schedule retry',async()=>{
 let attempts=0,finish;
 const probe=new StartupActivityProbe(async alive=>{attempts++;await new Promise(r=>finish=r);assert.equal(alive(),false);return false},[1,1,1]);
 probe.start();await waitFor(()=>!!finish);probe.dispose();finish();await sleep(20);assert.equal(attempts,1);
});
test('transient report failure is retried within the same finite probe',async()=>{
 let attempts=0,confirmed=0;
 const probe=new StartupActivityProbe(async ()=>{attempts++;if(attempts===1)throw Error('offline');confirmed++;return true},[1,1]);
 probe.start();await waitFor(()=>confirmed===1);await sleep(15);assert.equal(attempts,2);probe.dispose();
});
