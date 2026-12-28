/* This file runs in an isolated VS Code webview. No network access, HTML interpolation or credentials. */
(() => {
  'use strict';
  const vscode = acquireVsCodeApi();
  const el = (tag, cls, str) => { const n=document.createElement(tag); if(cls)n.className=cls; if(str!==undefined)n.textContent=String(str);return n; };
  const zh=document.documentElement.lang.startsWith('zh');
  const t=(cn,en)=>zh?cn:en;
  const app=document.querySelector('#app'), mode=document.body.dataset.mode;
  const pending=new Map(),streams=new Map(),cleanups=[];let serial=0,life=0,statusTimer=0;
  const stored=vscode.getState()||{};
  const state={view:stored.view||document.body.dataset.view||'jobs',job:stored.job||null, operation:stored.operation||null};
  if(document.body.dataset.job) state.job={id:document.body.dataset.job,label:'',state:''};
  function persist(){vscode.setState({view:state.view,job:state.job,operation:state.operation});}
  function rpc(action,payload={}){return new Promise((resolve,reject)=>{const id=++serial; const timeout=setTimeout(()=>{pending.delete(id);reject(new Error('timeout'));}, action==='submit'?3600000:action==='resumeSubmission'?45000:30000);
    pending.set(id,{resolve,reject,timeout});vscode.postMessage({id,action,payload});});}
  window.addEventListener('message',({data})=>{
    if(!data||typeof data!=='object')return;
    if(data.type==='response'&&pending.has(data.id)){const p=pending.get(data.id);pending.delete(data.id);clearTimeout(p.timeout);data.ok?p.resolve(data.result):p.reject(new Error(data.error));}
    if(data.type==='trainingStream'){const sub=streams.get(data.kind);if(sub&&sub.id===data.jobId)sub.consume(data.message);}
    if(data.type==='navigate'&&mode==='console'){if(data.jobId)openDetail({id:data.jobId,label:'',state:''});else navigate(data.view==='submit'?'submit':'jobs');}
  });
  const button=(label,fn,cls='',attrs={})=>{const b=el('button',cls,label);b.type='button';for(const [k,v] of Object.entries(attrs))b.setAttribute(k,String(v));b.addEventListener('click',fn);return b;};
  const placeholder=(headline,body)=>{const p=el('div','placeholder');p.append(el('strong','',headline),el('div','',body));return p;};
  const labelState=s=>({queued:t('排队中','Queued'),pending:t('待处理','Pending'),running:t('运行中','Running'),starting:t('启动中','Starting'),completed:t('已完成','Completed'),succeeded:t('成功','Succeeded'),failed:t('失败','Failed'),cancelled:t('已取消','Cancelled'),canceled:t('已取消','Canceled'),stopped:t('已停止','Stopped'),paused:t('暂停','Paused'),waiting_approval:t('等待审批','Approval needed'),pending_approval:t('等待审批','Approval needed'),pending_approval_unavailable:t('审批服务不可用','Approval unavailable'),blocked_no_runner:t('无可用执行节点','No available runner'),allocating:t('分配资源中','Allocating resources'),preempted:t('已抢占','Preempted'),submitted:t('已提交','Submitted'),scheduled:t('已调度','Scheduled'),dispatching:t('派发中','Dispatching'),preparing:t('准备中','Preparing'),retrying:t('重试中','Retrying')}[s]||s||t('未知','Unknown'));
  const classify=s=>['completed','succeeded'].includes(s)?'good':['failed','cancelled','canceled','stopped','preempted'].includes(s)?'bad':['running','starting','allocating','dispatching','scheduled'].includes(s)?'running':'waiting';
  const active=s=>!['completed','succeeded','failed','cancelled','canceled','stopped','preempted'].includes(s);
  const badge=s=>el('span','badge '+classify(s),labelState(s));
  const errText=e=>{
    switch(e?.message){
      case 'busy':return t('已有操作正在处理，请稍后重试。','An operation is already in progress. Try again shortly.');
      case 'invalid_request':return t('输入无效，请检查后重试。','Invalid input. Please review and retry.');
      case 'rate_limited':return t('请求过于频繁，请约一分钟后重试。','Too many requests. Try again in about a minute.');
      case 'session_stale':return t('工作区会话已变化，请重新打开训练控制台。','The workspace session has changed. Reopen the training console.');
      default:return t('暂时无法连接训练服务，请稍后重试。','Training service is unavailable. Try again shortly.');
    }
  };
  function notice(n,txt,retry,error=false){const box=el('div','notice'+(error?' error':''));box.setAttribute('role',error?'alert':'status');box.append(el('div','',txt));if(retry)box.append(button(t('重试','Retry'),retry,'secondary'));n.replaceChildren(box);}
  const reads=new Map();
  function read(kind,page=1,id,after_seq,offset){
    const key=JSON.stringify([kind,page,id||null,after_seq,offset]);
    if(!reads.has(key))reads.set(key,rpc('read',{kind,page,...(id?{id}:{}),...(kind==='log_history'?{after_seq,offset}:{})}).finally(()=>reads.delete(key)));
    return reads.get(key);
  }
  function watchStream(kind,id,consume){
    const payload={kind,...(id?{id}:{})};
    const sub={id,consume,payload};streams.set(kind,sub);
    if(!document.hidden)rpc('subscribe',payload).catch(()=>{if(streams.get(kind)===sub)consume({status:'denied'});});
  }
  function stopStream(kind){const sub=streams.get(kind);if(sub){streams.delete(kind);rpc('unsubscribe',sub.payload).catch(()=>{});}}
  function cleanup(){life++;clearTimeout(statusTimer);statusTimer=0;for(const kind of [...streams.keys()])stopStream(kind);while(cleanups.length)cleanups.pop()();}
  document.addEventListener('visibilitychange',()=>{
    for(const sub of streams.values())rpc(document.hidden?'unsubscribe':'subscribe',sub.payload).catch(()=>{});
  });
  window.addEventListener('pagehide',cleanup);
  function watchProject(update,onDenied){
    let timer=0;const epoch=life;
    cleanups.push(()=>clearTimeout(timer));
    watchStream('project',undefined,m=>{
      if(epoch!==life||!m)return;
      if(m.status==='denied'){clearTimeout(timer);timer=0;onDenied?.();return;}
      if(!(m.status==='connected'||m.event==='changed'))return;
      if(!timer)timer=setTimeout(()=>{timer=0;if(epoch===life)update();},500);
    });
  }
  function navigate(view){cleanup();state.view=view;state.job=null;persist();view==='submit'?formPage():jobsPage();}
  function header(view){const wrap=el('div','wrap'), mast=el('header','mast'), left=el('div');
    left.append(el('h1','',t('训练控制台','Training console')));
    mast.append(left,button(t('在面板管理项目 ↗','Open project in Panel ↗'),()=>rpc('openProject').catch(()=>{}),'secondary'));wrap.append(mast);
    const tabs=el('nav','tabs');tabs.setAttribute('aria-label',t('训练视图','Training views'));
    for(const [key,name] of [['jobs',t('训练任务','Training jobs')],['submit',t('新建训练','New training')]])tabs.append(button(name,()=>navigate(key),'',{'aria-current':view===key?'true':'false'}));wrap.append(tabs);app.replaceChildren(wrap);return wrap;
  }
  function showProjectContext(node,project){
    node.textContent=t('当前项目','Current project')+(project&&project.name?'：'+project.name:'');
    if(project&&project.id)node.title=project.id;else node.removeAttribute('title');
  }
  function sidebar(){const n=el('div','sidebar');n.append(el('h1','',t('训练控制台','Training console')),
    button(t('+ 新建训练','+ New training'),()=>rpc('openConsole',{view:'submit'}).catch(()=>{}),'sidebar-main'),
    button(t('训练任务与日志','Jobs & live logs'),()=>rpc('openConsole',{view:'jobs'}).catch(()=>{}),'secondary'),el('hr'));
    const head=el('div','recent-head'), list=el('div'),projectContext=el('p','muted scope-context');showProjectContext(projectContext);head.append(el('h3','',t('当前项目最近任务','Recent jobs in this project')),button('↻',load,'link',{'aria-label':t('刷新','Refresh')}));n.append(head,projectContext,list);
    app.replaceChildren(n);
    let generation=0;
    async function load(){const gen=++generation;if(!list.childNodes.length)notice(list,t('正在加载任务…','Loading jobs…'));try{const data=await read('project_jobs');if(gen!==generation)return;showProjectContext(projectContext,data.project);list.replaceChildren();
      for(const item of data.items.slice(0,5)){const row=el('div','job-small');row.append(button(item.label,()=>rpc('openConsole',{view:'jobs',jobId:item.id}).catch(()=>{}),'job-name'),badge(item.state));list.append(row);}
      if(!data.items.length)list.append(placeholder(t('暂无训练','No jobs'),t('提交第一个训练任务，即可在这里查看。','Submit your first training job to see it here.')));
      if(data.items.length)list.append(button(t('查看全部 →','View all →'),()=>rpc('openConsole',{view:'jobs'}).catch(()=>{}),'link'));
    }catch(e){if(gen===generation)notice(list,errText(e),load,true);}}
    void load();watchProject(()=>void load(),()=>{generation++;notice(list,t('任务连接已关闭或无权访问。','Job connection closed or access denied.'),load,true);});
  }
  function jobsPage(){const epoch=life, wrap=header('jobs');const projectContext=el('p','muted scope-context');showProjectContext(projectContext);wrap.querySelector('.mast > div').append(projectContext);const cards=el('div','cards');wrap.append(cards);
    const controls=el('div','filters'),search=el('input');search.type='search';search.placeholder=t('搜索任务名称或编号…','Search by name or job ID…');search.setAttribute('aria-label',search.placeholder);
    const scope=el('select');scope.setAttribute('aria-label',t('任务范围','Job scope'));for(const [v,n] of [['project_jobs',t('当前项目全部训练','All jobs in this project')],['jobs',t('仅当前工作区提交','Submitted from this workspace')]]){const o=el('option','',n);o.value=v;scope.append(o);}
    const filter=el('select');filter.setAttribute('aria-label',t('状态筛选','Filter status'));for(const [v,n] of [['all',t('全部状态','All states')],['active',t('进行中','Active')],['completed',t('已完成','Completed')],['failed',t('失败','Failed')],['cancelled',t('已取消','Cancelled')],['pending_approval',t('等待审批','Approval needed')],['blocked_no_runner',t('无可用执行节点','No available runner')],['preempted',t('已抢占','Preempted')]]){const o=el('option','',n);o.value=v;filter.append(o);}
    const refresh=button(t('刷新','Refresh'),()=>load(true),'secondary');controls.append(search,scope,filter,refresh);wrap.append(controls);
    const list=el('div','list'), summary=el('div','pagination'), error=el('div');wrap.append(error,list,summary);let items=[],page=0,more=false,busy=false,request=0,loadError=false;
    const render=()=>{cards.replaceChildren();for(const [n,v] of [[t('已加载任务','Loaded jobs'),items.length],[t('进行中','Active'),items.filter(j=>active(j.state)).length],[t('已完成','Completed'),items.filter(j=>['completed','succeeded'].includes(j.state)).length]]){const c=el('div','metric');c.append(el('span','muted',n),el('strong','',v));cards.append(c);}
      const q=search.value.trim().toLowerCase(),f=filter.value;const rows=items.filter(j=> (!q||j.label.toLowerCase().includes(q)||j.id.toLowerCase().includes(q))&&(f==='all'||(f==='active'?active(j.state):f==='completed'?['completed','succeeded'].includes(j.state):j.state===f)));
      list.replaceChildren();if(!rows.length){list.append(placeholder(busy?t('正在加载…','Loading…'):loadError?t('加载失败','Unable to load'):items.length?t('没有匹配任务','No matching jobs'):t('暂无训练任务','No training jobs'),items.length?t('尝试其他关键词或加载更多。','Try another search or load more.'):t('新建训练后可查看状态及实时日志。','Create training to see its status and live logs.')));}
      else{const h=el('div','list-header');h.append(el('span','',t('任务','Job')),el('span','',t('状态','Status')),el('span','',t('操作','Actions')));list.append(h);for(const job of rows){const r=el('div','job-row'),left=el('div');left.append(button(job.label,()=>openDetail(job),'job-name'),el('div','muted job-id',job.id));const a=el('div','actions');a.append(button(t('详情','Details'),()=>openDetail(job),'secondary'));r.append(left,badge(job.state),a);list.append(r);}}
      summary.replaceChildren();summary.hidden=!more;
      if(more){const b=button(t('加载更多','Load more'),()=>load(false),'secondary');b.disabled=busy;summary.append(b);}refresh.disabled=busy;
    };
    async function load(reset){if(busy&&!reset)return;const gen=++request;busy=true;loadError=false;error.replaceChildren();if(reset){items=[];page=0;more=false;}render();try{const data=await read(scope.value,page+1);if(epoch!==life||gen!==request)return;showProjectContext(projectContext,data.project);const seen=new Set(items.map(i=>i.id));items.push(...data.items.filter(i=>!seen.has(i.id)));page++;more=data.more;}catch(e){if(epoch!==life||gen!==request)return;loadError=true;notice(error,errText(e),()=>load(reset),true);}finally{if(epoch===life&&gen===request){busy=false;render();if(queuedRefresh){queuedRefresh=false;void refreshLoaded();}}}}
    let queuedRefresh=false, refreshing=false;
    async function refreshLoaded(){
      if(epoch!==life)return;
      if(busy||refreshing){queuedRefresh=true;return;}
      refreshing=true;const gen=request,scopeValue=scope.value;
      try{
        const refreshed=[],count=Math.max(page,1);let remaining=false;
        for(let i=1;i<=count;i++){
          const data=await read(scopeValue,i);if(epoch!==life||gen!==request||scopeValue!==scope.value)return;
          showProjectContext(projectContext,data.project);refreshed.push(...data.items);remaining=data.more;if(!remaining)break;
        }
        items=[...new Map(refreshed.map(j=>[j.id,j])).values()];more=remaining;page=Math.max(1,Math.ceil(items.length/25));render();
      }catch(e){if(epoch===life&&gen===request)notice(error,errText(e),()=>load(true),true);}
      finally{refreshing=false;if(queuedRefresh&&epoch===life&&!busy){queuedRefresh=false;void refreshLoaded();}}
    }
    search.addEventListener('input',render);filter.addEventListener('change',render);scope.addEventListener('change',()=>load(true));void load(true);watchProject(()=>void refreshLoaded(),()=>{request++;items=[];page=0;more=false;busy=false;loadError=true;render();notice(error,t('任务连接已关闭或无权访问。','Job connection closed or access denied.'),()=>load(true),true);});
  }
  function openDetail(job){cleanup();state.job=job;state.view='jobs';persist();const epoch=life,wrap=header('jobs');wrap.append(button(t('← 返回任务列表','← Back to jobs'),()=>navigate('jobs'),'link back'));
    const detail=el('div','detail'), heading=el('div','detail-head'), title=el('div'),name=el('h2','',job.label||t('训练任务','Training job')),status=badge(job.state);
    const titleRow=el('div','detail-title-row');titleRow.append(name,status);title.append(titleRow,el('p','muted',job.id));heading.append(title);detail.append(heading);const facts=el('div','facts');detail.append(facts);wrap.append(detail);
    const refreshDetail=button(t('在面板查看完整详情 ↗','Open full details in Panel ↗'),()=>rpc('openJob',{id:job.id}).catch(e=>notice(info,errText(e),null,true)),'secondary');heading.append(refreshDetail);
    const info=el('div');wrap.append(info);
    function fact(k,v){const f=el('div','fact');f.append(el('span','',k),el('strong','',v===null||v===undefined||v===''?'—':v));return f;}
    let commandExpanded=false;
    function commandFact(command){
      const box=el('div','fact command-fact');box.append(el('span','',t('入口命令','Entrypoint')));
      if(!command){box.append(el('strong','','—'));return box;}
      const code=el('code','command-text',command),actions=el('div','command-actions');
      code.id='training-entry-command';
      const expand=button(commandExpanded?t('收起','Collapse'):t('展开','Expand'),()=>{
        commandExpanded=!commandExpanded;code.classList.toggle('expanded',commandExpanded);
        expand.textContent=commandExpanded?t('收起','Collapse'):t('展开','Expand');
        expand.setAttribute('aria-expanded',String(commandExpanded));
      },'link',{'aria-expanded':String(commandExpanded),'aria-controls':code.id});
      code.classList.toggle('expanded',commandExpanded);
      const copy=button(t('复制','Copy'),async()=>{try{
        await rpc('copyCommand',{id:job.id}); if(epoch===life)notice(info,t('已复制入口命令。','Entrypoint copied.'));
      }catch(e){if(epoch===life)notice(info,errText(e),null,true);}},'link');
      actions.append(expand,copy);box.append(code,actions);return box;
    }
    function computeLabel(d){
      if(Array.isArray(d.gpu_models)&&d.gpu_models.length)return d.gpu_models.map(g=>(g.model||t('型号未知','Unknown model'))+' × '+g.count).join(' · ');
      if(d.compute==='cpu')return t('仅使用 CPU（单节点）','CPU only (single node)');
      if(d.compute==='gpu')return (d.gpu_request_model?t('申请型号：','Requested: ')+d.gpu_request_model:t('自动选择（未指定型号）','Auto-select (model unspecified)'))+(d.gpu_count?' × '+d.gpu_count:'');
      return null;
    }
    function priorityLabel(d){
      return ({normal:t('普通','Normal'),high:t('高','High'),urgent:t('紧急','Urgent')})[d.priority_key]??d.priority;
    }
    const date=v=>v?new Date(v).toLocaleString():null;
    let detailDenied=false;
    async function loadDetail(){try{const d=await read('job_detail',1,job.id);if(epoch!==life||detailDenied)return;name.textContent=d.name;status.className='badge '+classify(d.state);status.textContent=labelState(d.state);
      facts.replaceChildren(commandFact(d.entrypoint),fact(t('算力资源','Compute'),computeLabel(d)),fact(t('优先级','Priority'),priorityLabel(d)),fact(t('提交时间','Submitted'),date(d.submitted_at)),fact(t('开始时间','Started'),date(d.started_at)),fact(t('完成时间','Finished'),date(d.finished_at)),fact(t('退出码','Exit code'),d.exit_code));
    }catch{if(epoch===life&&!detailDenied)facts.replaceChildren(fact(t('任务编号','Job ID'),job.id),fact(t('当前状态','Status'),labelState(job.state)));}}
    const logHead=el('div','log-head'),left=el('div','row'),right=el('div','log-controls');left.append(el('h2','',t('日志','Logs')));
    const checkbox=el('input');checkbox.type='checkbox';checkbox.checked=true;
    const lab=el('label','check');lab.append(checkbox,el('span','',t('自动滚动','Auto-scroll')));
    right.append(lab);logHead.append(left,right);wrap.append(logHead);
    const log=el('div','log-box');log.setAttribute('aria-label',t('训练日志','Training log'));
    const stat=el('p','log-status');stat.setAttribute('role','status');wrap.append(log,stat);
    const terminal=window.TenonTrainingLogTerminal.create(log,{autoScroll:true});
    checkbox.addEventListener('change',()=>terminal.setAutoScroll(checkbox.checked));
    cleanups.push(()=>terminal.dispose());
    let confirmed=-2,offset=0,reading=false,ready=false,requested=true,retryTimer=0,denied=false,bufferSize=0;
    const buffered=new Map();
    cleanups.push(()=>{clearTimeout(retryTimer);buffered.clear();});
    function stateFromHistory(state){status.className='badge '+classify(state);status.textContent=labelState(state);}
    function flush(requestGap=true){
      if(!ready||reading||denied)return;
      for(const [seq,text] of buffered)if(seq<=confirmed){buffered.delete(seq);bufferSize-=text.length;}
      if(offset)return;
      while(buffered.has(confirmed+1)){
        const seq=confirmed+1,text=buffered.get(seq);buffered.delete(seq);bufferSize-=text.length;
        terminal.write(text);confirmed=seq;
      }
      if(requestGap&&buffered.size&&!retryTimer)void catchup();
    }
    function scheduleRetry(){
      if(epoch!==life||denied||retryTimer)return;
      retryTimer=setTimeout(()=>{retryTimer=0;void catchup();},5000);
    }
    async function catchup(){
      if(epoch!==life||denied||document.hidden)return;
      if(reading){requested=true;return;}
      reading=true;requested=false;let more=false,failed=false;
      try{
        // A finite history batch only runs after stream connect, a gap, or an actual event.
        for(let i=0;i<12;i++){
          const result=await read('log_history',1,job.id,confirmed,offset);if(epoch!==life||denied)return;
          stateFromHistory(result.state);
          const c=result.chunk;
          if(c){
            if(confirmed===-2){confirmed=c.seq-1;offset=0;}
            if(c.seq<=confirmed||c.offset!==offset)throw new Error('invalid_request');
            terminal.write(c.text);
            if(c.done){confirmed=c.seq;offset=0;}else offset=c.next_offset;
          }else if(confirmed===-2)confirmed=-1;
          more=result.more;
          if(!more)break;
        }
        ready=true;stat.textContent='';
        if(more) {requested=true;scheduleRetry();}
      }catch(e){
        if(epoch!==life||denied)return;
        failed=true;stat.textContent=errText(e);
        if(e?.message==='session_stale'){denied=true;terminal.reset();stopStream('logs');}
        // A failed history read never fabricates a gap. Resume on explicit connection/event.
      }finally{
        reading=false;
        if(epoch===life&&!denied){
          if(!more&&!failed)flush(false);
          if(requested&&!retryTimer&&ready&&!failed){requested=false;void catchup();}
        }
      }
    }
    watchStream('logs',job.id,m=>{
      if(epoch!==life||denied||!m)return;
      if(m.status==='denied'){denied=true;buffered.clear();terminal.reset();stat.textContent=t('日志连接已断开或无权访问。','Log connection closed or access denied.');return;}
      if(m.status==='connected'){requested=true;void catchup();return;}
      if(m.status==='reconnecting'){stat.textContent=t('正在重新连接日志…','Reconnecting logs…');return;}
      if(m.event!=='log'||m.seq<=confirmed||buffered.has(m.seq))return;
      if(buffered.size>=128||bufferSize+m.text.length>4194304){buffered.clear();bufferSize=0;requested=true;void catchup();return;}
      buffered.set(m.seq,m.text);bufferSize+=m.text.length;
      if(!ready||offset){requested=true;void catchup();}else flush();
    });
    void loadDetail();
    watchProject(()=>{void loadDetail();},()=>{detailDenied=true;facts.replaceChildren();name.textContent=t('训练任务','Training job');status.textContent=t('连接已关闭','Connection closed');});
    // History is useful even when the SSE endpoint is temporarily unavailable.
    void catchup();
  }
  function formPage(){const epoch=life,wrap=header('submit'), feedback=el('div');wrap.append(feedback);
    const form=el('form');form.noValidate=false;wrap.append(form);
    function section(no,title){const box=el('section','fieldset');const h=el('h2');h.append(el('span','num',no),el('span','',title));box.append(h);const g=el('div','form-grid');box.append(g);form.append(box);return g;}
    function field(grid,label,control,help='',wide=false){const w=el('div','field'+(wide?' wide':''));const id='field-'+(++serial);control.id=id;const l=el('label','',label);l.htmlFor=id;w.append(l,control);if(help)w.append(el('small','',help));grid.append(w);return w;}
    const makeSelect=()=>el('select');const makeInput=(type,value,min,max)=>{const n=el('input');n.type=type;n.value=String(value);if(min!==undefined)n.min=String(min);if(max!==undefined)n.max=String(max);return n;};
    const a=section('1',t('训练目标','Training goal'));
    const exp=makeSelect(),name=makeInput('text','');name.maxLength=200;name.required=true;exp.required=true;
    const expField=field(a,t('实验','Experiment'),exp),nameField=field(a,t('任务名称','Job name'),name);
    const b=section('2',t('环境与数据','Environment & data'));
    const env=makeSelect(),version=makeSelect(),ds=makeSelect(),revision=makeSelect();env.required=true;version.required=true;
    const envField=field(b,t('运行环境','Environment'),env),verField=field(b,t('环境版本','Environment version'),version),dsField=field(b,t('数据集（可选）','Dataset (optional)'),ds),revField=field(b,t('数据版本','Dataset version'),revision);
    const selected=el('div','selected wide');const add=button(t('+ 添加数据集版本','+ Add dataset revision'),()=>{if(!revision.value||!ds.value)return;if(dataSelections.size>=64)return;dataSelections.set(revision.value,ds.selectedOptions[0].textContent+' · '+revision.selectedOptions[0].textContent);renderSelections();},'secondary');revField.append(add);b.append(selected);const dataSelections=new Map();
    function renderSelections(){selected.replaceChildren();for(const [id,label]of dataSelections){const p=el('div','pill');p.append(el('span','',label),button('×',()=>{dataSelections.delete(id);renderSelections();},'secondary',{'aria-label':t('移除 ','Remove ')+label}));selected.append(p);}}
    const c=section('3',t('选择资源','Resources'));
    function choices(select,values,empty){
      const old=select.value;
      select.replaceChildren();
      if(empty!==undefined)values=[['',empty],...values];
      for(const [value,label] of values){const option=el('option','',label);option.value=value;select.append(option);}
      if(values.some(([v])=>v===old))select.value=old;
    }
    c.className='resources';
    const modes=el('div','resource-modes'),gpuFields=el('div','resource-fields'),cpuFields=el('div','resource-fields');
    const warning=el('div','memory-warning'),nodes=el('div','resource-table'),summary=el('div','resource-summary'),stock=el('div','resource-table');
    const availability=el('span','muted'),reload=button(t('刷新资源','Refresh resources'),loadCapacity,'secondary');
    const status=el('div','row');status.append(availability,reload);
    const placement=el('input'),toggle=el('label','check node-toggle');
    placement.type='checkbox';placement.setAttribute('role','switch');toggle.append(placement,t('指定节点','Select nodes'));
    c.append(modes,warning,gpuFields,cpuFields,toggle,nodes,status,summary,stock);
    warning.textContent=t('所选 GPU 单卡显存不超过 8 GiB。运行大型模型时可降低 batch 或图像尺寸，减少显存不足。','Selected GPUs include a device with 8 GiB or less. Reduce batch or image size for large models.');
    warning.hidden=nodes.hidden=summary.hidden=stock.hidden=true;
    const mdiExpansionCardVariant='M2 7H4.5V17H3V8.5H2M22 7V16H14V17H7V16H6V7M10 9H8V12H10M13 9H11V12H13M20 9H15V14H20V9Z';
    const mdiCpu64Bit='M9,3V5H7A2,2 0 0,0 5,7V9H3V11H5V13H3V15H5V17A2,2 0 0,0 7,19H9V21H11V19H13V21H15V19H17A2,2 0 0,0 19,17V15H21V13H19V11H21V9H19V7A2,2 0 0,0 17,5H15V3H13V5H11V3M8,9H11.5V10.5H8.5V11.25H10.5A1,1 0 0,1 11.5,12.25V14A1,1 0 0,1 10.5,15H8A1,1 0 0,1 7,14V10A1,1 0 0,1 8,9M12.5,9H14V11H15.5V9H17V15H15.5V12.5H12.5M8.5,12.75V13.5H10V12.75';
    const mdiInformation='M13,9H11V7H13M13,17H11V11H13M12,2A10,10 0 0,0 2,12A10,10 0 0,0 12,22A10,10 0 0,0 22,12A10,10 0 0,0 12,2Z';
    function resourceIcon(data){
      const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
      const path=document.createElementNS(svg.namespaceURI,'path');
      svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');
      path.setAttribute('d',data);svg.append(path);return svg;
    }
    warning.prepend(resourceIcon(mdiInformation));
    let compute='gpu';
    function modeCard(kind,description){
      const metric=el('span','resource-badge'),card=button('',()=>{
        if(compute===kind)return;
        compute=kind;selectedNodes=[];renderCapacity();
      },'resource-mode',{'aria-label':kind.toUpperCase()});
      const title=el('strong',kind,kind.toUpperCase());
      title.prepend(resourceIcon(kind==='gpu'?mdiExpansionCardVariant:mdiCpu64Bit));
      card.replaceChildren(title,metric,el('span','muted',description));
      modes.append(card);return {card,metric};
    }
    const gpuCard=modeCard('gpu',t('按厂商、卡数与显存约束自动调度空闲 GPU 设备','Schedule available GPUs by vendor, count and memory'));
    const cpuCard=modeCard('cpu',t('CPU 任务 · 单节点执行槽（不占用 GPU 设备）','Single-node CPU job without GPUs'));
    const vendor=makeSelect(),model=makeSelect(),arch=makeSelect(),cpu=makeSelect(),count=makeSelect();
    const memory=makeInput('number','',0,4096),cores=makeInput('number','',1,65536),ram=makeInput('number','',1,1048576);
    for(const input of [memory,cores,ram])input.placeholder=t('不限','Any');
    field(gpuFields,t('GPU 厂商','GPU vendor'),vendor);vendor.required=true;
    field(gpuFields,t('GPU 型号','GPU model'),model);
    const countF=field(gpuFields,t('GPU 数量','GPU count'),count);
    field(gpuFields,t('最低显存 GiB（可选）','Minimum VRAM GiB (optional)'),memory);
    field(cpuFields,t('CPU 架构','CPU architecture'),arch);
    field(cpuFields,t('CPU 型号','CPU model'),cpu);
    field(cpuFields,'vCPU',cores);field(cpuFields,t('内存','Memory'),ram);
    function table(container,labels){
      const grid=el('table'),heading=grid.createTHead().insertRow(),body=grid.createTBody();
      for(const label of labels)heading.append(el('th','',label));
      container.replaceChildren(grid);return body;
    }
    function renderInventory(devices){
      const vendors=new Map(),models=new Map();
      for(const d of devices){
        const key=JSON.stringify([d.vendor,d.model,d.memory_gb]);
        for(const [map,id] of [[vendors,d.vendor],[models,key]]){
          if(!map.has(id))map.set(id,{...d,total:0,free:0});
          const group=map.get(id);group.total++;if(!d.busy)group.free++;
        }
      }
      choices(vendor,[...vendors.values()].map(d=>[d.vendor,d.vendor.toUpperCase()+t(' · 可用 ',' · Available ')+d.free]));
      gpuCard.metric.textContent=t('可用 GPU ','Available GPUs ')+devices.filter(d=>!d.busy).length+' / '+devices.length;
      cpuCard.metric.textContent=t('可用 CPU 节点 ','CPU nodes ')+inventory.length;
      const rows=table(stock,[t('GPU 厂商','GPU vendor'),t('GPU 型号','GPU model'),t('单卡显存','VRAM'),t('空闲 / 总数','Free / Total')]);
      for(const d of models.values()){
        const row=rows.insertRow();
        for(const value of [d.vendor.toUpperCase(),d.model||'—',Number(d.memory_gb.toFixed(1))+' GB',d.free+' / '+d.total])row.insertCell().textContent=value;
      }
      summary.replaceChildren(el('span','muted',t('容量摘要','Capacity')),el('strong'));
      for(const d of vendors.values())summary.append(el('small','',d.vendor.toUpperCase()+t('：可用 ',' · Free ')+d.free+t(' / 共 ',' / ')+d.total));
    }
    const run=section('4',t('运行配置','Run configuration'));
    const runtime=makeInput('number',1,1,168),unit=makeSelect(),priority=makeInput('number',0,0,100);
    choices(unit,[['hour',t('小时','Hours')],['day',t('天','Days')],['unlimited',t('不限','Unlimited')]]);
    field(run,t('最大运行时长','Maximum runtime'),runtime);field(run,t('时间单位','Unit'),unit);
    const presets=el('div','wide row');
    for(const [hours,label] of [[1,t('1 小时','1 hour')],[6,t('6 小时','6 hours')],[24,t('24 小时','24 hours')],[72,t('3 天','3 days')]]){
      presets.append(button(label,()=>{unit.value=hours===72?'day':'hour';runtime.value=hours===72?'3':String(hours);setUnit();},'secondary'));
    }
    run.append(presets);
    function setUnit(){runtime.disabled=unit.value==='unlimited';runtime.required=!runtime.disabled;runtime.max=unit.value==='day'?'7':'168';}
    unit.addEventListener('change',setUnit);setUnit();
    field(run,t('优先级','Priority'),priority);
    const entry=el('textarea');entry.required=true;entry.value='python train.py';entry.placeholder='python train.py --epochs 10';
    field(run,t('运行命令','Run command'),entry,'',true);
    const command=()=>entry.value.replace(/\\\r?\n\s*/g,' ').replace(/[\r\n]+/g,' ').trim();
    entry.addEventListener('input',()=>entry.setCustomValidity(command().length>500?t('运行命令最多 500 个字符','Maximum 500 characters'):''));
    let inventory=[],ready=false,eligible=[],selectedNodes=[],resourceError='';
    const any=t('不限型号','Any model');
    const unique=values=>[...new Set(values.filter(Boolean))].sort().map(v=>[v,v]);
    function renderCapacity(){
      const gpu=compute==='gpu',manual=placement.checked;
      gpuCard.card.setAttribute('aria-pressed',String(gpu));cpuCard.card.setAttribute('aria-pressed',String(!gpu));
      gpuFields.hidden=!gpu;countF.hidden=manual;gpuFields.classList.toggle('automatic',!manual);
      vendor.disabled=model.disabled=memory.disabled=!gpu;
      count.disabled=!gpu||manual;count.required=!count.disabled;
      const kind=version.selectedOptions[0]?.dataset.kind;
      cores.max=kind==='venv'?'32':'65536';ram.max=kind==='venv'?'1024':'1048576';
      cores.setCustomValidity(kind&&!['venv','docker'].includes(kind)&&(arch.value||cpu.value||cores.value||ram.value)
        ?t('当前环境不支持 CPU 和内存限额','This environment does not support compute limits'):'');
      cores.required=ram.required=!!(cores.value||ram.value);
      const devices=inventory.flatMap(n=>n.devices);
      choices(model,unique(devices.filter(d=>d.vendor===vendor.value).map(d=>d.model)),any);
      const rows=inventory.map(n=>{
        const fits=(!arch.value||arch.value===n.cpu_architecture)&&(!cpu.value||cpu.value===n.cpu_model)&&n.free_cpu_count>=Number(cores.value)&&n.free_memory_bytes>=Number(ram.value)*1024**3;
        const matching=fits?n.devices.filter(d=>d.vendor===vendor.value&&(!model.value||model.value===d.model)&&d.memory_gb>=Number(memory.value)):[];
        const free=matching.filter(d=>!d.busy).length;
        return {...n,matching,free,available:gpu?free>0:fits};
      });
      eligible=rows.filter(n=>n.available);
      const amounts=(max,units)=>Array.from({length:max},(_,i)=>[String(i+1),String(i+1)+(units?t(' 张',''):'')]);
      choices(count,amounts(rows.reduce((m,n)=>Math.max(m,n.free),0),true));
      const old=new Map(selectedNodes.map(n=>[n.node_uuid,n.amount.value]));
      nodes.replaceChildren();nodes.hidden=!manual;
      if(manual){
        const body=table(nodes,[t('节点','Node'),t('CPU 架构','CPU architecture'),t('CPU 型号','CPU model'),'vCPU',t('内存','Memory'),...(gpu?[t('GPU 型号','GPU model'),t('GPU 卡数','GPU count')]:[])]);
        for(const n of rows){
          const row=body.insertRow(),label=el('label','check'),check=el('input'),name=n.node_name||n.node_uuid;
          check.type=gpu?'checkbox':'radio';check.name='nodes';check.disabled=!n.available;check.checked=n.available&&old.has(n.node_uuid);
          label.append(check,name);row.insertCell().append(label);
          row.insertCell().textContent=n.cpu_architecture||'—';
          row.insertCell().textContent=n.cpu_model||t('未采集','Not collected');
          row.insertCell().textContent=n.free_cpu_count+(n.cpu_count?' / '+n.cpu_count:'');
          const gib=bytes=>(bytes/1024**3).toFixed(1);
          row.insertCell().textContent=gib(n.free_memory_bytes)+(n.memory_bytes?' / '+gib(n.memory_bytes):'')+' GiB';
          const amount=makeSelect(),available=el('span','',n.free);
          if(gpu){
            row.insertCell().textContent=[...new Set(n.devices.map(d=>d.model).filter(Boolean))].join(' / ')||'—';
            choices(amount,amounts(Math.min(500,n.free),false));
            if(check.checked)amount.value=String(Math.min(n.free,Number(old.get(n.node_uuid))||1));
            amount.setAttribute('aria-label',name+t(' 的 GPU 卡数',' GPU count'));
            amount.hidden=true;row.insertCell().append(available,amount);
          }
          Object.assign(n,{check,amount,availableText:available});
        }
      }
      summary.hidden=!inventory.length;stock.hidden=!gpu||!devices.length;
      if(summary.children.length){
        const matched=rows.flatMap(n=>n.matching);
        summary.children[1].textContent=gpu?t('可用 GPU ','Available GPUs ')+matched.filter(d=>!d.busy).length+t(' / 总计 ',' / Total ')+matched.length:t('可用 CPU 节点 ','CPU nodes ')+eligible.length;
        for(const tag of summary.querySelectorAll('small'))tag.hidden=!gpu;
      }
      updateSelection();
    }
    function updateSelection(){
      const gpu=compute==='gpu',manual=placement.checked;
      selectedNodes=manual?eligible.filter(n=>n.check.checked):[];
      if(manual)for(const n of eligible){
        n.amount.hidden=n.amount.disabled=!n.check.checked;
        n.availableText.hidden=n.check.checked;
      }
      warning.hidden=!gpu||!(manual?selectedNodes:eligible).some(n=>n.matching.some(d=>!d.busy&&d.memory_gb>0&&d.memory_gb<=8));
      if(ready){
        status.hidden=!!eligible.length;reload.hidden=!!eligible.length;
        availability.textContent=eligible.length?'':t('暂无匹配的可用资源','No matching resources available');
      }
      resourceError='';
      if(selectedNodes.length>8)resourceError=t('分布式任务最多可选 8 个节点。','Select up to 8 nodes.');
      else if(selectedNodes.length>1&&version.selectedOptions[0]?.dataset.kind!=='docker')
        resourceError=t('多节点任务需要 Docker 运行环境。','Multi-node training requires Docker.');
      else if(gpu&&selectedNodes.reduce((sum,n)=>sum+Number(n.amount.value),0)>500)
        resourceError=t('最多可选 500 张 GPU。','Select up to 500 GPUs.');
      if(ready&&resourceError){status.hidden=false;availability.textContent=resourceError;}
      updateReady();
    }
    nodes.addEventListener('input',updateSelection);
    for(const control of [placement,vendor,model,arch,cpu,cores,ram,memory])control.addEventListener('input',renderCapacity);
    async function loadCapacity(){
      ready=false;status.hidden=reload.hidden=false;reload.disabled=true;updateReady();availability.textContent=t('正在加载资源…','Loading resources…');
      try{
        const result=await read('capacity',1);if(epoch!==life)return;
        inventory=result.by_node;
        renderInventory(inventory.flatMap(n=>n.devices));
        choices(arch,unique(inventory.map(n=>n.cpu_architecture)),any);
        choices(cpu,unique(inventory.map(n=>n.cpu_model)),any);
        if(!inventory.some(n=>n.devices.some(d=>!d.busy)))compute='cpu';
        if(!inventory.some(n=>n.devices.some(d=>!d.busy&&d.vendor===vendor.value))){
          const free=inventory.flatMap(n=>n.devices).find(d=>!d.busy);
          if(free)vendor.value=free.vendor;
        }
        ready=true;renderCapacity();
      }catch(e){if(epoch===life)availability.textContent=errText(e);}
      finally{reload.disabled=false;}
    }

    const footer=el('div','form-footer'),submit=button(t('检查并提交 →','Review & submit →'),()=>{if(form.reportValidity())review();});submit.disabled=true;footer.append(submit);form.append(footer);
    const loaders=new Map();
    function resetSelect(select,title){select.replaceChildren();const o=el('option','',title);o.value='';select.append(o);select.disabled=true;}
    let submissionCheck=true;function updateReady(){submit.disabled=!!resourceError||!ready||!eligible.length||(placement.checked&&!selectedNodes.length)||submissionCheck||!!state.operation||!exp.value||!env.value||!version.value;}
    function catalog(select,field,kind,parent){const previous=loaders.get(select);if(previous)previous.cancelled=true;const loader={page:0,more:false,cancelled:false};loaders.set(select,loader);resetSelect(select,t('正在加载…','Loading…'));
      field.querySelectorAll('.catalog-msg,.catalog-more').forEach(x=>x.remove());const msg=el('div','catalog-msg muted');const more=button(t('加载更多选项','Load more options'),()=>load(),'link catalog-more');more.hidden=true;field.append(msg,more);
      async function load(){if(loader.cancelled||epoch!==life)return;more.disabled=true;msg.textContent=t('正在加载…','Loading…');try{const result=await read(kind,loader.page+1,parent);if(loader.cancelled||epoch!==life)return;
        if(!loader.page){resetSelect(select,result.items.length?t('请选择','Select…'):t('暂无可用记录','No records'));select.disabled=!result.items.length;}
        for(const item of result.items){const o=el('option','',item.label);o.value=item.id;if(kind==='versions')o.dataset.kind=item.environment_kind||'';select.append(o);}loader.page++;loader.more=result.more;more.hidden=!result.more;msg.textContent='';more.textContent=t('加载更多选项','Load more options');
      }catch(e){if(!loader.cancelled&&epoch===life){msg.textContent=errText(e);more.hidden=false;more.textContent=t('重试加载','Retry loading');}}
      finally{more.disabled=false;updateReady();}}
      void load();return loader;
    }
    resetSelect(version,t('先选择运行环境','Select environment first'));resetSelect(revision,t('先选择数据集','Select dataset first'));add.disabled=true;
    exp.addEventListener('change',()=>{if(!name.value||name.dataset.auto==='true'){name.value=exp.selectedOptions[0]?.value?exp.selectedOptions[0].textContent:'';name.dataset.auto='true';}updateReady();});name.addEventListener('input',()=>name.dataset.auto='false');
    env.addEventListener('change',()=>{if(env.value)catalog(version,verField,'versions',env.value);else {const old=loaders.get(version);if(old)old.cancelled=true;resetSelect(version,t('先选择运行环境','Select environment first'));}updateReady();});version.addEventListener('change',renderCapacity);
    ds.addEventListener('change',()=>{add.disabled=true;if(ds.value)catalog(revision,revField,'revisions',ds.value);else {const old=loaders.get(revision);if(old)old.cancelled=true;resetSelect(revision,t('先选择数据集','Select dataset first'));}});revision.addEventListener('change',()=>{add.disabled=!revision.value;});
    void catalog(exp,expField,'experiments');void catalog(env,envField,'environments');void catalog(ds,dsField,'datasets');
    form.addEventListener('submit',e=>{e.preventDefault();if(form.reportValidity())review();});
    function options(){
      const gpu=compute==='gpu',ids=selectedNodes.map(n=>n.node_uuid);
      const constraint={};
      if(ids.length)constraint.node_uuids=ids;
      if(gpu&&ids.length>1)constraint.gpu_counts=Object.fromEntries(selectedNodes.map(n=>[n.node_uuid,Number(n.amount.value)]));
      if(cores.value||arch.value||cpu.value)constraint.compute={...(cores.value&&ram.value?{cpu_cores:Number(cores.value),memory_gib:Number(ram.value)}:{}),...(arch.value?{cpu_architecture:arch.value}:{}),...(cpu.value?{cpu_model:cpu.value}:{})};
      return {experiment_id:exp.value,name:name.value.trim(),priority:Number(priority.value),config:{
        env_preset_version_id:version.value,dataset_version_ids:[...dataSelections.keys()],entrypoint:command(),args:[],
        gpu_request:gpu?{kind:'gpu',vendor:vendor.value,...(model.value?{model:model.value}:{}),
          count:Number(selectedNodes[0]?.amount.value??count.value),min_memory_gb:Number(memory.value)}:
          {kind:'cpu',vendor:'cpu',count:1,min_memory_gb:0},
        ...(Object.keys(constraint).length?{node_constraint:constraint}:{}),
        max_runtime_seconds:unit.value==='unlimited'?0:Number(runtime.value)*(unit.value==='day'?86400:3600)
      }};
    }
    function review(){if(submit.disabled||state.operation||!form.reportValidity())return;if(!name.value.trim()||!command()){notice(feedback,t('任务名称和运行命令不能为空。','Job name and entrypoint cannot be blank.'),null,true);return;}const value=options(), dialog=el('dialog','review'),h=el('h2','',t('确认训练任务','Review training submission')),dl=el('dl');dialog.append(h,el('p','muted',t('确认后将保存文件，并由 Tenon 处理代码快照和训练调度。','Confirm to save files and let Tenon handle the code snapshot and training scheduling.')));
      for(const [k,v] of [[t('名称','Name'),value.name],[t('实验','Experiment'),exp.selectedOptions[0].textContent],[t('环境','Environment'),env.selectedOptions[0].textContent+' · '+version.selectedOptions[0].textContent],[t('训练数据','Datasets'),[...dataSelections.values()].join('\n')||t('不使用','None')],[t('算力','Compute'),[compute.toUpperCase(),compute==='gpu'?[vendor.value,model.value,'×',selectedNodes.length?selectedNodes.reduce((sum,n)=>sum+Number(n.amount.value),0):count.value].join(' '):'',arch.value,cpu.value,cores.value&&cores.value+' vCPU / '+ram.value+' GiB'].filter(Boolean).join(' · ')],[t('节点','Nodes'),selectedNodes.map(n=>(n.node_name||n.node_uuid)+(compute==='gpu'?' × '+n.amount.value:'')).join('\n')||t('自动调度','Automatic')],[t('最大运行时长','Maximum runtime'),(runtime.disabled?'':runtime.value+' ')+unit.selectedOptions[0].textContent],[t('运行命令','Run command'),value.config.entrypoint]])dl.append(el('dt','',k),el('dd','',v));
      dialog.append(dl);const controls=el('div','actions');controls.append(button(t('返回修改','Back to editing'),()=>dialog.close(),'secondary'),button(t('确认提交','Confirm submission'),()=>{dialog.close();void send(value);}));dialog.append(controls);form.append(dialog);dialog.addEventListener('close',()=>dialog.remove(),{once:true});dialog.showModal();}
    async function send(value){submit.disabled=true;for(const control of form.querySelectorAll('input,select,textarea,button'))control.disabled=true;notice(feedback,t('正在保存文件并提交训练。生成代码快照可能需要一些时间，请勿重复提交。','Saving files and submitting training. Snapshot creation may take time; do not submit twice.'));
      try{const result=await rpc('submit',value);state.operation=result.operation_id;persist();if(epoch===life)void track();}
      catch(e){if(epoch!==life)return;await checkSubmission(true);}
    }
    function showPending(){submissionCheck=true;updateReady();notice(feedback,t('尚未收到原提交的确认。可以恢复同一请求，不会重复提交训练或重新创建快照。','The original submission is not yet confirmed. Resume that exact request without duplicating the job or its snapshot.'),null,true);
      feedback.append(button(t('恢复原提交','Resume original submission'),()=>void resumeSubmission(),'secondary'));}
    async function resumeSubmission(){submissionCheck=true;updateReady();notice(feedback,t('正在确认原提交，请勿重复操作。','Confirming the original submission. Please wait.'));
      try{const result=await rpc('resumeSubmission');if(epoch!==life)return;state.operation=result.operation_id;persist();void track();}
      catch(e){if(epoch===life)await checkSubmission(true);}}
    async function track(){const id=state.operation;if(!id)return;notice(feedback,t('训练提交已受理，正在确认调度…','Training accepted. Awaiting scheduling…')+' '+id);
      try{const d=await rpc('status',{id});if(epoch!==life)return;if(d.state==='succeeded'&&d.job_id){state.operation=null;persist();notice(feedback,t('训练已提交成功。','Training submitted successfully.'));feedback.append(button(t('查看新任务与日志 →','View the new job and logs →'),()=>openDetail({id:d.job_id,label:name.value,state:'queued'}),'secondary'));return;}if(['failed','cancelled'].includes(d.state)){state.operation=null;persist();notice(feedback,t('训练提交未成功，请查看面板操作记录，再重新提交。','Submission did not succeed. Review Panel operation history and submit again.'),null,true);feedback.append(button(t('重新填写','Start a new submission'),()=>navigate('submit'),'secondary'));return;}statusTimer=setTimeout(()=>void track(),4000);}
      catch(e){if(epoch===life){notice(feedback,t('提交已受理，暂时无法取得状态。请勿重复提交。','Submission was accepted, but its status is temporarily unavailable. Do not submit again.'),()=>void track(),true);feedback.append(button(t('查看任务列表','View jobs'),()=>navigate('jobs'),'secondary'));}}}
    function checkSubmission(afterFailure=false){return rpc('currentSubmission').then(result=>{if(epoch!==life)return;submissionCheck=!!result.posting||!!result.pending;if(result.operation_id){state.operation=result.operation_id;persist();}else if(!result.posting){state.operation=null;persist();}if(state.operation)void track();else if(result.posting){notice(feedback,t('已有训练提交在进行中，请勿重复提交。','A submission is in progress. Do not submit again.'),null);statusTimer=setTimeout(()=>{if(epoch===life)void checkSubmission(afterFailure);},4000);}else if(result.pending)showPending();else if(afterFailure){notice(feedback,t('本次提交尚未发送或已确认结束，请重新填写表单。','This submission was not sent or has already been resolved. Reopen the form.'),null,true);feedback.append(button(t('重新填写','Start a new submission'),()=>navigate('submit'),'secondary'));}updateReady();}).catch(()=>{if(epoch===life){submissionCheck=true;updateReady();notice(feedback,t('无法确认是否已有训练提交，请先重试状态查询。','Could not confirm whether a submission exists. Retry the status check first.'),()=>void checkSubmission(afterFailure),true);}});
    }
    void loadCapacity();void checkSubmission();
  }
  if(mode==='sidebar')sidebar();else if(state.job)openDetail(state.job);else navigate(state.view==='submit'?'submit':'jobs');
})();
