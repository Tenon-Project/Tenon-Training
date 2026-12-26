/* Local-only harness: real extension Webview host + actual Chromium webview renderer.
 * Run with NODE_PATH pointing to the repo's web_develop/node_modules:
 * node tests/extension_console/console-ui.cjs [output-directory]
 */
const assert=require('node:assert/strict');
const Module=require('node:module'), http=require('node:http'), fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const {chromium}=require('playwright');
const extension=path.resolve(__dirname,'../../extension');
const output=path.resolve(process.argv[2]||os.tmpdir());fs.mkdirSync(output,{recursive:true});
const ids=Object.fromEntries(['job','job2','exp','env','version','dataset','revision','operation','newjob'].map((x,i)=>[x,`${(i+1).toString(16).padStart(8,'0')}-1111-4111-8111-111111111111`]));
const calls=[];let panel,sidebar,browser,server,base;let submitted=false,pendingSubmission=false,logReads=0,failRead=false,emptyRead=false,rateRead=false;
function webview(name){
  return {name,html:'',options:{},cspSource:base,asWebviewUri:v=>base+'/media/'+path.basename(v.path),listeners:new Set(),page:null,
    onDidReceiveMessage(fn){this.listeners.add(fn);return {dispose:()=>this.listeners.delete(fn)};},
    async postMessage(message){if(this.page&&!this.page.isClosed())await this.page.evaluate(value=>window.dispatchEvent(new MessageEvent('message',{data:value})),message);return true;}};
}
const vs={env:{language:'zh-cn'},Uri:{joinPath:(v,...segments)=>({path:path.join(v.path,...segments)})},ViewColumn:{One:1},window:{
  createWebviewPanel(){const w=webview('panel');panel={webview:w,reveal(){},onDidDispose(){return {dispose(){}};},dispose(){}};return panel;}}};
