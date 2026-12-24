import {randomUUID} from 'node:crypto';
import net from 'node:net';
import {readFileSync} from 'node:fs';

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const sameKeys = (obj, keys) => obj && typeof obj === 'object' && !Array.isArray(obj) &&
  Object.keys(obj).length === keys.length && keys.every(key => Object.hasOwn(obj,key));

const envNames = Object.freeze({
  renderer_id: 'SM_WORKSPACE_RENDERER_ID',
  management_id: 'SM_WORKSPACE_MANAGEMENT_ID',
  generation: 'SM_WORKSPACE_RENDERER_GENERATION',
  extension_id: 'SM_WORKSPACE_EXTENSION_CONNECTION_ID',
  session_id: 'SM_WORKSPACE_EXTENSION_SESSION_ID',
});
const MAX_RENDERERS = 64;
const MAX_RENDERER_HISTORY = 4096;
const MAX_GENERATIONS = 32;
const MAX_FRAME = 8192;
const TERMINAL_WINDOW_MS = 10000;

export function runtimeAuthority(env = process.env) {
  const workspace_id = env.SM_WORKSPACE_ID;
  const lease_id = env.SM_WORKSPACE_LEASE_ID;
  const fencing_epoch = Number(env.SM_WORKSPACE_FENCING_EPOCH || 0);
  const path = env.SM_WORKSPACE_IPC_SOCKET;
  if (env.SM_WORKSPACE_IPC_BRIDGE_HOST) return null; // Explicit portable E2E cannot attest kernel peer identity.
  if (!path) return null; // Preview/standalone code-server has no Agent authority.

  if (!uuid.test(workspace_id) || !uuid.test(lease_id) ||
      !Number.isSafeInteger(fencing_epoch) || fencing_epoch < 1 ||
      typeof path !== 'string' || !path.startsWith('/') || path.length > 512 || path.includes('\0'))
    throw new Error('Renderer lifecycle runtime binding unavailable');
  const identity = Object.freeze({workspace_id, lease_id, fencing_epoch});
  return event => new Promise((resolve,reject) => {
    const nonce = randomUUID(), deadline = Date.now()+2500;
    let buffer = '', settled = false;
    const socket = net.createConnection({path});
    const finish = (error) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      error ? reject(error) : resolve();
    };
    socket.setTimeout(2500, () => finish(new Error('Renderer lifecycle timeout')));
    socket.once('error', () => finish(new Error('Renderer lifecycle IPC unavailable')));
    socket.once('close', () => finish(new Error('Renderer lifecycle IPC closed')));
    socket.once('connect', () => socket.write(JSON.stringify({
      ...identity,nonce,deadline,type:'renderer_lifecycle',payload:event,
    })+'\n'));
    socket.on('data', chunk => {
      buffer += chunk.toString('utf8');
      if (Buffer.byteLength(buffer)>MAX_FRAME) return finish(new Error('Renderer lifecycle response too large'));
      if (!buffer.includes('\n')) return;
      try {
        const reply = JSON.parse(buffer.slice(0,buffer.indexOf('\n')));
        if (reply.ok !== true || reply.nonce !== nonce ||
          Object.keys(identity).some(key => reply[key] !== identity[key]))
          throw new Error('Renderer lifecycle rejected');
        finish();
      } catch { finish(new Error('Renderer lifecycle rejected')); }
    });
  });
}

export function parseChildStart(stat,pid,parentPid) {
  const last=stat.lastIndexOf(')');
  if (last<0 || stat.slice(0,stat.indexOf('(')).trim()!==String(pid))
    throw new Error('Invalid extension host process identity');
  const fields=stat.slice(last+2).trim().split(/\s+/);
  const start=Number(fields[19]);
  if (Number(fields[1])!==parentPid || !Number.isSafeInteger(start) || start<1 ||
      String(start)!==fields[19]) throw new Error('Extension host process identity unavailable');
  return start;
}

