'use strict';
const $=id=>document.getElementById(id);const plans=new Map(),managed=new Map();let busy=false,refreshRequest=0;
async function api(path,method='GET',body){const response=await PCHAuth.request(path,method,body);const data=await response.json();if(!response.ok)throw Error(data.error||'操作失败');if(method==='POST'){const tags=['smart-mixes'];if(['/api/mixes/publish','/api/mixes/remove'].includes(path))tags.push('playlists');PCHAuth.invalidateCache(tags);if(tags.includes('playlists')&&window.parent!==window)window.parent.postMessage({type:'pch-playlists-changed'},location.origin);}return data;}
function notify(text,error=false){PCHUI.notify(text,{error});}
async function action(fn){if(busy)return;busy=true;try{await PCHUI.run(fn);}catch(e){notify(e.message,true);}finally{busy=false;}}
function restoreListeningOptions(box,status){
 const kind=box.dataset.kind;
 if(kind!=='weekly'&&kind!=='time_capsule')return;
 const saved=status.managed?.[kind]?.options;
 const draft=status.plans?.[kind]?.options;
 for(const input of box.querySelectorAll('[name]')){
  input.value=draft?.[input.name]??saved?.[input.name]??input.defaultValue;
 }
}
function options(box){
 const data={},kind=box.dataset.kind;
 if(kind==='weekly'||kind==='time_capsule'){
  const cap=plans.get(kind)?.options?.artist_cap??managed.get(kind)?.options?.artist_cap;
  if(cap!=null)data.artist_cap=cap;
 }
 for(const input of box.querySelectorAll('[name]')){
  if(input.value==='')continue;
  if(input.name==='genres')data[input.name]=input.value.split(/[,，、]/).map(v=>v.trim()).filter(Boolean);
  else if(input.type==='number')data[input.name]=Number(input.value);
  else data[input.name]=input.value;
 }
 return data;
}
function closePanels(box){const drawer=box.querySelector('.mix-drawer'),preview=box.querySelector('.mix-preview-panel'),adjust=box.querySelector('section.mix-adjust');if(preview)preview.hidden=true;if(adjust)adjust.hidden=true;if(drawer)drawer.hidden=true;}
function openPanel(box,name){const drawer=box.querySelector('.mix-drawer'),preview=box.querySelector('.mix-preview-panel'),adjust=box.querySelector('section.mix-adjust');if(!drawer)return;drawer.hidden=false;if(preview)preview.hidden=name!=='preview';if(adjust)adjust.hidden=name!=='adjust';}
function togglePreview(box){const panel=box.querySelector('.mix-preview-panel');if(!panel)return;if(!panel.hidden)closePanels(box);else openPanel(box,'preview');}
function renderState(box){const kind=box.dataset.kind,plan=plans.get(kind),row=managed.get(kind),dirty=box.dataset.optionsDirty==='true';const count=plan?.items?.length||0;const state=box.querySelector('.mix-state'),publish=box.querySelector('.publish-mix'),remove=box.querySelector('.remove-mix');
 state.textContent=row?'已发布':'待发布';publish.disabled=dirty||!plan||!!plan.applied||!!plan?.blocked?.length||!count;remove.disabled=!row;
}
function renderPlan(box,plan){const result=box.querySelector('.mix-result'),summary=box.querySelector('.mix-preview-summary');result.replaceChildren();const count=plan.items?.length||0;if(summary)summary.textContent=(plan.blocked?.length?'需要处理 · ':'')+count+' 首';for(const text of [...(plan.blocked||[]),...(plan.warnings||[])]){const p=document.createElement('p');p.className='mix-warning';p.textContent=text;result.append(p);}if(count>10){const more=document.createElement('p');more.className='mix-more';more.textContent=`显示前 10 首 · 发布时包含全部 ${count} 首`;more.title=`另有 ${plan.items.length-10} 首，下面仅展示前 10 首；发布时一并写入`;result.append(more);}const list=document.createElement('div');list.className='mix-preview-list';for(const [index,row] of (plan.items||[]).slice(0,10).entries()){const item=document.createElement('div');item.className='mix-preview-item';if(box.dataset.kind==='weekly'||box.dataset.kind==='time_capsule')item.title=(row.reasons||[]).join(' · ');const number=document.createElement('span');number.className='mix-track-number';number.textContent=String(index+1).padStart(2,'0');const title=document.createElement('strong');title.textContent=row.title||'未命名歌曲';const artist=document.createElement('span');artist.className='mix-track-artist';artist.textContent=row.artist||'未知歌手';item.append(number,title,artist);list.append(item);}result.append(list);renderState(box);}
function clearPlan(box){plans.delete(box.dataset.kind);box.dataset.optionsDirty='false';box.querySelector('.mix-result').replaceChildren();const summary=box.querySelector('.mix-preview-summary');if(summary)summary.textContent='';closePanels(box);renderState(box);}
function renderCardState(box,status){const kind=box.dataset.kind,row=status.managed?.[kind];if(row)managed.set(kind,row);else managed.delete(kind);renderState(box);}
async function generatePreview(box){const result=await api('/api/mixes/preview','POST',{kind:box.dataset.kind,options:options(box)});plans.set(box.dataset.kind,result.plan);box.dataset.optionsDirty='false';renderPlan(box,result.plan);openPanel(box,'preview');notify('预览已生成');}
function renderMixStatus(mixes,generation,profileId){if(generation!==refreshRequest||profileId!==PCHAuth.profile())return false;plans.clear();for(const box of document.querySelectorAll('[data-kind]')){box.dataset.optionsDirty='false';restoreListeningOptions(box,mixes);const plan=mixes.plans?.[box.dataset.kind];if(plan){plans.set(box.dataset.kind,plan);renderPlan(box,plan);}else{box.querySelector('.mix-result').replaceChildren();const summary=box.querySelector('.mix-preview-summary');if(summary)summary.textContent='';}renderCardState(box,mixes);closePanels(box);}return true;}
async function refresh(){const generation=++refreshRequest,profileId=PCHAuth.profile();const result=await PCHAuth.cachedJson('/api/mixes/status',{tag:'smart-mixes',freshMs:60_000,retainMs:900_000,onUpdate:value=>renderMixStatus(value,generation,profileId)});renderMixStatus(result.value,generation,profileId);}
for(const box of document.querySelectorAll('[data-kind]')){const customToggle=box.querySelector('.custom-mix-toggle');if(customToggle){const syncCustomToggle=()=>{customToggle.textContent=box.open?'收起':'展开';};box.addEventListener('toggle',syncCustomToggle);syncCustomToggle();}const adjust=box.querySelector('section.mix-adjust'),adjustAction=box.querySelector('button.adjust-mix');if(adjustAction)adjustAction.onclick=()=>{if(adjust&&!adjust.hidden)closePanels(box);else openPanel(box,'adjust');};box.querySelector('.preview-mix').onclick=()=>action(async()=>{const plan=plans.get(box.dataset.kind);if(plan&&box.dataset.optionsDirty!=='true'){togglePreview(box);return;}await generatePreview(box);});box.querySelector('.regenerate-mix').onclick=()=>action(()=>generatePreview(box));const closeAdjust=box.querySelector('.close-adjust-panel');if(closeAdjust)closeAdjust.onclick=()=>closePanels(box);box.querySelectorAll('[name]').forEach(input=>input.addEventListener('input',()=>{if(!plans.has(box.dataset.kind))return;box.dataset.optionsDirty='true';renderState(box);}));box.querySelector('.publish-mix').onclick=()=>action(async()=>{const plan=plans.get(box.dataset.kind);if(!plan)throw Error('请先查看预览');if(!await PCHUI.confirm(`发布“${plan.title}”，共 ${plan.items.length} 首？`,{confirmText:'确认发布'}))return;const result=await api('/api/mixes/publish','POST',{confirm:true,plan_id:plan.id});notify(`已发布 ${result.written} 首`);closePanels(box);await refresh();});box.querySelector('.remove-mix').onclick=()=>action(async()=>{const row=managed.get(box.dataset.kind);if(!row)return;if(!await PCHUI.confirm(`删除 Plex 歌单“${row.title}”？\n不会删除歌曲文件。`,{confirmText:'删除歌单'}))return;const result=await api('/api/mixes/remove','POST',{confirm:true,kind:box.dataset.kind,title:row.title});notify(result.message);clearPlan(box);await refresh();});}
function boot(){refresh().catch(e=>notify(e.message,true));}window.addEventListener('pch-auth-ready',boot);window.addEventListener('pch-auth-login',boot);window.addEventListener('pch-profile-change',boot);
