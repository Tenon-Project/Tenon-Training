/* Real loopback SSE server; no production connection or credentials. */
const assert=require('node:assert/strict'),http=require('node:http'),path=require('node:path'),crypto=require('node:crypto');
const {subscribeTrainingSse}=require(path.join(process.env.TENON_EXTENSION_TEST_DIST||path.resolve(__dirname,'../../extension/dist'),'trainingSse.js'));
const job='00000001-1111-4111-8111-111111111111',other='00000002-1111-4111-8111-111111111111';
const local='jobs/'+job+'/all', endpoint='/api/plugins/training-core/streams/'+local+'/sse';
const issued=new Set(),used=new Set(),messages=[];
let calls=0,closed=0;
const frame=(id,seq,text)=>'event: message\r\ndata: '+JSON.stringify({stream_id:'plugin/training-core/'+local,event_type:'training.log.chunk',seq,data:{job_id:id,stream:'stderr',seq,text}})+'\r\n\r\n';
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost');const ticket=url.searchParams.get('ws_ticket');
 if(url.pathname!==endpoint||!issued.has(ticket)||used.has(ticket)){res.writeHead(403).end();return;}
 assert.equal(req.headers.authorization,undefined);used.add(ticket);calls++;
 res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache'});
 req.on('close',()=>closed++);
 const raw=Buffer.from(frame(other,2,'foreign')+frame(job,calls,'\x1b[31m中文\x1b[0m\r\n'));
 const split=raw.indexOf(Buffer.from('中'))+1;
 res.write(raw.subarray(0,split));setTimeout(()=>{if(!res.destroyed){res.write(raw.subarray(split));if(calls===1)res.end();}},40);
});
(async()=>{
 await new Promise(r=>server.listen(0,'127.0.0.1',r));
 const root=new URL('http://127.0.0.1:'+server.address().port),controller=new AbortController();
 const pending=subscribeTrainingSse(root,local,async()=>{const ticket=crypto.randomBytes(32).toString('base64url');issued.add(ticket);return {stream_id:local,url:endpoint+'?ws_ticket='+ticket};},controller.signal,m=>{messages.push(m);if(m.event==='log'&&m.seq===2)controller.abort();});
 const timeout=setTimeout(()=>controller.abort(),6000);await pending;clearTimeout(timeout);
 await new Promise(r=>setTimeout(r,80));
 assert.deepEqual(messages.filter(m=>m.event==='log'),[1,2].map(seq=>({event:'log',seq,text:'\x1b[31m中文\x1b[0m\r\n'})));
 assert.equal(calls,2);assert.equal(closed,2);assert.equal(used.size,2);
 assert.ok(messages.some(m=>m.status==='reconnecting'));
 const denied=[];await subscribeTrainingSse(root,local,async()=>({stream_id:local,url:'https://example.invalid'+endpoint+'?ws_ticket='+crypto.randomBytes(32).toString('base64url')}),new AbortController().signal,m=>denied.push(m));assert.deepEqual(denied,[{status:'denied'}]);assert.equal(calls,2);
 console.log('PASS: real loopback SSE framing/UTF8/ANSI, cross-job event denial, fresh ticket reconnect, abort socket close, arbitrary URL rejected.');
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>server.close());
