// Embedded only in the pinned code-server workbench build.
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
function randomUuid() {
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;
  bytes[8]=(bytes[8]&63)|128;
  const s=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
  return [s.slice(0,8),s.slice(8,12),s.slice(12,16),s.slice(16,20),s.slice(20)].join('-');
}
const rendererId=randomUuid();
let management, resolved=false, resolveManagement;
const managementReady=new Promise(resolve=>{resolveManagement=resolve});
let tracker, workbench, terminalSent=false;

export function setTracker(value) { tracker=value; }
export function setWorkbench(value) { workbench=value; }

export async function claims(type, reconnect) {
  if (type===1 && !reconnect) {
    return {renderer_id:rendererId,management_id:null,capability:null};
  }
  if (type!==1 && type!==2) return;
  const timer = new Promise((_,reject)=>setTimeout(()=>reject(new Error('Renderer management unavailable')),5000));
  await Promise.race([managementReady,timer]);
  return management;
}

export function managementAccepted(message, token) {
  const proof=message?.tenonRenderer;
  if (!proof) {
    if (!resolved) {resolved=true;resolveManagement();}
    return;
  }
  if (proof.renderer_id!==rendererId || proof.management_id!==token || !uuid.test(proof.capability)) {
    throw new Error('Invalid renderer management acknowledgment');
  }
  if (management && (management.management_id!==token || management.capability!==proof.capability)) {
    throw new Error('Renderer management acknowledgment changed');
  }
  management=Object.freeze({...proof});
  if (!resolved) {resolved=true;resolveManagement();}
}

export function terminal(event) {
  // beforeunload is cancelable; only the trusted native pagehide is final.
  if (!event || event.type!=='pagehide' || event.isTrusted!==true || event.persisted!==false || terminalSent || !management ||
    !tracker || !workbench) return;
  try {
    const collection=tracker.workingCopyService;
    const backups=tracker.workingCopyBackupService;
    if (workbench.isRestored()!==true || tracker.isReady!==true ||
      tracker.unrestoredBackups.size!==0 || tracker.pendingBackupOperations.size!==0 ||
      tracker.suspended || !collection || !backups ||
      collection.dirtyCount!==0 || collection.modifiedCount!==0 ||
      backups.pendingOperations?.size!==0 || backups.backupPathTransition ||
      backups.impl?.model?.__tenonBackupScanComplete!==true || backups.impl.model.count()!==0 ||
      collection.workingCopies.some(copy=>copy.isDirty()!==false || copy.isModified()!==false))
      return;
    const body=JSON.stringify({...management,modified_count:0,working_copies_complete:true,terminal:true});
    const url=new URL('tenon-renderer-terminal',location.href);
    if (url.origin!==location.origin) return;
    terminalSent=navigator.sendBeacon(url,new Blob([body],{type:'application/json'}));
  } catch {
    // Missing backup/hydration state or delivery means no proof, never fake clean.
  }
}
