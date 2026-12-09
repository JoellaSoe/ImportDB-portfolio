const fs = require('fs'), vm = require('vm'), assert = require('assert');
async function run(choice, multipart=false) {
  const calls=[]; let dialog, notice; let focused=false, selected=false;
  const quantity={insertAdjacentElement(where,el){notice=el;},focus(){focused=true;},select(){selected=true;}};
  const origin={closest(){return {querySelector(){return multipart?null:quantity;}};}};
  const shortage={status:409,clone:()=>({json:async()=>({code:'IMPORTTOYS_SHORTAGE',items:[{needed_units:12,available_units:5,products:[{asin:'TEST'}]}]})})};
  const success={status:200};
  const context={FormData,fetch:async(url,opt)=>{calls.push(opt);return calls.length===1?shortage:success;},document:{activeElement:origin,getElementById(){return null;},querySelector(){return null;},
    createElement(tag){return {tag,style:{},events:{},setAttribute(){},scrollIntoView(){},addEventListener(n,f){this.events[n]=f;},append(...nodes){this.nodes=nodes;},close(){},remove(){},showModal(){queueMicrotask(()=>{if(choice==='escape')this.events.cancel({preventDefault(){}});else this.nodes[choice==='ignore'?3:2].events.click();});}};},
    body:{appendChild(el){dialog=el;},prepend(el){notice=el;}}
  }};
  vm.createContext(context);vm.runInContext(fs.readFileSync('current_app/static/js/container_stock_warning.js','utf8'),context);
  const original=multipart?new FormData():JSON.stringify({items:12});
  if(multipart){original.append('file','image.xlsx');original.append('csrf_token','token');}
  const result=await context.fetchWithContainerStockWarning('/save',{method:'POST',body:original});
  assert(dialog.nodes[1].textContent.includes('12 stuks'));
  assert.equal(calls.length,choice==='ignore'?2:1);
  assert.equal(result.status,choice==='ignore'?200:409);
  if(choice!=='ignore'){
    assert.equal(result.stockWarningCancelled,true);
    assert(notice.textContent.includes(multipart?'Er is niets geïmporteerd':'niet opgeslagen'));
    if(!multipart){assert(focused && selected);}
  }
  if(choice==='ignore'){
    if(multipart){assert.equal(calls[1].body.get('confirm_importtoys_shortage'),'true');assert.equal(original.get('confirm_importtoys_shortage'),null);assert.equal(calls[1].body.get('csrf_token'),'token');}
    else assert.equal(JSON.parse(calls[1].body).confirm_importtoys_shortage,true);
  }
}
(async()=>{await run('change');await run('escape');await run('ignore');await run('ignore',true);await run('change',true);console.log('PASS: cancellation keeps edits, focuses/selects quantity, gives inline guidance, and sends no retry; confirmed JSON/Excel requests still retry');})();