function childStart(pid) {
  if (!Number.isSafeInteger(pid)||pid<1) throw new Error('Extension host PID unavailable');
  return parseChildStart(readFileSync(`/proc/${pid}/stat`,'utf8'),pid,process.pid);
}

/** Owns the management/EH metadata for this authenticated code-server process. */
export class RendererLifecycle {
  constructor(send,readChildStart=childStart) {
    this.send = send;
    this.readChildStart=readChildStart;
    this.renderers = new Map();
    this.connections = new Map();
  }
  get enabled() { return Boolean(this.send); }

  async submit(record, payload) {
    // Preserve event ordering even when sockets close concurrently.
    const task = record.queue.then(() => this.send(payload));
    record.queue = task.catch(() => { record.failed = true; });
    await task;
  }

  async managementOpen(id, claims, reconnect) {
    if (!this.enabled) return null;
    if (!uuid.test(id) || !sameKeys(claims,['renderer_id','management_id','capability']) || !uuid.test(claims.renderer_id))
      throw new Error('Renderer lifecycle invalid management identity');
    let record = this.renderers.get(claims.renderer_id);
    if (reconnect) {
      if (!record || record.closed || record.terminal || record.failed ||
          record.management_id !== id || claims.management_id !== id || claims.capability !== record.capability)
        throw new Error('Renderer lifecycle management reconnect rejected');
      record.transportClosedAt=0;
      record.terminalCandidate=null; // A successful resume invalidates stale close candidates.
      return record;
    }
    if (record || claims.management_id !== null || claims.capability !== null ||
        this.connections.has(id) || this.renderers.size >= MAX_RENDERER_HISTORY ||
        [...this.renderers.values()].filter(record => !record.sentTerminal).length >= MAX_RENDERERS)
      throw new Error('Renderer lifecycle management open rejected');
    record = {renderer_id: claims.renderer_id, management_id:id, capability:randomUUID(),
      generations:new Map(), sequence:0, closed:false, terminal:false, terminalCandidate:null, transportClosedAt:0, failed:false, queue:Promise.resolve()};
    this.renderers.set(record.renderer_id,record);
    this.connections.set(id,{record,kind:'management'});
    await this.submit(record,{event:'renderer_open',renderer_id:record.renderer_id,management_id:id});
    return record;
  }

