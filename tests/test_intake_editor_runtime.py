"""Run the actual save handler to check failures retain an editable draft."""
import json
from pathlib import Path
import subprocess


def test_inline_save_retains_position_and_reenables_draft_after_failure():
    source = Path('app/static/prospecting-guide.js').read_text(encoding='utf-8')
    handler = source[source.index('    form.onsubmit = async'):source.index("    button.closest('.guide-field').append(form);")]
    script = r'''
const vm = require('node:vm');
const assert = require('node:assert/strict');
const handler = HANDLER;
(async () => {
  for (const fail of [true, false]) {
    const buttons = [{disabled:false},{disabled:false}];
    const note = {textContent:''}, status = {hidden:true};
    const input = {value:'Salud', disabled:false};
    let resolve, reject, request, position, renders=0, updated=0;
    const pending = new Promise((ok,no) => {resolve=ok;reject=no;});
    const form = {
      querySelector:() => note,
      querySelectorAll:() => buttons,
    };
    const context = vm.createContext({
      form, input, field:{label:'Sectores',value:'Tecnología'},
      button:{focus:() => {}}, busy:false, session:null,
      window:{scrollY:433,scrollTo:value => {position=value.top;}},
      api:(path,method,payload) => {request={path,method,payload};return pending;},
      updateIntakeView:() => {updated++;}, liveText:() => {},
      render:() => {assert.equal(context.busy,false);renders++;},
      applyPortalScope:() => {},
      $:selector => selector==='#guide-intake-status' ? status : {querySelectorAll:() => []},
    });
    vm.runInContext(handler,context);
    const task = form.onsubmit({preventDefault:() => {}});
    assert.equal(input.disabled,true);
    assert.ok(buttons.every(x=>x.disabled));
    assert.equal(request.path,'/intake');
    assert.equal(request.payload.before,'Tecnología');
    assert.equal(request.payload.value,'Salud');
    if(fail)reject(Error('Otra persona cambió este dato.'));
    else resolve({profile:{}});
    await task;
    assert.equal(input.disabled,false);
    assert.ok(buttons.every(x=>!x.disabled));
    assert.equal(input.value,'Salud');
    assert.equal(position,433);
    assert.equal(context.busy,false);
    assert.equal(updated,fail?0:1);
    assert.equal(renders,fail?0:1);
    if(fail)assert.match(note.textContent,/Otra persona/);
  }
})().catch(error=>{console.error(error);process.exit(1);});
'''.replace('HANDLER', json.dumps(handler))
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