const loader=Module._load;Module._load=function(request,...args){return request==='vscode'?vs:loader.call(this,request,...args);};
const {TrainingConsole,validateQuery,validateSubmission}=require(path.join(process.env.TENON_EXTENSION_TEST_DIST||path.join(extension,'dist'),'trainingConsole.js'));Module._load=loader;
const item=(key,label,state='')=>({id:ids[key],label,state});
const jobRows=()=>[item('job','图像分类 <img src=x onerror=alert(1)>','running'),item('job2','已完成基线','completed'),...(submitted?[item('newjob','浏览器提交夹具','queued')]:[])];
const host={
 async read(kind,page,id){calls.push({action:'read',kind,page,id});if(kind==='jobs'||kind==='project_jobs'){if(rateRead){rateRead=false;throw new Error('Workspace IPC rejected request: training_read_rate_limited');}if(failRead){failRead=false;throw new Error('fixture private error should not be exposed');}return {items:emptyRead?[]:jobRows(),more:false};}
  if(kind==='capacity')return {by_node:[ids.job,ids.job2].map((node_uuid,i)=>({node_uuid,node_name:'节点'+i,cpu_model:'EPYC',cpu_count:12,memory_bytes:32*1024**3,free_cpu_count:8,free_memory_bytes:16*1024**3,devices:[...Array.from({length:2},()=>({vendor:'nvidia',model:'A100',memory_gb:40,busy:false})),...(i?[]:[{vendor:'nvidia',model:'Tesla P4',memory_gb:7.5,busy:false}])]}))};
  if(kind==='job_detail')return {id,name:'图像分类 <img src=x onerror=alert(1)>',state:'running',entrypoint:'train.py',priority:0,gpu_count:1,compute:'gpu',submitted_at:'2026-12-23T08:00:00Z',started_at:null,finished_at:null,exit_code:null,env_vars:{SECRET:'NEVER_RENDER_FIXTURE_SECRET'},secret_refs:['NEVER_RENDER_FIXTURE_SECRET']};
  if(kind==='stdout'||kind==='stderr')return {text:kind+' 真实夹具日志 '+(++logReads)+'\n<script>alert(1)</script>',state:'running'};
  return {items:{experiments:[item('exp','图像分类实验')],environments:[item('env','Python 训练环境')],versions:[{...item('version','3.11 稳定版'),environment_kind:'docker'},{...item('env','虚拟环境'),environment_kind:'venv'}],datasets:[item('dataset','训练图片')],revisions:[item('revision','v1')]}[kind],more:false};
 },
 async submit(options){calls.push({action:'submit',options});assert.equal(options.experiment_id,ids.exp);assert.equal(options.config.env_preset_version_id,ids.version);assert.deepEqual(options.config.dataset_version_ids,[ids.revision]);assert.equal(options.config.entrypoint,'python train.py --epochs 10');assert.deepEqual(options.config.args,[]);assert.equal(options.config.max_runtime_seconds,259200);assert.deepEqual(options.config.node_constraint,{node_uuids:[ids.job,ids.job2],gpu_counts:{[ids.job]:2,[ids.job2]:1},compute:{cpu_model:'EPYC',cpu_cores:2,memory_gib:4}});assert.deepEqual(options.config.gpu_request,{kind:'gpu',vendor:'nvidia',model:'A100',count:2,min_memory_gb:8});submitted=true;pendingSubmission=true;throw new Error('fixture lost accepted reply');},
 hasPendingSubmission(){return pendingSubmission;}, acceptedOperation(){return undefined;},
 async resumeSubmission(){calls.push({action:'resumeSubmission'});assert.equal(pendingSubmission,true);pendingSubmission=false;return{operation_id:ids.operation};},
 async status(id){calls.push({action:'status',id});assert.equal(id,ids.operation);return {state:'succeeded',job_id:ids.newjob};},
 async openJob(id){calls.push({action:'openJob',id});return true;},async openProject(){return true;}
};
function unit(){
 const valid={experiment_id:ids.exp,name:'训练',priority:0,config:{env_preset_version_id:ids.version,dataset_version_ids:[ids.revision],entrypoint:'train.py',args:['--epochs','10'],gpu_request:{kind:'cpu',vendor:'cpu',count:1,min_memory_gb:0},max_runtime_seconds:0}};
 assert.equal(validateSubmission(valid).config.entrypoint,'train.py');
 assert.equal(validateSubmission(valid).config.max_runtime_seconds,0);
 for(const node_constraint of [{unknown:true},{node_uuids:[ids.job,ids.job]},{compute:{cpu_cores:2,memory_gib:0}},{gpu_counts:{[ids.job]:1}}])assert.throws(()=>validateSubmission({...valid,config:{...valid.config,node_constraint}}));
 for (const bad of [{...valid,unknown:1},{...valid,experiment_id:'https://untrusted.invalid'},{...valid,config:{...valid.config,secret_refs:['x']}},{...valid,config:{...valid.config,args:[{},'x']}},{...valid,config:{...valid.config,gpu_request:{kind:'gpu',count:-1,min_memory_gb:0}}}])assert.throws(()=>validateSubmission(bad));
 for(const bad of [{id:1,action:'openDashboard',payload:{}},{id:1,action:'read',payload:{kind:'project_jobs',page:1,project_id:ids.job}},{id:1,action:'read',payload:{kind:'secret',page:1}},{id:1,action:'exec',payload:{command:'shell'}},{id:1,action:'openJob',payload:{id:'https://untrusted.invalid'}}])assert.throws(()=>validateQuery(bad));
 assert.equal(validateQuery({id:1,action:'read',payload:{kind:'stdout',page:1,id:ids.job}}).action,'read');
}