  claims(record) {
    return record && {renderer_id:record.renderer_id,management_id:record.management_id,capability:record.capability};
  }
  async generationOpen(id, claims, reconnect, env) {
    if (!this.enabled) {
      if (!reconnect && env && typeof env === 'object') for (const name of Object.values(envNames)) delete env[name];
      return null;
    }
    if (!uuid.test(id) || !sameKeys(claims,['renderer_id','management_id','capability']))
      throw new Error('Renderer lifecycle generation identity invalid');
    const record = this.renderers.get(claims.renderer_id);
    if (!record || record.closed || record.terminal || record.failed ||
      claims.management_id!==record.management_id || claims.capability!==record.capability)
      throw new Error('Renderer lifecycle connection rejected');
    let generation = record.generations.get(id);
    if (reconnect) {
      if (!generation || generation.closed) throw new Error('Renderer lifecycle extension reconnect rejected');
      return generation;
    }
    if (generation || this.connections.has(id) || record.sequence >= MAX_GENERATIONS)
      throw new Error('Renderer lifecycle generation open rejected');
    generation = {
      renderer_id:record.renderer_id,management_id:record.management_id,generation:++record.sequence,
      extension_id:id,session_id:randomUUID(),closed:false,quiesced:false,
    };
    record.generations.set(id,generation);
    this.connections.set(id,{record,kind:'extension'});
    await this.submit(record,{event:'generation_open',...this.generationIdentity(generation)});
    if (record.terminal || record.closed || record.failed) {
      await this.generationClosed(id);
      throw new Error('Renderer terminated before generation could start');
    }
    // Server-generated binding overrides every reserved value supplied by the renderer.
    if (!env || typeof env !== 'object' || Array.isArray(env)) env={};
    for (const [key,name] of Object.entries(envNames)) env[name]=String(generation[key]);
    return {generation,env};
  }
  async generationProcess(id,pid) {
    if (!this.enabled) return;
    const found=this.connections.get(id);
    if (!found || found.kind!=='extension') throw new Error('Extension generation missing');
    const {record}=found, generation=record.generations.get(id);
    if (!generation || generation.closed || record.terminal || record.failed ||
        generation.process_id!==undefined) throw new Error('Extension generation process rejected');
    const started=this.readChildStart(pid);
    if (!Number.isSafeInteger(pid)||pid<1||!Number.isSafeInteger(started)||started<1)
      throw new Error('Invalid extension generation process');
    generation.process_id=pid;
    generation.process_started=started;
    await this.submit(record,{event:'generation_process',...this.generationIdentity(generation),
      process_id:pid,process_started:started});
  }
  generationIdentity(generation) {
    const {renderer_id,management_id,generation:sequence,extension_id,session_id}=generation;
    return {renderer_id,management_id,generation:sequence,extension_id,session_id};
  }
  async managementTransportClosed(id) {
    const found=this.connections.get(id);
    if (!found || found.kind!=='management') return;
    found.record.transportClosedAt=Date.now();
    await this.tryFence(found.record);
  }
  async managementClosed(id) {
    const found=this.connections.get(id);
    if (!found || found.kind!=='management') return;
    found.record.closed=true;
    // A real protocol disposal also independently proves transport departure.
    found.record.transportClosedAt ||= Date.now();
    await this.tryFence(found.record);
    await this.maybeTerminal(found.record);
  }
  async generationClosed(id) {
    const found=this.connections.get(id);
    if (!found || found.kind!=='extension') return;
    const {record}=found, generation=record.generations.get(id);
    if (!generation || generation.closed) return;
    generation.closed=true;
    await this.quiesce(record,generation);
    await this.submit(record,{event:'generation_fenced',...this.generationIdentity(generation)});
    generation.fenced=true;
    await this.maybeTerminal(record);
  }
  async quiesce(record,generation) {
    if (generation.quiesced) return;
    generation.quiesced=true;
    await this.submit(record,{event:'generation_quiesced',...this.generationIdentity(generation)});
  }
  async terminal(claims, closeManagement) {
    if (!this.enabled || !sameKeys(claims,['renderer_id','management_id','capability',
      'modified_count','working_copies_complete','terminal']) ||
      claims.modified_count!==0 || claims.working_copies_complete!==true || claims.terminal!==true)
      throw new Error('Renderer lifecycle terminal proof invalid');
    const record=this.renderers.get(claims.renderer_id);
    if (!record || record.failed || record.management_id!==claims.management_id ||
      record.capability!==claims.capability) throw new Error('Renderer lifecycle terminal proof rejected');
    if (!record.terminal) {
      record.terminalCandidate={receivedAt:Date.now(),closeManagement};
      await this.tryFence(record);
    }
    await this.maybeTerminal(record);
  }
  async tryFence(record) {
    const candidate=record.terminalCandidate;
    if (record.terminal || record.failed || !candidate || !record.transportClosedAt) return;
    // Never manufacture a server close from a renderer beacon alone. The
    // independently observed socket/protocol departure must be near that proof.
    if (Math.abs(candidate.receivedAt-record.transportClosedAt)>TERMINAL_WINDOW_MS) {
      record.terminalCandidate=null;
      return;
    }
    record.terminal=true; // Fence reconnect before disposing the closed transport.
    record.terminalCandidate=null;
    if (!record.closed) await candidate.closeManagement(record.management_id);
  }
  async maybeTerminal(record) {
    if (!record.terminal || !record.closed || record.failed || record.sentTerminal ||
      [...record.generations.values()].some(generation => !generation.fenced)) return;
    record.sentTerminal=true;
    await this.submit(record,{event:'renderer_terminal',renderer_id:record.renderer_id,
      management_id:record.management_id,modified_count:0,working_copies_complete:true,terminal:true});
  }
}
