import {$, el, seconds, json, note, tabs, table} from './dom.js';
import {request, streamEvents} from './transport.js';
const model = {conversation:null, turns:[], trace:{stages:[]}, turn:null, step:null, tab:'overview', busy:false, scenarios:[], selected:null, timer:null, live:false, follow:true};
const labels = {conversation_prepare:'加载会话与历史', conversation_execute:'本轮编排', resource_setup:'连接查询资源', scope_gate:'请求范围', catalog_snapshot:'财报目录', query_plan:'理解、改写与拆解', embed_queries:'查询向量', retrieve:'财报检索', fusion:'粗排与融合', rerank:'精排', context_build:'组装证据', evidence_gate:'证据检查', generation:'生成与引用校验', llm_call:'模型调用', clarification_gate:'澄清 / 边界', validate_reused_evidence:'校验证据', gap_plan:'规划缺项', mock_retrieve:'缺项取证', conversation_context:'合并上下文', mock_answer:'Mock 回答', presentation_reuse:'复用上轮内容', segment_margin_reuse:'复用分部表计算利润率', consolidated_statement_reuse:'复用合并报表取数', restated_comparison_reuse:'保存或恢复重述基准', filing_period_metadata:'核对财年结束日', presentation_capture:'保存可复用内容', conversation_commit:'持久化提交'};
const explanations = {conversation_prepare:'从会话读取前两条已提交用户消息、可用任务焦点、确认范围和相关基准。', conversation_execute:'会话层管理提交和取消。本轮的规划、检索、计算与作答共享预算。', scope_gate:'识别极少数明确无关的独立请求，其余进入财报目录。', catalog_snapshot:'读取已发布财报的公司、财年及披露日期。', query_plan:'在同一次规划中解析指代并构造独立意图与检索子查询。校验公司、财年和来源。', embed_queries:'对检索子查询去重并取得 Voyage 查询向量。', retrieve:'按子查询、公司和报告财年在 PostgreSQL 中取候选。', fusion:'合并多条检索结果并去重。', rerank:'对候选证据评分，隔离无效评分。', context_build:'在上下文预算内保留能附来源的证据。', generation:'依据本轮证据作答，校验引用编号和回答结构。', presentation_reuse:'校验上一轮已引用的原句，然后按本轮要求排表。', segment_margin_reuse:'复核上一轮的财报和期间，用同表的分部收入与经营利润计算同比。', consolidated_statement_reuse:'核对原合并报表标题、财年截止日、金额行与单位。', restated_comparison_reuse:'复核原表分部、重述附注和财年，保存基准或用原始数据复算差额。', filing_period_metadata:'从已发布目录确定报告范围和财年结束日，核对可复用的原文。', presentation_capture:'将本轮已有引用的原句和来源绑定保存。', conversation_commit:'在一个事务中提交回答、范围和待澄清状态，更新会话版本。'};
const phases = {
  supervisor_evidence_write:['Supervisor · 依据原文写答','根据年报证据撰写解释，逐条核对原文与财年。若解释未通过核验，保留已核算的数字并标明缺项。'],
  supervisor_research_answer:['Supervisor · 研究回答','使用 Research 交回的证据作答并校验引用。'],
  understand:['理解问题','把原问与可用历史整理为本轮任务。范围不明或证据不足时可提前结束。'],
  resolve_scope:['绑定报告','校验公司、事实财年、年报版本与公开截止日。'],
  assign:['拆分任务','为每项要求选择计算工具或取证范围，并核对依赖。'],
  verify_selection:['核对解释对象','确认 Research 的证据与比较选出的公司、财年和年报一致。'],
  supervisor_review:['补充规划','检查计划缺项，限制可用的补救动作。'],
};
for(const [name,[label,why]] of Object.entries(phases)){labels[name]=label;explanations[name]=why;}
const api = '/conversations';
Object.assign(labels, {financial_plan:'Supervisor 规划', supervisor:'Supervisor 分派', financial_tool_route:'财务工具路由',
  financial_data:'Data · 查表与计算', financial_data_select:'Data · 选择计算方式', financial_review_data:'Supervisor · 核对 Data 回执',
  financial_research:'Research · 财报研究', supervisor_critic:'Critic · 复核', supervisor_synthesis:'Supervisor · 撰写解释', financial_join:'Supervisor · 核对并交付'});