async function readQueueRegression(){
 const seen=[],replies=[],pending=[];
 const probeHost={...host,read(kind,page,id){seen.push({kind,page,id});return new Promise(resolve=>pending.push(()=>resolve({items:[],more:false})));}};
 const c=new TrainingConsole({path:extension},probeHost);
 const makeView=()=>{const w=webview('probe');w.postMessage=async message=>{replies.push(message);return true;};
 c.resolveWebviewView({webview:w,onDidDispose(){return{dispose(){}};}});return w;};
 const a=makeView(),b=makeView(),read=(w,id,page)=>[...w.listeners][0]({id,action:'read',payload:{kind:'project_jobs',page}});
 const settle=()=>new Promise(resolve=>setImmediate(resolve));
 const requests=[read(a,1,1),read(b,2,1),...Array.from({length:11},(_,i)=>read(a,i+3,i+2))];
 await settle();assert.equal(seen.length,4);assert.equal(seen.filter(x=>x.page===1).length,1);
 const excess=read(a,99,99);await settle();assert.equal(replies.find(r=>r.id===99)?.error,'busy');
 for(let i=0;i<3;i++){for(const resolve of pending.splice(0))resolve();await settle();}
 await Promise.all([...requests,excess]);assert.equal(seen.length,12);assert.equal(replies.filter(r=>r.ok).length,13);
 c.dispose();console.log('PASS: 4 concurrent, 8 queued, duplicate coalesced across views, overflow rejected.');
}

async function pageFor(w,viewport){const p=await browser.newPage({viewport,colorScheme:'dark'});w.page=p;const errors=[];p.on('pageerror',e=>errors.push(e.message));p.on('console',m=>{if(m.type()==='error')console.log('[webview console]',m.text())});
 await p.exposeFunction('hostMessage',data=>{for(const fn of w.listeners)void fn(data);});
 await p.addInitScript(()=>{let state;window.acquireVsCodeApi=()=>({postMessage:m=>window.hostMessage(m),getState:()=>state,setState:s=>{state=s;}});});
 await p.goto(base+'/'+w.name);return {p,errors};}
