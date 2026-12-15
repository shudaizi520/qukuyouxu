'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const source=readFileSync(join(__dirname,'../src/helper/static/mixes.js'),'utf8');
const helpers=source.slice(source.indexOf('function restoreListeningOptions('),source.indexOf('function closePanels('));

for(const [kind,field,initial,days] of [['weekly','recent_days',30,14],['time_capsule','stale_days',180,270]]){
 test(kind+' preserves published settings, drafts and per-profile defaults',()=>{
  const plans=new Map(),managed=new Map();
  const {restoreListeningOptions,options}=new Function('plans','managed',
   helpers+';return {restoreListeningOptions,options};')(plans,managed);
  const inputs=[{name:'size',type:'number',defaultValue:'30'},
                {name:field,type:'number',defaultValue:String(initial)}];
  const box={dataset:{kind},querySelectorAll:()=>inputs};
  const saved={size:50,[field]:days,artist_cap:3};
  managed.set(kind,{options:saved});
  const status={managed:Object.fromEntries(managed)};
  restoreListeningOptions(box,status);
  assert.deepEqual(options(box),saved);
  plans.set(kind,{options:{size:40}});
  restoreListeningOptions(box,{...status,plans:Object.fromEntries(plans)});
  assert.deepEqual(options(box),{...saved,size:40});
  plans.clear();
  managed.clear();
  restoreListeningOptions(box,{});
  assert.deepEqual(options(box),{size:30,[field]:initial});
 });
}