Object.assign(explanations, {financial_plan:'先核验历史来源和证据，再决定直接交付、复用检索计划，或按本轮问题规划任务。', supervisor:'按计划中的任务依赖安排并行或串行执行。',
  financial_research:'按分派的公司、年报和任务检索原文，核对可用证据并返回出处。',
  financial_data:'按披露截止日查表，核对来源、期间和币种，用确定性公式核算。',
  supervisor_critic:'对照原始请求与年报核对两份回执，只给出建议。',
  supervisor_synthesis:'保留经核算的数字，逐条核对解释的引文与期间。',
  financial_join:'核对用户要求、已经交付的结果和仍缺少的证据。'});
function bubbleText(text){
  // Keep paragraphs and source notes after each table. Treat all model output as text.
  const b=el('div','bubble'), lines=text.split('\n');
  const cells=line=>line.trim().replace(/^\||\|$/g,'').split('|').map(x=>x.trim());
  let paragraph=[];
  function flush(){
    if(!paragraph.length)return;
    const block=el('div');
    const parts=paragraph.join('\n').split(/(https:\/\/www\.sec\.gov\/Archives\/[A-Za-z0-9_.\/#-]+)/g);
    parts.forEach((part,i)=>{
      if(i%2===0){block.append(part);return;}
      const link=el('a','',part);
      link.href=part;link.target='_blank';link.rel='noopener noreferrer';block.append(link);
    });
    b.append(block);paragraph=[];
  }
  for(let i=0;i<lines.length;i++){
    if(!lines[i].includes('|')||!lines[i+1]?.includes('|')||!cells(lines[i+1]).every(x=>/^:?-+:?$/.test(x))){
      paragraph.push(lines[i]);continue;
    }
    flush();
    const header=cells(lines[i]),rows=[];
    i++;
    while(lines[i+1]?.includes('|')&&cells(lines[i+1]).length===header.length)rows.push(cells(lines[++i]));
    b.append(table(header,rows));
  }
  flush();
  return b;
}
function pre(value){ return el('pre','',JSON.stringify(value ?? {},null,2)); }
function setBusy(b){model.busy=b; ['send','demo','new-session','reload-session','sessions'].forEach(id=>$(id).disabled=b);$('cancel-turn').hidden=!b;}
function stopPlayback(){clearInterval(model.timer);model.timer=null;$('play-trace').textContent='回放';}
const directComponents = new Set([...Object.keys(phases),'resource_setup','scope_gate','catalog_snapshot','query_plan','embed_queries','retrieve','fusion','rerank','context_build','generation','llm_call','evidence_gate','evidence_regroup','presentation_reuse','presentation_capture','segment_margin_reuse','consolidated_statement_reuse','restated_comparison_reuse','filing_period_metadata']);
for (const name of ['financial_plan','supervisor','financial_tool_route','financial_data','financial_data_select','financial_review_data',
  'financial_research','supervisor_critic','supervisor_synthesis','financial_join']) directComponents.add(name);
function stageComponent(s){return s.name.startsWith('retrieve.')?'retrieve':directComponents.has(s.name)?s.name:s?.source?.path?.includes('conversation_evidence')?'conversation_evidence':s?.source?.path?.includes('conversation_mock')?'conversation_fixture':'conversation';}
function keyFields(s){
  const out=s.outputs||{}, plan=out.validated_plan, resolved=out.conversation_resolution;
  if(s.name==='conversation_prepare'&&out.planning_context)return {历史用户消息:out.planning_context.recent_users,近期任务焦点:out.planning_context.latest_focus,相关基准:out.planning_context.comparison,待澄清事项:out.planning_context.pending_clarification};
  if(s.name==='supervisor_evidence_write')return out.fallback
    ? {结果:'解释未通过核验，保留已验证数值',原因:out.fallback,逐条校验:out.claim_checks}
    : {解释:out.structured_answer?.sections,引文:out.claim_bindings,逐条校验:out.claim_checks,已修复:out.repaired};
  if(s.name==='supervisor_synthesis')return out.fallback
    ? {结果:'草稿未采纳，沿用核验过的 Worker 内容',原因:out.fallback}
    : {解释:out.structured_answer?.sections,引文:out.claim_bindings};
  if(s.name==='financial_join')return {财务结果:out.financial_amount,解释:out.filing_explanation,
    交付状态:out.outcome,所需数值:out.data_outputs,缺项:out.explanation_validation?.missing,比较金额:out.annual_amount_comparison};
  if(s.name==='financial_plan')return {计划来源:out.source,模型是否调用:out.planning?.model_called??false,
    规划缓存:out.planning?.cache_hit,
    提示词版本:out.planning?.prompt_version,规划判定:out.planning?.decision??out.reason,
    历史来源:out.planning?.history_source_turn_ids??out.history_source_turn_ids,工具:out.financial??out.inventory,
    本轮交付项:out.planning?.proposed_need_ids,交付:out.outcome};
  if(s.name==='supervisor'&&out.schedule)return {
    调度方式:{parallel:'并行',serial:'串行',single:'单 Worker'}[out.schedule],
    依据:{filing_disclosure_scope_known_before_data:'财报披露的公司、财年和主题已确定，可以和查表同时执行。',
         research_requires_verified_data_or_scope:'需要先核验 Data 回执，才能确定研究任务和范围。',
         parallel_reader_unavailable:'当前执行环境未提供独立的 Data 读取连接。',
         data_tool_selection_required:'Data 需要在同一请求预算内先确认计算方式。',
         single_worker:'本轮只需要一个 Worker。'}[out.schedule_reason],
    Research依赖:out.research_dependencies,必须交付:out.required,
    财务任务:out.data_need_ids,研究任务:out.research_need_ids};
  if(s.name==='query_plan'&&plan)return {原问:s.inputs?.request?.question,独立意图:resolved?.intent,处理方式:plan.action,报告范围:plan.companies,检索子查询:plan.tasks?.map(t=>({公司:t.tickers,向量搜索:t.dense_queries,关键词:t.keywords})),需要澄清:plan.clarification_questions};
  if(s.name==='generation'&&out.answer)return {回答:out.answer,引用来源:out.structured_answer?.sections?.map(x=>({需求:x.need_id,引用:x.citations}))};
  return null;
}
function renderWorkerFlow(stages){
  const target=$('worker-flow');
  const find=name=>stages.find(s=>s.name===name);
  const schedule=find('supervisor')?.outputs?.schedule;
  target.replaceChildren();
  target.hidden=!(find('understand')||find('financial_plan')||find('supervisor'));
  if(target.hidden)return;
  const row=el('div','flow-line');
  const step=(name,title,edge='→')=>{
    const stage=find(name);
    if(!stage)return;
    if(row.children.length)row.append(el('span','flow-edge',edge));
    const b=el('button',stage.id===model.step?'active':'',title);
    b.title=seconds(stage.duration_seconds);
    b.onclick=()=>{stopPlayback();model.follow=false;model.step=stage.id;renderTrace();};
    row.append(b);
  };
  step('conversation_prepare','历史');
  step('financial_plan','规划');
  step('understand','理解');
  step('resolve_scope','范围');
  step('assign','任务');
  step('supervisor','分派');
  step('financial_data','Data');
  if(schedule==='serial')step('financial_review_data','数值校验');
  step('financial_research','Research',schedule==='parallel'&&find('financial_data')?'∥':'→');
  if(schedule!=='serial')step('financial_review_data','数值校验');
  const writing=find('supervisor_evidence_write')?.outputs;
  step('supervisor_evidence_write',writing?.fallback?'解释未通过':writing?.repaired?'修复后写答':'依据原文写答');
  step('supervisor_research_answer','研究回答');
  step('verify_selection','对象校验');
  step('supervisor_critic','Critic');
  step('supervisor_synthesis',find('supervisor_synthesis')?.outputs?.fallback?'写答回退':'写答');
  step('financial_join','Supervisor 交付');
  step('conversation_commit','提交');
  const mode={single:'单 Worker',parallel:'独立任务并行',serial:'按依赖串行'}[schedule];
  if(mode)row.append(el('span','flow-mode',mode));
  target.append(row);
}
async function inspect(){
  const stages=model.trace.stages||[], s=stages.find(x=>x.id===model.step)||stages.at(-1);
  if(!s){$('step-body').replaceChildren(el('p','subtle',model.live?'发送问题后会显示各阶段的 Trace。':'尚无执行记录；可从左侧运行四轮示例。'));return;}
  model.step=s.id;
  $('step-name').textContent=labels[s.name]||s.name;
  $('step-duration').textContent=seconds(s.duration_seconds);
  $('step-description').textContent=(s.skipped?'跳过 · ':'')+(s.explanation||explanations[s.name]||'实际记录的阶段输入与输出。');
  tabs($('step-tabs'),[['overview','概览'],['input','输入'],['output','输出'],['state','State'],['code','代码']],model.tab,t=>{model.tab=t;inspect();});
  const target=$('step-body');target.replaceChildren();
  if(s.source)target.append(el('div','source-line',`${s.source.path}:${s.source.line} · ${s.source.function}`));
  if(model.tab==='input')target.append(pre(s.inputs));
  else if(model.tab==='output')target.append(pre(s.outputs));
  else if(model.tab==='state'){
    const node=(model.trace.agent?.transitions||[]).find(x=>x.operation_id===s.operation_id);
    const before=s.state_before??node?.state_before, after=s.state_after??node?.state_after;
    target.append(el('p','hint',before||after?'本次执行捕获的 State。':'此阶段记录了输入和输出，可从对应标签查看。'),pre({before,after,status:s.status,operation_id:s.operation_id}));
  }
  else if(model.tab==='code'){
    target.append(el('p','hint','以下为当前检出代码。Trace 中的 sha256 可与代码摘要核对；行号来自本次实际调用。'));
    try{const data=await request(`/code/${stageComponent(s)}`);if(model.step!==s.id||model.tab!=='code')return;for(const snippet of data.snippets){const details=el('details','code-snippet');details.append(el('summary','',`${snippet.path}:${snippet.start_line} · ${snippet.symbol}`),el('p','hint',snippet.role),el('pre','',snippet.text));if(snippet.truncated)details.append(el('p','hint','此函数较长，当前片段显示前 140 行；完整实现可在上述仓库文件中查看。'));target.append(details);}}
    catch(e){target.append(el('p','subtle',e.message));}
  }else{
    const chips=el('div','result-chips');[s.status,s.skipped?'skipped':null,s.operation_id].filter(Boolean).forEach(x=>chips.append(el('span','',x)));target.append(chips);
    const key=keyFields(s);if(key)target.append(pre(key));target.append(json(s.inputs,'完整输入'),json(s.outputs,'完整输出'));
    if(s.error_type)target.append(el('p','error',`阶段错误：${s.error_type}`));
  }
  $('step-position').textContent=`${stages.indexOf(s)+1} / ${stages.length} · 只读回放`;
}
function renderTrace(){
  const stages=model.trace.stages||[];$('step-list').replaceChildren();
  renderWorkerFlow(stages);
  stages.forEach((s,i)=>{const b=el('button',`step-chip ${s.id===model.step?'active':''} ${s.skipped?'skipped':''} ${s.status==='error'?'error':''}`);b.append(el('span','step-dot',s.skipped?'↷':s.status==='running'?'◌':s.status==='error'?'!':'●'),el('span','',`${i+1} ${labels[s.name]||s.name}`));b.onclick=()=>{stopPlayback();model.follow=false;model.step=s.id;renderTrace();};$('step-list').append(b);});
  const t=model.turn;$('turn-summary').textContent=t?`#${t.sequence} · ${t.result?.outcome||t.status} · ${seconds(t.result?.duration_seconds)}`:'等待新一轮';
  inspect();
}
function renderChat(){
  const c=model.conversation;
  $('scope-strip').textContent=c?`会话 ${c.id.slice(0,7)} · ${c.revision} 轮 · 截至 ${c.scope.as_of||c.default_as_of} · ${c.status}`:'尚未开始 · 发送首条问题即可建会话';
  $('messages').replaceChildren();
  if(!model.turns.length){const empty=el('div','empty-chat');empty.append(el('strong','','开始一段财报研究'),el('span','',model.live?'先问一家公司或财年，再沿用同一会话追问。':'选择一个场景，或运行四轮示例。'));$('messages').append(empty);}
  for(const turn of model.turns){for(const [role,text] of [['user',turn.input.raw_message],['assistant',turn.result?.answer||(turn.status==='running'?'执行中；刷新状态不会重新提交。':'该轮没有回答，请查看执行状态。')]]){const article=el('article',`message ${role}`);article.append(el('div','message-label',`${role==='user'?'你':model.live?'FinRAG':'FinRAG · Mock'} · #${turn.sequence}`),bubbleText(text));if(role==='assistant'){const b=el('button','message-turn',`查看本轮 · ${turn.result?.outcome||turn.status}`);b.onclick=()=>loadTurn(turn.id).then(()=>$('turn-trace').scrollIntoView({block:'start'})).catch(showError);article.append(b);}$('messages').append(article);}}
  $('turn-picker').replaceChildren();model.turns.forEach(t=>{const b=el('button',model.turn?.id===t.id?'active':'',`#${t.sequence} ${t.result?.route||t.status}`);b.onclick=()=>loadTurn(t.id);$('turn-picker').append(b);});
  const pending=c?.pending;$('pending').hidden=!pending;$('pending').replaceChildren();
  if(pending){$('pending').append(el('p','',pending.question));for(const option of pending.options){const b=el('button','',option);b.disabled=model.busy;b.onclick=()=>send(option,pending.option_patches?.[option]||{},'message',pending.id).catch(showError);$('pending').append(b);}}
}
function showError(e){note(e.message,true);}
async function budgetText(){
  try{const budget=await request('/readiness');return budget.status==='available'
    ? `单轮账本上限 $${budget.request_cap_usd}，累计停止线 $${budget.stop_usd}。`
    : budget.status==='blocked'?'已触发累计停止线，请检查本地预算配置。':'请通过 /readyz 核对服务状态与本地预算。';}
  catch{return '每轮遵守单次和共享预算。';}
}
async function refreshSessions(){
  try{const data=await request(api);$('sessions').replaceChildren();data.conversations.forEach(c=>{const o=el('option','',`${c.id.slice(0,7)} · ${c.revision} 轮`);o.value=c.id;$('sessions').append(o);});if(model.conversation)$('sessions').value=model.conversation.id;return data.conversations;}catch(e){if(!model.conversation)return [];throw e;}
}
async function refreshConversation(){
  if(!model.conversation)return;
  let after=0, all=[], data;
  do{data=await request(`${api}/${model.conversation.id}?after=${after}&limit=50`);all.push(...data.turns);after=data.turns.at(-1)?.sequence||after;}while(data.turns.length===50);
  model.conversation=data.conversation;model.turns=all;renderChat();await refreshSessions();
}
async function loadTurn(id){
  stopPlayback();const data=await request(`${api}/${model.conversation.id}/turns/${id}`);model.turn=data.turn;model.trace=data.trace;model.step=model.trace.stages.at(-1)?.id;model.tab='overview';renderChat();renderTrace();
}
async function openConversation(id){
  model.conversation={id};localStorage.setItem('finrag-conversation-id',id);await refreshConversation();if(model.turns.length)await loadTurn(model.turns.at(-1).id);else{model.turn=null;model.trace={stages:[]};model.step=null;renderTrace();}note('已读取持久化会话；没有执行模型或重新提交问题。');
}
async function createConversation(){
  const d=new Date(), as_of=`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
  const c=await request(api,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({as_of})});await openConversation(c.id);return c;
}
async function send(message,patch={},interaction='message',clarificationId=null){
  if(model.busy)return;
  if(!model.conversation)await createConversation();
  stopPlayback();setBusy(true);model.follow=true;model.trace={stages:[]};model.step=null;model.turn=null;model.selected=null;
  const key=crypto.randomUUID();
  const input={client_key:key,expected_revision:model.conversation.revision,raw_message:message,scope_patch:patch,interaction,clarification_id:clarificationId};
  $('submission-state').textContent=model.live?'查询中':'离线执行中 · 不调用模型';note('正在执行本轮；实际事件会逐步写入右侧。');
  try{
    await streamEvents(`${api}/${model.conversation.id}/turns/stream`,input,(kind,payload)=>{
      if(kind==='accepted'){model.turn={id:payload.turn_id,sequence:model.conversation.revision+1,status:payload.status};$('submission-state').textContent=`turn ${payload.turn_id.slice(0,8)} · ${payload.duplicate?'已有请求':'已受理'}`;}
      else if(kind==='stage_started'||kind==='stage_finished'){const i=model.trace.stages.findIndex(x=>x.id===payload.id);if(i<0)model.trace.stages.push(payload);else model.trace.stages[i]=payload;if(model.follow)model.step=payload.id;renderTrace();}
      else if(kind==='node_started'||kind==='node_finished'){
        model.trace.agent??={transitions:[]};const rows=model.trace.agent.transitions;
        const i=rows.findIndex(x=>x.operation_id===payload.operation_id);
        if(i<0)rows.push(payload);else rows[i]=payload;
        if(model.tab==='state')inspect();
      }
      else if(kind==='result'){model.turn=payload.turn;model.conversation=payload.conversation;model.trace=payload.trace;if(model.follow)model.step=payload.trace.stages.at(-1)?.id;}
      else if(kind==='failure')throw new Error(`${payload.error}；请刷新读取本轮状态，不要重复发送。`);
    });
    $('message').value='';$('scope-patch').value='{}';const usage=model.turn?.result?.usage;note(usage?`本轮已保存 · API 调用 ${usage.provider_calls} · 账本 $${usage.paid_known_usd}`:'本轮状态已更新。');
  }finally{
    setBusy(false);$('submission-state').textContent='发送才执行；读取历史和回放不执行。';await refreshConversation();renderTrace();$('messages').scrollTop=$('messages').scrollHeight;
  }
}
function selectScenario(s){model.selected=s;$('message').value=s.message;$('scope-patch').value=JSON.stringify(s.scope_patch);[...$('scenarios').children].forEach((b,i)=>b.classList.toggle('active',model.scenarios[i]===s));}
$('conversation-form').onsubmit=e=>{e.preventDefault();let patch;try{patch=JSON.parse($('scope-patch').value);}catch{note('范围变更需要有效 JSON。',true);return;}const raw=$('message').value.trim(),s=model.scenarios.find(x=>x.message===raw);const interaction=s?.kind==='unsupported'?'topic_switch':s?.kind==='format'?'format':'message';const cid=model.conversation?.pending && (model.live||Object.keys(patch.set||{}).includes('report_years'))?model.conversation.pending.id:null;send(raw,patch,interaction,cid).catch(showError);};
$('new-session').onclick=()=>createConversation().catch(showError);
$('reload-session').onclick=()=>refreshConversation().then(()=>model.turn&&loadTurn(model.turn.id)).catch(showError);
$('sessions').onchange=()=>openConversation($('sessions').value).catch(showError);
$('cancel-turn').onclick=()=>model.turn&&request(`${api}/${model.conversation.id}/turns/${model.turn.id}/cancel`,{method:'POST'}).then(()=>note('已请求取消；执行停下后保存终态。')).catch(showError);
$('demo').onclick=async()=>{try{await createConversation();for(const s of model.scenarios.slice(0,4)){const cid=model.conversation.pending&&s.scope_patch.set?.report_years?model.conversation.pending.id:null;await send(s.message,s.scope_patch,s.kind==='format'?'format':'message',cid);}note('四轮示例完成：澄清 → 确认并取证 → 复用 → 仅补查 FY2025。所有步骤均为离线 Mock。');}catch(e){showError(e);}};
function move(delta){const stages=model.trace.stages||[];if(!stages.length)return;const i=Math.max(0,Math.min(stages.length-1,stages.findIndex(x=>x.id===model.step)+delta));model.step=stages[i].id;renderTrace();}
$('step-back').onclick=()=>{stopPlayback();move(-1);};$('step-next').onclick=()=>{stopPlayback();move(1);};
$('play-trace').onclick=()=>{if(model.timer){stopPlayback();return;}if(!model.trace.stages?.length)return;model.step=model.trace.stages[0].id;renderTrace();$('play-trace').textContent='暂停';model.timer=setInterval(()=>{move(1);if(model.step===model.trace.stages.at(-1).id)stopPlayback();},850);};
try{const config=await request(`${api}/config`);model.live=config.paid_calls_enabled;model.scenarios=config.scenarios;document.body.classList.toggle('live-mode',model.live);
  const evidence=config.workflow?.synthesis==='evidence';
  const bounded=evidence||config.workflow?.synthesis==='direct';
  $('mode-tag').textContent=evidence?'Supervisor D':bounded?'Supervisor B':model.live?'真实多轮':'离线 Mock · $0';$('single-link').hidden=!model.live;$('demo').hidden=model.live;
  $('mode-banner').textContent=model.live?(bounded?'OpenAI + Voyage · 发送后按需查表、检索与写答。':'使用已入库的 SEC 财报和真实 API。')+await budgetText():'使用 DEMO 合成资料和固定场景，API 费用为 $0。';
  if(bounded){
    $('worker-role').textContent=evidence?'Data 核算 · Research 返回证据':'Data 核算 · Research 撰写草稿';
    $('writer-role').textContent=evidence?'统一写答 · 逐条校验 · 提交':'复核草稿 · 整理答案 · 提交';
    $('architecture').hidden=false;
    for(const [title,question] of [
      ['查表','美光 FY2025 的合并净利润是多少百万美元？'],
      ['研究','英伟达 FY2025 年报如何描述供应链风险？'],
      ['混合分析','AMD FY2025 的合并营收是多少百万美元？研发费用为什么上升？']
    ]){
      const button=el('button','small',title);
      button.type='button';button.title=question;
      button.onclick=()=>{$('message').value=question;$('message').focus();};
      $('scenarios').append(button);
    }
  }
  $('message').placeholder=model.live?'例如：英伟达 FY2025 数据中心收入是多少？':'选择场景，或运行四轮示例。';
  for(const s of config.scenarios){const b=el('button','',s.label);b.onclick=()=>selectScenario(s);$('scenarios').append(b);}if(config.scenarios.length)selectScenario(config.scenarios[0]);const all=await refreshSessions(),saved=localStorage.getItem('finrag-conversation-id');const target=all.find(c=>c.id===saved)||all[0];if(target)await openConversation(target.id);else{renderChat();renderTrace();}
}catch(e){showError(e);}
