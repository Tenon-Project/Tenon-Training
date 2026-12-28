import * as http from 'http';
import * as https from 'https';
import * as fs from 'fs';

type RecordValue = Record<string, unknown>;
export type StreamKind = 'project' | 'logs';
export type StreamMessage = {status: 'connected'|'reconnecting'|'denied'} | {event: 'changed'} |
    {event: 'log'; seq: number; text: string};
type Ticket = () => Promise<RecordValue>;
const maxFrame = 16 * 1024 * 1024;
const object = (v: unknown): v is RecordValue => !!v && typeof v === 'object' && !Array.isArray(v);
const wait = (ms: number, signal: AbortSignal) => new Promise<void>(resolve => {
  if (signal.aborted) return resolve();
  const finish = () => { clearTimeout(timer); signal.removeEventListener('abort', finish); resolve(); };
  const timer = setTimeout(finish, ms);
  signal.addEventListener('abort', finish, {once:true});
});

export function projectMessage(local:string, raw: unknown): StreamMessage|undefined {
  if (!object(raw) || raw.stream_id !== 'plugin/training-core/' + local || !object(raw.data)) return;
  const d=raw.data;
  if (local.startsWith('projects/') && raw.event_type==='training.project.updated' && d.project_id===local.split('/')[1] && ['jobs','members','deletion','overview','settings'].includes(String(d.kind))) {
    return {event:'changed'};
  }
  if (local.startsWith('jobs/') && raw.event_type==='training.log.chunk' && d.job_id===local.split('/')[1]
      && (d.stream==='stdout'||d.stream==='stderr') && typeof d.seq==='number' && Number.isSafeInteger(d.seq)
      && d.seq>=0 && d.seq<=2147483647 && raw.seq===d.seq && typeof d.text==='string' && d.text.length<=2097152) {
    return {event:'log',seq:d.seq,text:d.text};
  }
}

export async function subscribeTrainingSse(root:URL, local:string, getTicket:Ticket, signal:AbortSignal,
                                          emit:(m:StreamMessage)=>void):Promise<void> {
  let delay=1000;
  while (!signal.aborted) {
    let connectedAt=0;
    try {
      const ticket=await getTicket();
      if(signal.aborted)return;
      if(ticket.denied===true)throw new Error('denied');
      const path='/api/plugins/training-core/streams/'+local+'/sse';
      if(ticket.stream_id!==local || typeof ticket.url!=='string' ||
         !ticket.url.startsWith(path+'?ws_ticket=') || ticket.url.length!==path.length+11+43 ||
         !/^[A-Za-z0-9_-]{43}$/.test(ticket.url.slice(-43))) throw new Error('invalid_ticket');
      const url=new URL(ticket.url,root);
      if(url.origin!==root.origin || url.pathname!==path || url.hash || url.username || url.password)throw new Error('invalid_ticket');
      await new Promise<void>((resolve,reject)=>{
        let buffer='', ended=false;
        const finish=(error?:Error)=>{if(ended)return;ended=true;clearTimeout(watchdog);error?reject(error):resolve();};
        let watchdog:ReturnType<typeof setTimeout>;
        const arm=()=>{clearTimeout(watchdog);watchdog=setTimeout(()=>request.destroy(new Error('stream_idle')),90000);};
        const caPath='/run/secrets/panel-public-ca.pem';
        const options = {headers:{Accept:'text/event-stream','Cache-Control':'no-cache'},signal,
          ...(url.protocol==='https:'&&fs.existsSync(caPath)?{ca:fs.readFileSync(caPath)}:{})};
        const request=(url.protocol==='https:'?https:http).get(url, options, response=>{
          if(response.statusCode===401||response.statusCode===403){response.destroy();finish(new Error('denied'));return;}
          if(response.statusCode!==200||!String(response.headers['content-type']||'').toLowerCase().startsWith('text/event-stream')){
            response.destroy();finish(new Error('stream_unavailable'));return;
          }
          connectedAt=Date.now(); emit({status:'connected'});
          response.setEncoding('utf8');
          response.on('data',(part:string)=>{
            if(signal.aborted||ended)return;
            arm();buffer+=part;
            if(buffer.length>maxFrame){request.destroy(new Error('stream_frame_too_large'));return;}
            let match:RegExpExecArray|null;
            while((match=/\r?\n\r?\n/.exec(buffer))){
              const frame=buffer.slice(0,match.index);buffer=buffer.slice(match.index+match[0].length);
              const lines=frame.split(/\r?\n/);
              const data=lines.filter(l=>l.startsWith('data:')).map(l=>l.slice(5).replace(/^ /,'')).join('\n');
              if(!data)continue;
              try{const event=projectMessage(local,JSON.parse(data));if(event)emit(event);}catch{/* malformed events cannot execute code */}
            }
          });
          response.on('error',finish);response.on('end',()=>finish());response.on('close',()=>finish());
        });
        request.on('error',finish);arm();
      });
    } catch(error) {
      if(signal.aborted)return;
      if(error instanceof Error && (error.message==='denied'||error.message==='invalid_ticket'||
          error.message.includes('workspace_session_stale'))){emit({status:'denied'});return;}
    }
    if(signal.aborted)return;
    emit({status:'reconnecting'});
    if(connectedAt && Date.now()-connectedAt>30000)delay=1000;
    await wait(delay,signal);
    delay=Math.min(60000,delay*2);
  }
}
