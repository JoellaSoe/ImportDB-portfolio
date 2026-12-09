/* Planning creates browser drafts only after the user selects suggestions. */
function planningDraftSelection(root) {
  return {
    ids:[...root.querySelectorAll('[data-planning-row]:checked')].map(c=>c.dataset.planningRow),
    boxIds:[...root.querySelectorAll('[data-planning-box]:checked')].map(c=>c.dataset.planningBox),
    panDestination:root.querySelector('#pan-destination').value,
    skuPreferences:JSON.parse(root.querySelector('#sku-preferences').value)
  };
}
if(typeof module!=='undefined')module.exports={planningDraftSelection};
if(typeof document!=='undefined')document.addEventListener('DOMContentLoaded', () => {
  const root=document.getElementById('fba-planning');
  if(!root)return;
  const destination=root.querySelector('#pan-destination'),button=root.querySelector('#create-planning-drafts');
  const status=root.querySelector('#planning-draft-status');
  const choices=()=>[...root.querySelectorAll('[data-planning-row]')];
  destination.addEventListener('change',()=>{
    const url=new URL(window.location.href);url.searchParams.set('panDestination',destination.value);
    const preferences=JSON.parse(root.querySelector('#sku-preferences').value);
    Object.keys(preferences).filter(key=>key.startsWith('PAN-EU:')).forEach(key=>delete preferences[key]);
    url.searchParams.set('skuPrefs',JSON.stringify(preferences));
    button.disabled=true;status.textContent='Updating the route for shared Pan-EU shipments…';
    window.location.assign(url);
  });
  root.querySelectorAll('[data-sku-preference]').forEach(select=>select.addEventListener('change',()=>{
    const preferences=JSON.parse(root.querySelector('#sku-preferences').value);
    if(select.value)preferences[select.dataset.skuPreference]=select.value;else delete preferences[select.dataset.skuPreference];
    const url=new URL(window.location.href);url.searchParams.set('skuPrefs',JSON.stringify(preferences));url.searchParams.delete('page');
    button.disabled=true;window.location.assign(url);
  }));
  root.querySelector('#select-suggestions').addEventListener('click',()=>{
    choices().forEach(choice=>{choice.checked=!choice.disabled;});
    root.querySelectorAll('[data-planning-box]').forEach(choice=>{choice.checked=true;});
  });
  button.addEventListener('click',async()=>{
    const selection=planningDraftSelection(root),{ids,boxIds}=selection;
    if(!ids.length && !boxIds.length){status.textContent='Select at least one full-carton shipment or mixed box.';return;}
    if(ids.length+boxIds.length>100){status.textContent='Select up to 100 shipments or mixed boxes per batch.';return;}
    button.disabled=true;status.textContent='Checking the latest suggestions and estimating boxes…';
    const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),60000);
    try {
      const response=await fetch('/fba/planning/drafts',{method:'POST',signal:controller.signal,
        headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content},
        body:JSON.stringify(selection)});
      const data=await response.json();if(!response.ok)throw new Error(data.error || 'Could not prepare shipment drafts.');
      const token=crypto.randomUUID();
      window.sessionStorage.setItem(`fba-planning-drafts-${root.dataset.user}-${token}`,JSON.stringify(data));
      window.location.assign(`/shipments/new?planningDraft=${encodeURIComponent(token)}`);
    } catch(error){status.textContent=error.name==='AbortError'?'Preparing drafts timed out. No shipment was sent; try again.':error.message;button.disabled=false;}
    finally{clearTimeout(timeout);}
  });
});
