const assert=require('node:assert/strict');
const test=require('node:test');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');

for (const hostname of ['localhost','prospeccion.focusbusinesslab.es','focus-prospeccion-fb.onrender.com']) test(hostname+': helper rejects foreign origins and stale accounts, and only edits the current draft',()=>{
  const helpOrigin=hostname==='localhost'?'http://localhost:8130':'https://onboarding.focusbusinesslab.es';
  const listeners={},created=[];
  const input={dataset:{string:'target_city'},value:'Madrid',tagName:'INPUT',closest:()=>null,dispatchEvent(){}};
  const active={dataset:{source:'account-2'},querySelectorAll(selector){return selector.startsWith('[data-string')?[input]:[];}};
  const document={
    createElement(tag){const element={tag,addEventListener(){},setAttribute(){},append(){},contentWindow:{postMessage(){}}};created.push(element);return element;},
    body:{append(){}},addEventListener(){},
    querySelector(selector){if(selector==='#source-selector')return {value:'account-2'};if(selector.includes('.research-workspace'))return active;return null;}
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../app/static/context-help.js'),'utf8'),{document,window:{addEventListener(type,fn){listeners[type]=fn;}},location:{hostname,hash:'#sources'},CSS:{escape:value=>value},Event:class{},setTimeout});
  const frame=created.find(element=>element.tag==='iframe');
  const message=(origin,contextId)=>listeners.message({origin,source:frame.contentWindow,data:{type:'focus-help-apply',contextId,updates:[{field:'target_city',value:'Barcelona'},{field:'enabled',value:'true'}]}});
  message('https://untrusted.example','account-2:filters');assert.equal(input.value,'Madrid');
  message(helpOrigin,'account-1:filters');assert.equal(input.value,'Madrid');
  listeners.message({origin:helpOrigin,source:{},data:{type:'focus-help-apply',contextId:'account-2:filters',updates:[{field:'target_city',value:'Wrong'}]}});assert.equal(input.value,'Madrid');
  message(helpOrigin,'account-2:guide');assert.equal(input.value,'Madrid');
  input.disabled=true;message(helpOrigin,'account-2:filters');assert.equal(input.value,'Madrid');
  input.disabled=false;message(helpOrigin,'account-2:filters');assert.equal(input.value,'Barcelona');
});
