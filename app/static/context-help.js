/* Context help proposes changes to the selected company draft; it never submits forms. */
(() => {
  const local=["localhost","127.0.0.1"].includes(location.hostname); if(!local&&!["prospeccion.focusbusinesslab.es","focus-prospeccion-fb.onrender.com"].includes(location.hostname))return;
  if(window.self!==window.top && document.referrer.startsWith(location.origin+"/"))return;
  const helpOrigin=local?"http://localhost:8130":"https://onboarding.focusbusinesslab.es";
  const trigger=document.createElement("button");trigger.type="button";trigger.className="local-context-trigger";trigger.textContent="Ayuda y ajustes";
  const dialog=document.createElement("dialog");dialog.className="local-context-dialog";dialog.setAttribute("aria-label","Ayuda de Prospección");
  const frame=document.createElement("iframe");frame.title="Asistente Focus de Prospección";frame.src=helpOrigin+"/help";dialog.append(frame);document.body.append(trigger,dialog);
  function workspace(){const selected=document.querySelector("#source-selector")?.value;return selected?document.querySelector(`.research-workspace[data-source="${CSS.escape(selected)}"]`):document.querySelector(".research-workspace");}
  function snapshot(){const active=workspace(),values={},fields={};
    const guide=document.querySelector("#guide-account");
    if(guide&&!document.querySelector("#legacy-prospecting[open]")){
      document.querySelectorAll("#guide-intake [data-intake-field]").forEach(button=>{const label=button.dataset.intakeField;if(/razón social|legal|tamaño equipo|herramientas|automatizaciones|integraciones|plataformas|aprobación/i.test(label))return;const key="intake_"+label.normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase().replace(/[^a-z0-9]+/g,"_").replace(/_$/g,"");fields[key]={label,type:"string",intakeLabel:label};values[key]=button.closest(".guide-field")?.querySelector("dd")?.textContent||"";});
      for(const [field,id,label] of [["guide_additional","guide-additional","Contexto adicional para la búsqueda"],["guide_answer","answer","Respuesta actual"],["guide_edit_answer","guide-edit-answer","Corrección de una respuesta"]]){const input=document.getElementById(id);if(input&&!input.closest("[hidden]")){values[field]=input.value;fields[field]={label,type:"string"};}}
      return {page:"prospection",contextId:(guide.value||"no-client")+":guide",company:document.querySelector("#guide-company")?.textContent,values,editableFields:fields,section:"Prospección guiada",visibleContext:["guide-question","guide-status","guide-analysis","guide-summary"].map(id=>document.getElementById(id)?.textContent||"").join("\n").slice(0,8000),draftOnly:true};}
    if(active){
    active.querySelectorAll("[data-string],[data-list],[data-array],[data-custom-array],[data-boolean]").forEach(input=>{const key=input.dataset.string||input.dataset.list||input.dataset.array||input.dataset.customArray||input.dataset.boolean;if(!key||input.disabled||input.readOnly)return;fields[key]={label:input.closest("label")?.querySelector("span")?.textContent?.trim()||key,type:input.dataset.boolean?"boolean":input.dataset.array||input.dataset.list||input.dataset.customArray?"array":"string"};if(input.dataset.boolean)values[key]=input.checked;else if(input.dataset.array){values[key] ||= [];if(input.checked)values[key].push(input.value);}else if(input.dataset.customArray){values[key]=[...(values[key]||[]),...input.value.split(",").map(v=>v.trim()).filter(Boolean)];}else if(input.dataset.list)values[key]=input.value.split(/[\n,]+/).map(v=>v.trim()).filter(Boolean);else values[key]=input.value;});
  }return {page:"prospection",contextId:(active?.dataset.source||"no-client")+":filters",company:document.querySelector("#source-selector option:checked")?.textContent||"Selecciona una empresa",values,editableFields:fields,section:location.hash.slice(1)||"dashboard",draftOnly:true};}
  function sendContext(){frame.contentWindow?.postMessage({type:"focus-help-context",context:snapshot()},helpOrigin);}
  trigger.addEventListener("click",()=>{dialog.showModal();sendContext();});frame.addEventListener("load",sendContext);
  document.addEventListener("change",event=>{if(["source-selector","guide-account"].includes(event.target?.id))setTimeout(sendContext,0);});
  window.addEventListener("message",event=>{
    if(event.origin!==helpOrigin||event.source!==frame.contentWindow)return;
    if(event.data?.type==="focus-help-ready"){sendContext();return;}
    if(event.data?.type==="focus-help-close"){dialog.close();return;}
    if(event.data?.type!=="focus-help-apply")return;
    const context=snapshot(),active=workspace();if(context.contextId!==event.data.contextId)return;
    for(const update of event.data.updates||[]){const field=update.field;if(!Object.hasOwn(context.editableFields,field))continue;
      if(field.startsWith("intake_")){const label=context.editableFields[field].intakeLabel;const button=Array.from(document.querySelectorAll("#guide-intake [data-intake-field]")).find(button=>button.dataset.intakeField===label);if(button){button.closest("details").open=true;button.click();const input=button.closest(".guide-field").querySelector("textarea");if(input){input.value=String(update.value).slice(0,4000);input.dispatchEvent(new Event("input",{bubbles:true}));}}continue;}
      if(field.startsWith("guide_")){const input=document.getElementById(({guide_additional:"guide-additional",guide_answer:"answer",guide_edit_answer:"guide-edit-answer"})[field]);if(input){input.value=String(update.value).slice(0,2000);input.dispatchEvent(new Event("input",{bubbles:true}));}continue;}
      if(!active)continue;let value=update.value;try{value=JSON.parse(value);}catch{ /* Literal strings are expected for simple fields. */ }
      const escaped=CSS.escape(field),strings=active.querySelectorAll(`[data-string="${escaped}"]`),booleans=active.querySelectorAll(`[data-boolean="${escaped}"]`),arrays=active.querySelectorAll(`[data-array="${escaped}"]`),lists=active.querySelectorAll(`[data-list="${escaped}"],[data-custom-array="${escaped}"]`);
      strings.forEach(input=>{const text=String(value??"");if(input.tagName==="SELECT"&&!Array.from(input.options).some(option=>option.value===text)){const option=document.createElement("option");option.value=text;option.textContent=text;input.append(option);}input.value=text;input.dispatchEvent(new Event("input",{bubbles:true}));});
      booleans.forEach(input=>{input.checked=value===true||value==="true";input.dispatchEvent(new Event("input",{bubbles:true}));});
      const selected=Array.isArray(value)?value.map(String):String(value??"").split(/[,\n]+/).map(v=>v.trim()).filter(Boolean),known=Array.from(arrays).map(input=>input.value);
      arrays.forEach(input=>{input.checked=selected.includes(input.value);input.dispatchEvent(new Event("input",{bubbles:true}));});lists.forEach(input=>{input.value=(input.dataset.customArray?selected.filter(v=>!known.includes(v)):selected).join(input.dataset.list?"\n":", ");input.dispatchEvent(new Event("input",{bubbles:true}));});
    }
    const message=document.querySelector("#scrape-message");if(message)message.textContent="Cambios del asistente aplicados al borrador. Revisa la configuración antes de guardarla o iniciar una búsqueda.";
    sendContext();
  });
})();