async function waitText(p,text){await p.getByText(text,{exact:true}).first().waitFor({timeout:12000});}
(async()=>{
 unit();
 server=http.createServer((req,res)=>{const pathname=new URL(req.url,'http://localhost').pathname;if(pathname==='/sidebar'||pathname==='/panel'){const w=pathname==='/sidebar'?sidebar:panel.webview;res.setHeader('Content-Type','text/html; charset=utf-8');
  // Fixture mirrors the media CSP and VS Code theme custom properties (the real workbench injects them).
  res.end(w.html.replace('</head>',`<link href="${base}/fixture-theme.css" rel="stylesheet"></head>`));}
 else if(pathname==='/fixture-theme.css'){res.setHeader('Content-Type','text/css');res.end(`:root{--vscode-foreground:#d5d5db;--vscode-editor-background:#202024;--vscode-sideBar-background:#27272b;--vscode-panel-border:#424249;--vscode-descriptionForeground:#acabb5;--vscode-textLink-foreground:#87baff;--vscode-focusBorder:#5aa7ff;--vscode-button-background:#1d75ba;--vscode-button-foreground:#fff;--vscode-button-hoverBackground:#2388d1;--vscode-button-secondaryBackground:#38383f;--vscode-button-secondaryForeground:#eee;--vscode-button-secondaryHoverBackground:#49494e;--vscode-input-background:#302f35;--vscode-input-foreground:#eee;--vscode-input-border:#55545d;--vscode-editor-inactiveSelectionBackground:#353944;--vscode-errorForeground:#ff8c8c;--vscode-testing-iconPassed:#80d4a0;--vscode-editorWarning-foreground:#e8b968;--vscode-list-hoverBackground:#303340;--vscode-terminal-background:#1c1b1f;--vscode-font-size:13px;--vscode-editor-font-family:monospace}@media(prefers-color-scheme:light){:root{--vscode-foreground:#25262c;--vscode-editor-background:#f7f8fa;--vscode-sideBar-background:#fff;--vscode-panel-border:#d2d5db;--vscode-descriptionForeground:#5e6470;--vscode-textLink-foreground:#145a9e;--vscode-focusBorder:#0867b5;--vscode-button-secondaryBackground:#e4e7ed;--vscode-button-secondaryForeground:#25262c;--vscode-button-secondaryHoverBackground:#d6dce4;--vscode-input-background:#fff;--vscode-input-foreground:#25262c;--vscode-input-border:#c8cdd5;--vscode-editor-inactiveSelectionBackground:#e4edf7;--vscode-errorForeground:#a51b23;--vscode-testing-iconPassed:#1b7042;--vscode-editorWarning-foreground:#916109;--vscode-list-hoverBackground:#eaf1f9;--vscode-terminal-background:#fff}}`);}
 else if(pathname==='/favicon.ico'){res.writeHead(204);res.end();}
 else if(['/media/training-console.js','/media/training-console.css'].includes(pathname)){res.setHeader('Content-Type',pathname.endsWith('.js')?'application/javascript':'text/css');res.end(fs.readFileSync(path.join(extension,pathname)));}else{res.writeHead(404);res.end();}});
 await new Promise(r=>server.listen(0,'127.0.0.1',r));base='http://127.0.0.1:'+server.address().port;
 const controller=new TrainingConsole({path:extension},host);sidebar=webview('sidebar');controller.resolveWebviewView({webview:sidebar,onDidDispose(){return {dispose(){}};}});
 await readQueueRegression();
 browser=await chromium.launch({headless:true,channel:'chrome'});
 const s=await pageFor(sidebar,{width:290,height:750});await waitText(s.p,'最近项目任务');await waitText(s.p,'已完成基线');assert.equal(await s.p.locator('img').count(),0);await s.p.screenshot({path:path.join(output,'training-sidebar.png')});
 await s.p.getByRole('button',{name:'训练任务与日志'}).click();assert.ok(panel);
 const {p,errors}=await pageFor(panel.webview,{width:1250,height:900});await waitText(p,'训练控制台');await waitText(p,'已完成基线');assert.equal(await p.locator('img').count(),0);
 await p.getByRole('searchbox').fill('基线');assert.equal(await p.locator('.job-row').count(),1);await p.getByRole('searchbox').fill('不存在');await waitText(p,'没有匹配任务');await p.getByRole('searchbox').fill('');failRead=true;await p.getByRole('button',{name:'刷新',exact:true}).click();await p.getByText('暂时无法连接训练服务，请稍后重试。').waitFor();assert.ok(!(await p.locator('body').innerText()).includes('fixture private error'));await p.getByRole('button',{name:'重试',exact:true}).click();await waitText(p,'已完成基线');rateRead=true;await p.getByRole('button',{name:'刷新',exact:true}).click();await waitText(p,'请求过于频繁，请约一分钟后重试。');await p.screenshot({path:path.join(output,'training-rate-limited.png')});await p.getByRole('button',{name:'重试',exact:true}).click();await waitText(p,'已完成基线');emptyRead=true;await p.getByRole('button',{name:'刷新',exact:true}).click();await waitText(p,'暂无训练任务');emptyRead=false;await p.getByRole('button',{name:'刷新',exact:true}).click();await waitText(p,'已完成基线');await p.screenshot({path:path.join(output,'training-jobs.png')});
 await p.getByRole('button',{name:'详情'}).first().click();await p.locator('.log-box').getByText(/stdout/).waitFor({timeout:10000}).catch(()=>{});await p.locator('.log-box').waitFor();
 await p.waitForFunction(()=>document.querySelector('.log-box').textContent.includes('stdout 真实夹具日志'));
 assert.equal(await p.locator('script:not([src])').count(),0);assert.ok(!(await p.locator('body').innerText()).includes('NEVER_RENDER_FIXTURE_SECRET'));
 assert.equal(await p.getByRole('button',{name:/stdout|stderr|暂停刷新|继续刷新|立即刷新/}).count(),0);assert.match(await p.locator('.log-box').innerText(),/stderr 真实夹具日志/);await p.screenshot({path:path.join(output,'training-log.png')});
 await p.getByRole('button',{name:'新建训练',exact:true}).click();await p.getByLabel('实验',{exact:true}).selectOption(ids.exp);await p.getByLabel('运行环境',{exact:true}).selectOption(ids.env);await p.getByLabel('环境版本',{exact:true}).selectOption(ids.version);
 await p.getByLabel('数据集（可选）').selectOption(ids.dataset);await p.getByLabel('数据版本',{exact:true}).selectOption(ids.revision);await p.getByRole('button',{name:'+ 添加数据集版本'}).click();await p.getByLabel('任务名称').fill('浏览器提交夹具');await p.getByRole('cell',{name:'Tesla P4'}).waitFor();await p.locator('.resources').screenshot({path:path.join(output,'auto.png')});await p.setViewportSize({width:430,height:850});assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await p.setViewportSize({width:1250,height:900});await p.screenshot({path:path.join(output,'training-auto.png'),fullPage:true});
 await p.getByLabel('GPU 数量').selectOption('2');await p.getByLabel('最低显存 GiB（可选）').fill('8');await p.getByLabel('运行命令').fill('python train.py\n--epochs 10');
 await p.getByRole('button',{name:'CPU',exact:true}).click();assert.equal(await p.getByLabel('GPU 数量').isVisible(),false);
 await p.getByRole('button',{name:'GPU',exact:true}).click();await p.getByLabel('GPU 型号').selectOption('A100');
 await p.getByLabel('CPU 型号').selectOption('EPYC');await p.getByLabel('vCPU').fill('2');await p.getByLabel('内存',{exact:true}).fill('4');
 await p.getByRole('switch',{name:'指定节点'}).check();await p.getByRole('checkbox',{name:/节点0/}).check();await p.getByRole('checkbox',{name:/节点1/}).check();
 await p.getByLabel('环境版本',{exact:true}).selectOption(ids.env);await waitText(p,'多节点任务需要 Docker 运行环境。');assert.ok(await p.getByRole('button',{name:'检查并提交 →'}).isDisabled());
 await p.getByLabel('环境版本',{exact:true}).selectOption(ids.version);
 await p.getByLabel('节点0 的 GPU 卡数').selectOption('2');await p.getByRole('button',{name:'3 天'}).click();
 await p.locator('.resources').screenshot({path:path.join(output,'manual.png')});await p.screenshot({path:path.join(output,'training-submit.png'),fullPage:true});await p.getByRole('button',{name:'检查并提交 →'}).click();await p.getByRole('dialog').waitFor();await p.screenshot({path:path.join(output,'training-review.png')});
 await p.getByRole('button',{name:'返回修改'}).click();assert.equal(calls.filter(c=>c.action==='submit').length,0);await p.getByRole('button',{name:'检查并提交 →'}).click();await p.getByRole('button',{name:'确认提交'}).click();await p.getByRole('button',{name:'恢复原提交'}).waitFor();assert.ok(await p.getByRole('button',{name:'检查并提交 →'}).isDisabled());await p.getByRole('button',{name:'恢复原提交'}).click();await waitText(p,'训练已提交成功。');
 assert.equal(calls.filter(c=>c.action==='submit').length,1);assert.equal(calls.filter(c=>c.action==='resumeSubmission').length,1);assert.equal(calls.filter(c=>c.action==='status').length,1);assert.deepEqual(errors,[]);assert.deepEqual(s.errors,[]);
 await p.setViewportSize({width:430,height:850});await p.screenshot({path:path.join(output,'training-narrow.png')});assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
 await p.emulateMedia({colorScheme:'light'});await p.getByRole('button',{name:'训练任务',exact:true}).click();await waitText(p,'已完成基线');await p.screenshot({path:path.join(output,'training-light-narrow.png')});assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));controller.dispose();await browser.close();server.close();console.log('PASS: native webview host typed requests, sidebar, project search, safe text logs, detail projection, form dependency choices, review cancel and one exact submission with status.'); 
})().catch(async e=>{console.error(e);await browser?.close();server?.close();process.exit(1);});
