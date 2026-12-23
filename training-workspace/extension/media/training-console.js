/* This file runs in an isolated VS Code webview. No network access, HTML interpolation or credentials. */
(() => {
  'use strict';
  const vscode = acquireVsCodeApi();
  const el = (tag, cls, str) => { const n=document.createElement(tag); if(cls)n.className=cls; if(str!==undefined)n.textContent=String(str);return n; };
  const zh=document.documentElement.lang.startsWith('zh');
  const t=(cn,en)=>zh?cn:en;
  const app=document.querySelector('#app'), mode=document.body.dataset.mode;
  const pending=new Map();let serial=0,life=0, logTimer=0, statusTimer=0, logRunning=false;
  const stored=vscode.getState()||{};
  const state={view:stored.view||document.body.dataset.view||'jobs',job:stored.job||null, operation:stored.operation||null};
  if(document.body.dataset.job) state.job={id:document.body.dataset.job,label:'',state:''};
  function persist(){vscode.setState({view:state.view,job:state.job,operation:state.operation});}
  function rpc(action,payload={}){return new Promise((resolve,reject)=>{const id=++serial; const timeout=setTimeout(()=>{pending.delete(id);reject(new Error('timeout'));}, action==='submit'?3600000:30000);
    pending.set(id,{resolve,reject,timeout});vscode.postMessage({id,action,payload});});}
  window.addEventListener('message',({data})=>{
    if(!data||typeof data!=='object')return;
    if(data.type==='response'&&pending.has(data.id)){const p=pending.get(data.id);pending.delete(data.id);clearTimeout(p.timeout);data.ok?p.resolve(data.result):p.reject(new Error(data.error));}
    if(data.type==='navigate'&&mode==='console'){if(data.jobId)openDetail({id:data.jobId,label:'',state:''});else navigate(data.view==='submit'?'submit':'jobs');}
  });
  const button=(label,fn,cls='',attrs={})=>{const b=el('button',cls,label);b.type='button';for(const [k,v] of Object.entries(attrs))b.setAttribute(k,String(v));b.addEventListener('click',fn);return b;};
  const placeholder=(headline,body)=>{const p=el('div','placeholder');p.append(el('strong','',headline),el('div','',body));return p;};
  const labelState=s=>({queued:t('排队中','Queued'),pending:t('待处理','Pending'),running:t('运行中','Running'),starting:t('启动中','Starting'),completed:t('已完成','Completed'),succeeded:t('成功','Succeeded'),failed:t('失败','Failed'),cancelled:t('已取消','Cancelled'),canceled:t('已取消','Canceled'),stopped:t('已停止','Stopped'),paused:t('暂停','Paused'),waiting_approval:t('等待审批','Approval needed'),pending_approval:t('等待审批','Approval needed'),pending_approval_unavailable:t('审批服务不可用','Approval unavailable'),blocked_no_runner:t('无可用执行节点','No available runner'),allocating:t('分配资源中','Allocating resources'),preempted:t('已抢占','Preempted'),submitted:t('已提交','Submitted'),scheduled:t('已调度','Scheduled'),dispatching:t('派发中','Dispatching'),preparing:t('准备中','Preparing'),retrying:t('重试中','Retrying')}[s]||s||t('未知','Unknown'));
  const classify=s=>['completed','succeeded'].includes(s)?'good':['failed','cancelled','canceled','stopped','preempted'].includes(s)?'bad':['running','starting','allocating','dispatching','scheduled'].includes(s)?'running':'waiting';
  const active=s=>!['completed','succeeded','failed','cancelled','canceled','stopped','preempted'].includes(s);
  const badge=s=>el('span','badge '+classify(s),labelState(s));
  const errText=e=>e?.message==='busy'?t('已有操作正在处理，请稍后重试。','An operation is already in progress. Try again shortly.'):e?.message==='invalid_request'?t('输入无效，请检查后重试。','Invalid input. Please review and retry.'):t('暂时无法连接训练服务，权限或会话可能已失效。','Training service is unavailable. Permissions or the workspace session may have expired.');
  function notice(n,txt,retry,error=false){const box=el('div','notice'+(error?' error':''));box.setAttribute('role',error?'alert':'status');box.append(el('div','',txt));if(retry)box.append(button(t('重试','Retry'),retry,'secondary'));n.replaceChildren(box);}
  const read=(kind,page=1,id)=>rpc('read',{kind,page,...(id?{id}:{})});
  function cleanup(){life++;clearTimeout(logTimer);clearTimeout(statusTimer);logTimer=statusTimer=0;logRunning=false;}
  function navigate(view){cleanup();state.view=view;state.job=null;persist();view==='submit'?formPage():jobsPage();}
  function header(view){const wrap=el('div','wrap'), mast=el('header','mast'), left=el('div');
    left.append(el('div','brand','TENON / TRAINING'),el('h1','',t('训练控制台','Training console')),el('p','muted',t('提交当前工作区代码 · 跟踪项目训练与日志','Submit workspace code, track project training and logs.')));
    mast.append(left,button(t('在面板管理项目 ↗','Open project in Panel ↗'),()=>rpc('openProject').catch(()=>{}),'secondary'));wrap.append(mast);
    const tabs=el('nav','tabs');tabs.setAttribute('aria-label',t('训练视图','Training views'));
    for(const [key,name] of [['jobs',t('训练任务','Training jobs')],['submit',t('新建训练','New training')]])tabs.append(button(name,()=>navigate(key),'',{'aria-current':view===key?'true':'false'}));wrap.append(tabs);app.replaceChildren(wrap);return wrap;
  }
  function sidebar(){const n=el('div','sidebar');n.append(el('div','brand','TENON'),el('h1','',t('训练工作区','Training workspace')),el('p','muted',t('在编辑器内提交、查看和跟踪训练任务。','Submit and monitor training without leaving the editor.')),
    button(t('+ 新建训练','+ New training'),()=>rpc('openConsole',{view:'submit'}).catch(()=>{}),'sidebar-main'),
    button(t('训练任务与日志','Jobs & live logs'),()=>rpc('openConsole',{view:'jobs'}).catch(()=>{}),'secondary'),el('hr'));
    const head=el('div','recent-head'), list=el('div');head.append(el('h3','',t('最近项目任务','Recent project jobs')),button('↻',load,'link',{'aria-label':t('刷新','Refresh')}));n.append(head,list);
    const foot=el('div','footer');foot.append(button(t('工作区控制中心 ↗','Workspace controls ↗'),()=>rpc('openDashboard').catch(()=>{}),'link'));n.append(foot);app.replaceChildren(n);
    async function load(){notice(list,t('正在加载任务…','Loading jobs…'));try{const data=await read('project_jobs');list.replaceChildren();
      for(const item of data.items.slice(0,5)){const row=el('div','job-small');row.append(button(item.label,()=>rpc('openConsole',{view:'jobs',jobId:item.id}).catch(()=>{}),'job-name'),badge(item.state));list.append(row);}
      if(!data.items.length)list.append(placeholder(t('暂无训练','No jobs'),t('提交第一个训练任务，即可在这里查看。','Submit your first training job to see it here.')));
      if(data.items.length)list.append(button(t('查看全部 →','View all →'),()=>rpc('openConsole',{view:'jobs'}).catch(()=>{}),'link'));
    }catch(e){notice(list,errText(e),load,true);}}
    void load();
  }
  function jobsPage(){const epoch=life, wrap=header('jobs');const cards=el('div','cards');wrap.append(cards);
    const controls=el('div','filters'),search=el('input');search.type='search';search.placeholder=t('搜索任务名称或编号…','Search by name or job ID…');search.setAttribute('aria-label',search.placeholder);
    const scope=el('select');scope.setAttribute('aria-label',t('任务范围','Job scope'));for(const [v,n] of [['project_jobs',t('整个项目','Entire project')],['jobs',t('当前工作区','This workspace')]]){const o=el('option','',n);o.value=v;scope.append(o);}
    const filter=el('select');filter.setAttribute('aria-label',t('状态筛选','Filter status'));for(const [v,n] of [['all',t('全部状态','All states')],['active',t('进行中','Active')],['completed',t('已完成','Completed')],['failed',t('失败','Failed')],['cancelled',t('已取消','Cancelled')],['pending_approval',t('等待审批','Approval needed')],['blocked_no_runner',t('无可用执行节点','No available runner')],['preempted',t('已抢占','Preempted')]]){const o=el('option','',n);o.value=v;filter.append(o);}
    const refresh=button(t('刷新','Refresh'),()=>load(true),'secondary');controls.append(search,scope,filter,refresh);wrap.append(controls);
    const list=el('div','list'), summary=el('div','pagination'), error=el('div');wrap.append(error,list,summary);let items=[],page=0,more=false,busy=false,request=0,loadError=false;
    const render=()=>{cards.replaceChildren();for(const [n,v] of [[t('已加载任务','Loaded jobs'),items.length],[t('进行中','Active'),items.filter(j=>active(j.state)).length],[t('已完成','Completed'),items.filter(j=>['completed','succeeded'].includes(j.state)).length]]){const c=el('div','metric');c.append(el('span','muted',n),el('strong','',v));cards.append(c);}
      const q=search.value.trim().toLowerCase(),f=filter.value;const rows=items.filter(j=> (!q||j.label.toLowerCase().includes(q)||j.id.toLowerCase().includes(q))&&(f==='all'||(f==='active'?active(j.state):f==='completed'?['completed','succeeded'].includes(j.state):j.state===f)));
      list.replaceChildren();if(!rows.length){list.append(placeholder(busy?t('正在加载…','Loading…'):loadError?t('加载失败','Unable to load'):items.length?t('没有匹配任务','No matching jobs'):t('暂无训练任务','No training jobs'),items.length?t('尝试其他关键词或加载更多。','Try another search or load more.'):t('新建训练后可查看状态及实时日志。','Create training to see its status and live logs.')));}
      else{const h=el('div','list-header');h.append(el('span','',t('任务','Job')),el('span','',t('状态','Status')),el('span','',t('操作','Actions')));list.append(h);for(const job of rows){const r=el('div','job-row'),left=el('div');left.append(button(job.label,()=>openDetail(job),'job-name'),el('div','muted job-id',job.id));const a=el('div','actions');a.append(button(t('详情 / 日志','Details / logs'),()=>openDetail(job),'secondary'));r.append(left,badge(job.state),a);list.append(r);}}
      summary.replaceChildren(el('span','muted',t(`显示 ${rows.length} / 已加载 ${items.length}`,`Showing ${rows.length} / ${items.length} loaded`) + (more?t(' · 还有更多记录',' · More available'):'')));
      if(more){const b=button(t('加载更多','Load more'),()=>load(false),'secondary');b.disabled=busy;summary.append(b);}refresh.disabled=busy;
    };
    async function load(reset){if(busy&&!reset)return;const gen=++request;busy=true;loadError=false;error.replaceChildren();if(reset){items=[];page=0;more=false;}render();try{const data=await read(scope.value,page+1);if(epoch!==life||gen!==request)return;const seen=new Set(items.map(i=>i.id));items.push(...data.items.filter(i=>!seen.has(i.id)));page++;more=data.more;}catch(e){if(epoch!==life||gen!==request)return;loadError=true;notice(error,errText(e),()=>load(reset),true);}finally{if(epoch===life&&gen===request){busy=false;render();}}}
    search.addEventListener('input',render);filter.addEventListener('change',render);scope.addEventListener('change',()=>load(true));void load(true);
  }
  function openDetail(job){cleanup();state.job=job;state.view='jobs';persist();const epoch=life,wrap=header('jobs');wrap.append(button(t('← 返回任务列表','← Back to jobs'),()=>navigate('jobs'),'link back'));
    const detail=el('div','detail'), heading=el('div','detail-head'), title=el('div'),name=el('h2','',job.label||t('训练任务','Training job')),status=badge(job.state);
    title.append(name,el('p','muted',job.id));heading.append(title,status);detail.append(heading);const facts=el('div','facts');detail.append(facts);wrap.append(detail);
    const refreshDetail=button(t('在面板查看完整详情 ↗','Open full details in Panel ↗'),()=>rpc('openJob',{id:job.id}).catch(e=>notice(info,errText(e),null,true)),'secondary');heading.append(refreshDetail);
    const info=el('div');wrap.append(info);
    function fact(k,v){const f=el('div','fact');f.append(el('span','',k),el('strong','',v===null||v===undefined||v===''?'—':v));return f;}
    const date=v=>v?new Date(v).toLocaleString():null;
    async function loadDetail(){try{const d=await read('job_detail',1,job.id);if(epoch!==life)return;name.textContent=d.name;status.className='badge '+classify(d.state);status.textContent=labelState(d.state);
      facts.replaceChildren(fact(t('入口命令','Entrypoint'),d.entrypoint),fact(t('算力资源','Compute'),d.compute?d.compute+(d.gpu_count?' × '+d.gpu_count:''):null),fact(t('优先级','Priority'),d.priority),fact(t('提交时间','Submitted'),date(d.submitted_at)),fact(t('开始时间','Started'),date(d.started_at)),fact(t('完成时间','Finished'),date(d.finished_at)),fact(t('退出码','Exit code'),d.exit_code));
    }catch{if(epoch===life)facts.replaceChildren(fact(t('任务编号','Job ID'),job.id),fact(t('当前状态','Status'),labelState(job.state)));}}
    const logHead=el('div','log-head'),left=el('div','row'),right=el('div','log-controls');left.append(el('h2','',t('实时日志','Live logs')));
    let stream='stdout',follow=true,paused=false,delay=3000,previous='',generation=0,inflight=false;
    const out=button('stdout',()=>switchStream('stdout'),'secondary',{'aria-pressed':true}),err=button('stderr',()=>switchStream('stderr'),'secondary',{'aria-pressed':false});left.append(out,err);
    const checkbox=el('input');checkbox.type='checkbox';checkbox.checked=true;const lab=el('label','check');lab.append(checkbox,el('span','',t('跟随末尾','Follow tail')));checkbox.addEventListener('change',()=>{follow=checkbox.checked;if(follow)log.scrollTop=log.scrollHeight;});
    const pause=button(t('暂停刷新','Pause updates'),()=>{paused=!paused;pause.textContent=paused?t('继续刷新','Resume updates'):t('暂停刷新','Pause updates');clearTimeout(logTimer);if(!paused)schedule(0);else stat.textContent=t('已暂停自动刷新（任务仍继续运行）','Updates paused (training keeps running).');},'secondary');
    right.append(lab,pause,button(t('立即刷新','Refresh now'),()=>{clearTimeout(logTimer);void poll(true);},'secondary'));logHead.append(left,right);wrap.append(logHead);
    const log=el('pre','log-box',t('正在加载日志…','Loading logs…'));log.tabIndex=0;log.setAttribute('aria-label',t('实时训练日志','Live training log'));const stat=el('p','log-status');stat.setAttribute('role','status');wrap.append(log,stat);
    const schedule=(ms)=>{clearTimeout(logTimer);if(!paused&&epoch===life)logTimer=setTimeout(()=>{void poll(false);},ms);};
    function switchStream(s){if(stream===s)return;stream=s;generation++;previous='';delay=3000;out.setAttribute('aria-pressed',String(s==='stdout'));err.setAttribute('aria-pressed',String(s==='stderr'));log.textContent=t('正在加载日志…','Loading logs…');clearTimeout(logTimer);schedule(0);}
    log.addEventListener('scroll',()=>{if(log.scrollTop+log.clientHeight<log.scrollHeight-28){follow=false;checkbox.checked=false;}});
    async function poll(force){if(epoch!==life||inflight||(!force&&(paused||document.hidden))){if(document.hidden)schedule(10000);return;}const gen=generation;inflight=true;logRunning=true;try{const d=await read(stream,1,job.id);if(epoch!==life||gen!==generation)return;const changed=d.text!==previous;previous=d.text;const priorScroll=log.scrollTop;log.textContent=d.text||t('暂无该输出流的日志。','No logs in this stream yet.');if(follow)log.scrollTop=log.scrollHeight;else log.scrollTop=priorScroll;
      status.className='badge '+classify(d.state);status.textContent=labelState(d.state);stat.textContent=t('最近更新：','Updated: ')+new Date().toLocaleTimeString()+t(' · 显示最近至多 16,000 个字符',' · Showing the latest 16,000 characters');
      if(d.terminal){paused=true;pause.textContent=t('继续刷新','Resume updates');stat.textContent+=' · '+t('任务已结束','Job finished');void loadDetail();return;}delay=changed?3000:Math.min(30000,delay*2);
    }catch(e){if(epoch===life&&gen===generation){stat.textContent=errText(e)+t(' 自动重试中。',' Retrying automatically.');delay=Math.min(30000,delay*2);}}
    finally{inflight=false;logRunning=false;if(epoch===life&&!paused)schedule(gen!==generation?0:delay);}}
    document.addEventListener('visibilitychange',()=>{if(epoch===life&&!document.hidden&&!paused)schedule(0);},{once:true});void loadDetail();void poll(true);
  }
  function formPage(){const epoch=life,wrap=header('submit'), feedback=el('div');wrap.append(feedback);
    const form=el('form');form.noValidate=false;wrap.append(form);
    function section(no,title,desc){const box=el('section','fieldset');const h=el('h2');h.append(el('span','num',no),el('span','',title));box.append(h,el('p','muted',desc));const g=el('div','form-grid');box.append(g);form.append(box);return g;}
    function field(grid,label,control,help='',wide=false){const w=el('div','field'+(wide?' wide':''));const id='field-'+(++serial);control.id=id;const l=el('label','',label);l.htmlFor=id;w.append(l,control);if(help)w.append(el('small','',help));grid.append(w);return w;}
    const makeSelect=()=>el('select');const makeInput=(type,value,min,max)=>{const n=el('input');n.type=type;n.value=String(value);if(min!==undefined)n.min=String(min);if(max!==undefined)n.max=String(max);return n;};
    const a=section('1',t('训练目标','Training goal'),t('选择训练项目下的实验，并为任务命名。','Choose an experiment in this project and name the job.'));
    const exp=makeSelect(),name=makeInput('text','');name.maxLength=200;name.required=true;exp.required=true;
    const expField=field(a,t('实验','Experiment'),exp),nameField=field(a,t('任务名称','Job name'),name);
    const b=section('2',t('环境与数据','Environment & data'),t('选择可用环境版本和可选的数据集版本。','Choose an environment version and optional dataset revisions.'));
    const env=makeSelect(),version=makeSelect(),ds=makeSelect(),revision=makeSelect();env.required=true;version.required=true;
    const envField=field(b,t('运行环境','Environment'),env),verField=field(b,t('环境版本','Environment version'),version),dsField=field(b,t('数据集（可选）','Dataset (optional)'),ds),revField=field(b,t('数据版本','Dataset version'),revision);
    const selected=el('div','selected wide');const add=button(t('+ 添加数据集版本','+ Add dataset revision'),()=>{if(!revision.value||!ds.value)return;if(dataSelections.size>=64)return;dataSelections.set(revision.value,ds.selectedOptions[0].textContent+' · '+revision.selectedOptions[0].textContent);renderSelections();},'secondary');revField.append(add);b.append(selected);const dataSelections=new Map();
    function renderSelections(){selected.replaceChildren();for(const [id,label]of dataSelections){const p=el('div','pill');p.append(el('span','',label),button('×',()=>{dataSelections.delete(id);renderSelections();},'secondary',{'aria-label':t('移除 ','Remove ')+label}));selected.append(p);}}
    const c=section('3',t('执行参数','Execution & compute'),t('配置 CPU/GPU、最大运行时长和启动参数。后端会检查项目额度。','Configure CPU/GPU, maximum runtime and launch arguments. Project quota is checked by the backend.'));
    const compute=makeSelect();for(const [v,n]of [['cpu','CPU'],['gpu','GPU']]){const o=el('option','',n);o.value=v;compute.append(o);}compute.value='gpu';
    const count=makeInput('number',1,1,128),memory=makeInput('number',0,0,4096),runtime=makeInput('number',0,0,604800),priority=makeInput('number',0,0,100);
    const entry=makeInput('text','train.py');entry.required=true;entry.maxLength=1024;const args=el('textarea');args.placeholder=t('每行一个参数，例如：\n--epochs\n10','One argument per line, e.g.\n--epochs\n10');args.maxLength=32768;
    field(c,t('算力类型','Compute'),compute);const countF=field(c,t('GPU 数量','GPU count'),count),memF=field(c,t('单卡最小显存（GB）','Minimum memory per GPU (GB)'),memory,t('0 为不限制','0 means no minimum'));field(c,t('最大运行时长（秒）','Max runtime (seconds)'),runtime,t('0 使用系统默认值','0 uses system default'));field(c,t('优先级','Priority'),priority);field(c,t('启动命令/脚本','Entrypoint'),entry,t('使用项目相对路径，例如 train.py','Use a project-relative path, e.g. train.py'),true);field(c,t('训练参数','Arguments'),args,t('每行一个参数；空行忽略。不会由界面解释为 shell 命令。','One argument per line; blank lines ignored. The UI does not interpret shell commands.'),true);
    function computeChanged(){countF.hidden=memF.hidden=compute.value==='cpu';count.disabled=memory.disabled=compute.value==='cpu';}compute.addEventListener('change',computeChanged);computeChanged();
    const footer=el('div','form-footer'),submit=button(t('检查并提交 →','Review & submit →'),()=>{if(form.reportValidity())review();});submit.disabled=true;footer.append(el('p','muted',t('提交将保存编辑器文件；若代码未推送，将生成当前代码快照。','Submission saves editor files and creates a code snapshot when changes are not pushed.')),submit);form.append(footer);
    const loaders=new Map();
    function resetSelect(select,title){select.replaceChildren();const o=el('option','',title);o.value='';select.append(o);select.disabled=true;}
    let submissionCheck=true;function updateReady(){submit.disabled=submissionCheck||!!state.operation||!exp.value||!env.value||!version.value;}
    function catalog(select,field,kind,parent){const previous=loaders.get(select);if(previous)previous.cancelled=true;const loader={page:0,more:false,cancelled:false};loaders.set(select,loader);resetSelect(select,t('正在加载…','Loading…'));
      field.querySelectorAll('.catalog-msg,.catalog-more').forEach(x=>x.remove());const msg=el('div','catalog-msg muted');const more=button(t('加载更多选项','Load more options'),()=>load(),'link catalog-more');more.hidden=true;field.append(msg,more);
      async function load(){if(loader.cancelled||epoch!==life)return;more.disabled=true;msg.textContent=t('正在加载…','Loading…');try{const result=await read(kind,loader.page+1,parent);if(loader.cancelled||epoch!==life)return;
        if(!loader.page){resetSelect(select,result.items.length?t('请选择','Select…'):t('暂无可用记录','No records'));select.disabled=!result.items.length;}
        for(const item of result.items){const o=el('option','',item.label);o.value=item.id;select.append(o);}loader.page++;loader.more=result.more;more.hidden=!result.more;msg.textContent='';more.textContent=t('加载更多选项','Load more options');
      }catch(e){if(!loader.cancelled&&epoch===life){msg.textContent=errText(e);more.hidden=false;more.textContent=t('重试加载','Retry loading');}}
      finally{more.disabled=false;updateReady();}}
      void load();return loader;
    }
    resetSelect(version,t('先选择运行环境','Select environment first'));resetSelect(revision,t('先选择数据集','Select dataset first'));add.disabled=true;
    exp.addEventListener('change',()=>{if(!name.value||name.dataset.auto==='true'){name.value=exp.selectedOptions[0]?.value?exp.selectedOptions[0].textContent:'';name.dataset.auto='true';}updateReady();});name.addEventListener('input',()=>name.dataset.auto='false');
    env.addEventListener('change',()=>{if(env.value)catalog(version,verField,'versions',env.value);else {const old=loaders.get(version);if(old)old.cancelled=true;resetSelect(version,t('先选择运行环境','Select environment first'));}updateReady();});version.addEventListener('change',updateReady);
    ds.addEventListener('change',()=>{add.disabled=true;if(ds.value)catalog(revision,revField,'revisions',ds.value);else {const old=loaders.get(revision);if(old)old.cancelled=true;resetSelect(revision,t('先选择数据集','Select dataset first'));}});revision.addEventListener('change',()=>{add.disabled=!revision.value;});
    void catalog(exp,expField,'experiments');void catalog(env,envField,'environments');void catalog(ds,dsField,'datasets');
    form.addEventListener('submit',e=>{e.preventDefault();if(form.reportValidity())review();});
    function options(){return {experiment_id:exp.value,name:name.value.trim(),priority:Number(priority.value),config:{env_preset_version_id:version.value,dataset_version_ids:[...dataSelections.keys()],entrypoint:entry.value.trim(),args:args.value.split(/\r?\n/).filter(x=>x.trim().length),gpu_request:compute.value==='cpu'?{kind:'cpu',vendor:'cpu',count:1,min_memory_gb:0}:{kind:'gpu',count:Number(count.value),min_memory_gb:Number(memory.value)},max_runtime_seconds:Number(runtime.value)}};}
    function review(){if(state.operation||!form.reportValidity())return;if(!name.value.trim()||!entry.value.trim()){notice(feedback,t('任务名称和启动命令不能为空。','Job name and entrypoint cannot be blank.'),null,true);return;}const value=options(), dialog=el('dialog','review'),h=el('h2','',t('确认训练任务','Review training submission')),dl=el('dl');dialog.append(h,el('p','muted',t('确认后将保存文件，并由 Tenon 处理代码快照和训练调度。','Confirm to save files and let Tenon handle the code snapshot and training scheduling.')));
      for(const [k,v] of [[t('名称','Name'),value.name],[t('实验','Experiment'),exp.selectedOptions[0].textContent],[t('环境','Environment'),env.selectedOptions[0].textContent+' · '+version.selectedOptions[0].textContent],[t('训练数据','Datasets'),[...dataSelections.values()].join('\n')||t('不使用','None')],[t('算力','Compute'),compute.value.toUpperCase()+(compute.value==='gpu'?' × '+count.value:'')],[t('启动命令','Entrypoint'),value.config.entrypoint],[t('参数','Arguments'),value.config.args.join('\n')||'—']])dl.append(el('dt','',k),el('dd','',v));
      dialog.append(dl);const controls=el('div','actions');controls.append(button(t('返回修改','Back to editing'),()=>dialog.close(),'secondary'),button(t('确认提交','Confirm submission'),()=>{dialog.close();void send(value);}));dialog.append(controls);form.append(dialog);dialog.addEventListener('close',()=>dialog.remove(),{once:true});dialog.showModal();}
    async function send(value){submit.disabled=true;for(const control of form.querySelectorAll('input,select,textarea,button'))control.disabled=true;notice(feedback,t('正在保存文件并提交训练。生成代码快照可能需要一些时间，请勿重复提交。','Saving files and submitting training. Snapshot creation may take time; do not submit twice.'));
      try{const result=await rpc('submit',value);state.operation=result.operation_id;persist();if(epoch===life)void track();}
      catch(e){if(epoch!==life)return;notice(feedback,errText(e)+t(' 若请求已发出，请先检查任务列表或面板操作记录，再决定是否重试。',' If the request was sent, check the jobs list or Panel operation history before attempting another submission.'),null,true);submit.disabled=true;feedback.append(button(t('返回任务列表','Back to jobs'),()=>navigate('jobs'),'secondary'));}
    }
    async function track(){const id=state.operation;if(!id)return;notice(feedback,t('训练提交已受理，正在确认调度…','Training accepted. Awaiting scheduling…')+' '+id);
      try{const d=await rpc('status',{id});if(epoch!==life)return;if(d.state==='succeeded'&&d.job_id){state.operation=null;persist();notice(feedback,t('训练已提交成功。','Training submitted successfully.'));feedback.append(button(t('查看新任务与日志 →','View the new job and logs →'),()=>openDetail({id:d.job_id,label:name.value,state:'queued'}),'secondary'));return;}if(['failed','cancelled'].includes(d.state)){state.operation=null;persist();notice(feedback,t('训练提交未成功，请查看面板操作记录，再重新提交。','Submission did not succeed. Review Panel operation history and submit again.'),null,true);feedback.append(button(t('重新填写','Start a new submission'),()=>navigate('submit'),'secondary'));return;}statusTimer=setTimeout(()=>void track(),4000);}
      catch(e){if(epoch===life){notice(feedback,t('提交已受理，暂时无法取得状态。请勿重复提交。','Submission was accepted, but its status is temporarily unavailable. Do not submit again.'),()=>void track(),true);feedback.append(button(t('查看任务列表','View jobs'),()=>navigate('jobs'),'secondary'));}}}
    function checkSubmission(){return rpc('currentSubmission').then(result=>{if(epoch!==life)return;submissionCheck=!!result.posting;if(result.operation_id){state.operation=result.operation_id;persist();}else if(!result.posting){state.operation=null;persist();}if(state.operation)void track();else if(result.posting){notice(feedback,t('已有训练提交在进行中，请勿重复提交。','A submission is in progress. Do not submit again.'),null);statusTimer=setTimeout(()=>{if(epoch===life)void checkSubmission();},4000);}updateReady();}).catch(()=>{if(epoch===life){submissionCheck=false;updateReady();}});
    }
    void checkSubmission();
  }
  if(mode==='sidebar')sidebar();else if(state.job)openDetail(state.job);else navigate(state.view==='submit'?'submit':'jobs');
})();
