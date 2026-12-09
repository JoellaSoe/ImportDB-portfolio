const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createShipment}=require('../current_app/static/js/fba-new.js');
const {createShipmentWorkspace,FBA_DESTINATIONS}=require('../current_app/static/js/fba-workspace.js');
const DE=FBA_DESTINATIONS[0][0], FR=FBA_DESTINATIONS[1][0], ES=FBA_DESTINATIONS[2][0];
function memory(){const values=new Map();return {getItem:k=>values.get(k)||null,setItem:(k,v)=>values.set(k,v)};}
function manager(extra={}){let sequence=0;return createShipmentWorkspace({factory:createShipment,uuid:()=>`job-${++sequence}`,userId:'test',...extra});}
function source(ws){const j=ws.active();j.destinationCountry=DE;j.shipmentItems=[{sellerSku:'source',title:'Toy',prepType:'BOX',qty:2,amountCarton:6,quantity:12}];j.boxes=[{sku:'source',title:'Toy',count:2,units:6,length:60,width:40,height:30,weight:5}];j.individualBoxes=j.boxes.map(b=>({...b}));j.stage=1;return j;}
const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setImmediate(r));};

test('switching drafts leaves a running shipment isolated',async()=>{
  const ws=manager(), a=source(ws);let release;
  a.send=async()=>{await new Promise(r=>release=r);a.stage=4;};
  ws.enqueue(a,'send');const b=ws.newShipment();b.destinationCountry=FR;
  assert.equal(ws.active().id,b.id);assert.equal(a.busy,true);assert.equal(b.busy,false);
  release();await settle();assert.equal(a.stage,4);assert.equal(ws.active().id,b.id);
});

test('clone batch uses only selected destinations and deduplicates clicks',async()=>{
  const factory=()=>{const j=createShipment();j.cloneAndSend=async()=>{j.stage=4;};return j;};
  const ws=manager({factory}), a=source(ws);
  const children=ws.cloneTo(a,[FR,FR,ES,DE]);assert.equal(children.length,2);
  assert.deepEqual(children.map(j=>j.destinationCountry),[FR,ES]);
  assert.equal(children[0].cloneSource.boxes[0].weight,5);
  a.boxes[0].weight=10;assert.equal(children[0].cloneSource.boxes[0].weight,5);
  await settle();ws.cloneTo(a,[FR]);assert.equal(ws.jobs.length,3);
});

test('queue limits parallel shipments and keeps the next one queued',async()=>{
  const ws=manager(), releases=[];const jobs=[source(ws),ws.newShipment(),ws.newShipment()];
  for(const j of jobs)j.send=async()=>{await new Promise(r=>releases.push(r));j.stage=4;};
  for(const j of jobs)ws.enqueue(j,'send');
  assert.equal(ws.running,2);assert.equal(jobs[2].queued,true);
  releases.shift()();await settle();assert.equal(releases.length,2);
  for(const release of releases)release();await settle();assert.equal(ws.running,0);
});

test('reload restores known operations paused without creating another plan',()=>{
  const storage=memory(),ws=manager({storage}),a=source(ws);
  a.planId='existing';a.checkpoints.create={id:'op',done:false};a.retryAction='send';ws.touch(a);
  const restored=manager({storage}).active();
  assert.equal(restored.planId,'existing');assert.equal(restored.checkpoints.create.id,'op');
  assert.equal(restored.busy,false);assert.equal(restored.paused,true);
});

test('reload blocks an interrupted mutation with an unknown result',()=>{
  const storage=memory(),ws=manager({storage}),a=source(ws);
  a.pendingMutation={url:'/api/inbound-plan',method:'POST'};ws.touch(a);
  const restored=manager({storage}).active();assert.equal(restored.uncertain,true);
  assert.match(restored.error,/interrupted/);
});

test('newer cross-tab checkpoints replace stale snapshots before sending',async()=>{
  const storage=memory(),journal=memory(),ws=manager({storage,journal}),a=source(ws);ws.touch(a);
  const other=manager({storage,journal}), stale=other.active();
  a.planId='confirmed-plan';a.stage=4;ws.touch(a);
  // Editing a copied draft must not outrank an already accepted Amazon plan.
  stale.updatedAt=a.updatedAt+1000;
  let sends=0;stale.send=async()=>{sends++;};other.enqueue(stale,'send');await settle();
  assert.equal(sends,0);assert.equal(stale.planId,'confirmed-plan');assert.equal(stale.stage,4);
});

test('a tab that cannot obtain the shipment lock never sends requests',async()=>{
  const locks={request:async(_name,_options,fn)=>fn(null)};
  const ws=manager({locks}),a=source(ws);let sends=0;a.send=async()=>{sends++;};
  ws.enqueue(a,'send');await settle();assert.equal(sends,0);assert.match(a.error,/another tab/);
});

test('editing an accepted shipment creates a fresh revision without cancelling yet',()=>{
  const ws=manager(),a=source(ws);a.planId='original';a.stage=4;
  const edited=ws.edit(a);assert.equal(edited.replacePlanId,'original');assert.equal(edited.planId,null);
  assert.deepEqual(edited.checkpoints,{});assert.equal(a.cancelled,undefined);
  edited.shipmentItems[0].qty=3;assert.equal(a.shipmentItems[0].qty,2);
  assert.equal(ws.edit(a).id,edited.id);
});

test('back to products reopens a failed packing step in place and preserves quantities and measurements',async()=>{
  const storage=memory(),ws=manager({storage}),a=source(ws);
  a.planId='old-plan';a.error='Invalid box';a.checkpoints={create:{id:'create',done:true},packingInfo:{id:'packing',done:true}};
  a.packingOption={packingOptionId:'old'};a.groups=[{id:'old-group'}];a.boxes[0].groupId='old-group';a.amazonResponse={operationStatus:'FAILED'};
  a.shipments=[{id:'old-shipment'}];
  const before=JSON.parse(JSON.stringify(a.shipmentItems)),id=a.id,label=a.label;
  assert.equal(await ws.backToProducts(a),true);
  assert.equal(ws.jobs.length,1);assert.equal(a.id,id);assert.equal(a.label,label);assert.equal(a.stage,0);
  assert.deepEqual(a.shipmentItems,before);assert.equal(a.boxes[0].weight,5);assert.equal(a.boxes[0].groupId,undefined);
  assert.equal(a.planId,null);assert.equal(a.replacePlanId,'old-plan');assert.deepEqual(a.checkpoints,{});
  assert.equal(ws.canRemove(a),false);
  assert.equal(a.error,'');assert.equal(a.packingOption,null);assert.deepEqual(a.groups,[]);assert.deepEqual(a.shipments,[]);
  const restored=manager({storage}).active();assert.equal(restored.replacePlanId,'old-plan');assert.equal(restored.stage,0);
  assert.deepEqual(restored.shipmentItems,before);
});

test('sending edited products cancels and syncs the old plan before creating the new one',async()=>{
  const ws=manager(),a=source(ws),events=[];a.planId='old-plan';a.error='Invalid product';
  await ws.backToProducts(a);
  a.shipmentItems[0].qty=3;a.shipmentItems[0].quantity=18;
  a.request=async(url)=>{assert.equal(url,'/api/box-specs');return {specs:{source:{cartonType:'Klein',unitWeight:100}}};};
  await a.prepareDraft();assert.equal(a.stage,1);assert.equal(a.boxes[0].count,3);
  a.operation=async(key,url)=>{assert.equal(key,'cancelOriginal');assert.match(url,/old-plan/);events.push('cancel');return {};};
  a.request=async(url)=>{assert.match(url,/old-plan\/sync-cancellation/);events.push('sync');return {};};
  a.prepare=async()=>{events.push('create');assert.equal(a.shipmentItems[0].quantity,18);assert.equal(a.planId,null);a.planId='new-plan';};
  a.assignMixedGroups=()=>{};a.pack=async()=>{events.push('pack');a.stage=4;};
  await a.send();assert.deepEqual(events,['cancel','sync','create','pack']);assert.equal(ws.jobs.length,1);
});

test('going back again preserves cancellation progress for the previous plan',async()=>{
  const ws=manager(),a=source(ws);a.planId='old-plan';await ws.backToProducts(a);
  a.stage=1;a.replacementCancelled=true;a.checkpoints={cancelOriginal:{id:'cancel',done:true},cancellationSynced:{done:true}};
  await ws.backToProducts(a);
  assert.equal(a.replacePlanId,'old-plan');assert.equal(a.replacementCancelled,true);
  assert.equal(a.checkpoints.cancelOriginal.id,'cancel');assert.equal(a.checkpoints.cancellationSynced.done,true);
});

test('an old explicitly failed create can be reopened without treating a lost response as a known failure',async()=>{
  const ws=manager(),a=source(ws);a.planId='rejected-plan';a.uncertain=true;
  a.checkpoints.create={id:'failed-create',done:false};
  assert.equal(await ws.backToProducts(a),false);
  a.amazonResponse={operation:'createInboundPlan',operationId:'failed-create',operationStatus:'FAILED'};
  assert.equal(await ws.backToProducts(a),true);assert.equal(a.uncertain,false);
  assert.equal(a.replaceFailedCreateOperationId,'failed-create');assert.equal(a.replacePlanId,'rejected-plan');
});

test('unresolved mutations and active or completed shipments cannot be reset into editable drafts',async()=>{
  for(const values of [{pendingMutation:{url:'/packing'}},{busy:true},{queued:true},{uncertain:true},{stage:4},{cancelled:true}]){
    const ws=manager(),a=source(ws);a.planId='existing';Object.assign(a,values);
    assert.equal(await ws.backToProducts(a),false);assert.equal(a.planId,'existing');assert.equal(a.replacePlanId,null);
  }
});

test('back to products respects the shipment lock held by another tab',async()=>{
  const locks={request:async(_name,_options,fn)=>fn(null)};
  const ws=manager({locks}),a=source(ws);a.planId='existing';
  assert.equal(await ws.backToProducts(a),false);assert.equal(a.planId,'existing');assert.match(a.error,/another tab/);
});

test('a stale tab cannot resume the old plan after another tab reopens products',async()=>{
  const storage=memory(),journal=memory(),ws=manager({storage,journal}),a=source(ws);a.planId='old-plan';ws.touch(a);
  const other=manager({storage,journal}),stale=other.active();let sends=0;stale.send=async()=>{sends++;};
  await ws.backToProducts(a);other.enqueue(stale,'send');await settle();
  assert.equal(sends,0);assert.equal(stale.planId,null);assert.equal(stale.replacePlanId,'old-plan');assert.equal(stale.stage,0);
});

test('the actual boxes screen exposes a working Back to products button after an Amazon error',async()=>{
  const vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
  const storage=memory(),journal=memory(),saved=manager({storage,journal}),a=source(saved);
  a.planId='old-plan';a.error='Invalid box';saved.touch(a);
  const listeners={},elements=Object.fromEntries(['#fba-stage','#fba-feedback','#fba-sidebar','#fba-clone-panel'].map(id=>[id,{innerHTML:''}]));
  const root={dataset:{user:'test',canReplace:'true'},querySelector:id=>elements[id],addEventListener:(name,fn)=>{listeners[name]=fn;}};
  const context=vm.createContext({URLSearchParams,clearTimeout,setTimeout,crypto:require('node:crypto').webcrypto,
    window:{sessionStorage:storage,localStorage:journal,location:{search:''},addEventListener:()=>{}},navigator:{}});
  for(const file of ['fba-workspace.js','fba-new.js'])vm.runInContext(fs.readFileSync(path.join(__dirname,'../current_app/static/js',file),'utf8'),context);
  const ws=context.mountShipment(root);
  assert.match(elements['#fba-stage'].innerHTML,/<button[^>]*data-back-to-products>Back to products<\/button>/);
  const button={disabled:false,dataset:{},hasAttribute:name=>name==='data-back-to-products'};
  await listeners.click({target:{closest:()=>button}});
  assert.equal(ws.jobs.length,1);assert.equal(ws.active().id,a.id);assert.equal(ws.active().stage,0);
  assert.match(elements['#fba-stage'].innerHTML,/1\. Destination &amp; products/);
  assert.doesNotMatch(elements['#fba-stage'].innerHTML,/<fieldset disabled/);
  assert.match(elements['#fba-stage'].innerHTML,/Toy/);assert.equal(ws.active().shipmentItems[0].quantity,12);
});

test('an unresolved destination clone cannot reuse source SKUs when edited manually',()=>{
  const ws=manager(),a=source(ws),child=ws.make({cloneSource:ws.blueprint(a),shipmentItems:a.shipmentItems.map(i=>({...i})),destinationCountry:FR});
  ws.jobs.push(child);ws.edit(child);assert.deepEqual(child.shipmentItems,[]);assert.equal(child.cloneSource,null);
});

test('replacement confirmation marks the original entry replaced',()=>{
  const ws=manager(),a=source(ws);a.planId='old';a.stage=4;
  const edited=ws.edit(a);edited.replacementCancelled=true;ws.touch(edited);
  assert.equal(a.cancelled,true);assert.equal(a.replacedBy,edited.id);assert.equal(ws.status(a),'Replaced');
});

test('country cloning maps SKUs before any plan is created and preserves physical boxes',async()=>{
  const app=createShipment();app.destinationCountry=FR;
  app.cloneSource={country:DE,items:[{sellerSku:'old',title:'Toy',qty:2,quantity:12,prepType:'BOX',amountCarton:6}],boxes:[{sku:'old',title:'Toy',count:2,units:6,length:60,width:40,height:30,weight:5}],individualBoxes:[],packingMode:'separate'};
  app.request=async()=>({items:[{sourceSku:'old',listing:{sellerSku:'french',title:'Toy FR',amountCarton:8}}]});
  app.send=async()=>{};await app.cloneAndSend();
  assert.equal(app.shipmentItems[0].sellerSku,'french');assert.equal(app.shipmentItems[0].quantity,12);
  assert.equal(app.boxes[0].sku,'french');assert.equal(app.boxes[0].units,6);assert.equal(app.boxes[0].weight,5);
});

test('replacement waits for cancellation and database sync before creating a plan',async()=>{
  const app=createShipment(),events=[];app.replacePlanId='old';
  app.validateDraftBoxes=()=>{};app.operation=async()=>events.push('cancel');
  app.request=async()=>events.push('sync');app.prepare=async()=>events.push('create');
  app.assignMixedGroups=()=>{};app.pack=async()=>events.push('send');
  await app.send();assert.deepEqual(events,['cancel','sync','create','send']);
});

test('Amazon operation names do not hide top-level SUCCESS',async()=>{
  const app=createShipment();app.request=async()=>({operation:'createInboundPlan',operationStatus:'SUCCESS'});
  await app.pollOperation('op');assert.equal(app.amazonResponse.operationStatus,'SUCCESS');
});

test('a blocked tab does not overwrite the lock owner’s operation journal',async()=>{
  const storage=memory(),journal=memory(),locks={request:async(_name,_options,fn)=>fn(null)};
  const ws=manager({storage,journal}),a=source(ws);a.planId='existing';a.checkpoints.create={id:'owner-op',done:false};ws.touch(a);
  const blocked=manager({storage,journal,locks}),copy=blocked.active();blocked.enqueue(copy,'send');await settle();
  const snapshot=JSON.parse(journal.getItem(`fba-workspace-v1-test:job:${a.id}`));
  assert.equal(snapshot.checkpoints.create.id,'owner-op');assert.equal(snapshot.error,'');
});

test('resume preserves accepted transport choices without generating another quote',async()=>{
  const app=createShipment();app.readyDate='2000-01-01';app.checkpoints.transportConfirmation={id:'accepted',done:false};
  app.request=async()=>{throw new Error('Should not regenerate options');};
  await app.quote();assert.equal(app.stage,3);assert.equal(app.readyDate,'2000-01-01');
});

test('new shipments prepare mixed boxes by default',async()=>{
  const app=createShipment();app.destinationCountry=DE;
  app.shipmentItems=[{sellerSku:'sku',title:'Toy',qty:1,quantity:6,prepType:'BOX',amountCarton:6}];
  app.request=async()=>({specs:{sku:{cartonType:'Klein',unitWeight:100}}});
  await app.prepareDraft();
  assert.equal(app.packingMode,'mixed');assert.equal(app.boxes.length,1);
  assert.equal(app.boxes[0].contents,undefined);assert.equal(app.boxes[0].count,1);assert.equal(app.boxes[0].units,6);
  assert.equal(app.boxes[0].weight,1.6);
  await app.prepareDraft();
  assert.equal(app.packingMode,'mixed');
  assert.equal(app.boxes[0].count,1);assert.equal(app.boxes[0].units,6);
  app.shipmentItems[0].qty=2;app.shipmentItems[0].quantity=12;
  await app.prepareDraft();
  assert.equal(app.packingMode,'mixed');
  assert.equal(app.boxes[0].count,2);assert.equal(app.boxes[0].units,6);
  assert.equal(app.boxes[0].weight,1.6);
});

test('missing clone route resolves destination listings through the existing endpoint before sending',async()=>{
  const app=createShipment();app.destinationCountry=FR;
  app.cloneSource={country:DE,items:[{sellerSku:'old',asin:'ASIN',productId:42,title:'Toy',qty:2,quantity:12,prepType:'BOX',amountCarton:6}],boxes:[{sku:'old',count:2,units:6,length:60,width:40,height:30,weight:5}],individualBoxes:[],packingMode:'separate'};
  const calls=[];
  app.request=async url=>{
    calls.push(url);
    if(url==='/api/fba-new/clone-listings')throw Object.assign(new Error('404'),{status:404,missingEndpoint:true});
    assert.equal(url,`/api/get_listings?marketplaceId=${FR}&productId=42`);
    return [{sellerSku:'amzn.gr.generated',asin:'ASIN',viable:true},{sellerSku:'new',asin:'ASIN',viable:true,amountCarton:8}];
  };
  app.send=async()=>calls.push('send');
  await app.cloneAndSend();
  assert.equal(app.shipmentItems[0].sellerSku,'new');assert.equal(app.shipmentItems[0].amountCarton,6);
  assert.equal(app.boxes[0].sku,'new');assert.equal(app.boxes[0].weight,5);
  assert.equal(calls.at(-1),'send');
});

test('clone fallback stops ambiguous or wrong-ASIN listings before creating a plan',async()=>{
  const app=createShipment();app.destinationCountry=FR;
  const item={sellerSku:'old',asin:'ASIN',productId:42,title:'Toy'};
  let rows=[{sellerSku:'a',asin:'ASIN',viable:true},{sellerSku:'b',asin:'ASIN',viable:true}];
  app.request=async url=>{
    if(url==='/api/fba-new/clone-listings')throw Object.assign(new Error('404'),{missingEndpoint:true});
    return rows;
  };
  await assert.rejects(app.resolveCloneItems({country:DE},[item]),/Several eligible SKUs/);
  rows=[{sellerSku:'a',asin:'OTHER',viable:true}];
  await assert.rejects(app.resolveCloneItems({country:DE},[item]),/No eligible listing/);
});

test('structured clone endpoint failures do not trigger compatibility fallback',async()=>{
  const app=createShipment();let calls=0;
  app.request=async()=>{calls++;throw Object.assign(new Error('Amazon listing unavailable'),{status:404,missingEndpoint:false});};
  await assert.rejects(app.resolveCloneItems({country:DE},[{productId:42}]),/Amazon listing unavailable/);
  assert.equal(calls,1);
});

test('mixed loose-unit gross weight includes only that box contents and one packaging tare',async()=>{
  const app=createShipment();app.destinationCountry=DE;
  app.shipmentItems=[{sellerSku:'a',qty:12,quantity:12,prepType:'UNIT'},{sellerSku:'b',qty:3,quantity:3,prepType:'UNIT'}];
  app.request=async()=>({specs:{a:{cartonType:'Klein',unitWeight:100},b:{cartonType:'Slide',unitWeight:200}}});
  await app.prepareDraft();assert.equal(app.boxes[0].weight,2.8);
  app.boxes[0].weight=3.25;await app.prepareDraft();assert.equal(app.boxes[0].weight,3.25);
  app.boxes[0].weight=0;await app.prepareDraft();assert.equal(app.boxes[0].weight,2.8);
});

test('missing unit weights do not produce a misleading partial mixed gross weight',async()=>{
  const app=createShipment();app.destinationCountry=DE;
  app.shipmentItems=[{sellerSku:'a',qty:6,quantity:6,prepType:'UNIT'},{sellerSku:'b',qty:1,quantity:1,prepType:'UNIT'}];
  app.request=async()=>({specs:{a:{cartonType:'Klein',unitWeight:100},b:{cartonType:'Slide',unitWeight:null}}});
  await app.prepareDraft();assert.equal(app.boxes[0].weight,0);
  assert.throws(()=>app.validateDraftBoxes(),/positive box specifications/);
});

test('new drafts default to Germany and round Amazon suggestions to full cartons',()=>{
  const ws=manager();assert.equal(ws.active().destinationCountry,DE);
  const next=ws.newShipment();assert.equal(next.destinationCountry,DE);
  const item={prepType:'BOX',qty:1,amountCarton:18,suggestion:{quantity:45,snapshotDate:next.today}};
  next.useSuggestion(item);assert.equal(item.qty,3);
  item.prepType='UNIT';next.useSuggestion(item);assert.equal(item.qty,45);
  item.suggestion.quantity=0;next.useSuggestion(item);assert.equal(item.qty,45);
});

test('selected planning suggestions import as editable drafts and never send automatically',()=>{
  const storage=memory(),ws=manager({storage}),draft=source(manager());
  const batch={createdAt:Date.now()/1000,drafts:[{label:'Suggested',destinationCountry:DE,
    shipmentItems:draft.shipmentItems,boxes:draft.boxes,individualBoxes:draft.individualBoxes,packingMode:'separate'}]};
  const imported=ws.importPlanning(batch,'batch');
  assert.equal(imported.length,1);assert.equal(ws.queue.length,0);assert.equal(ws.running,0);
  assert.equal(imported[0].stage,1);assert.equal(imported[0].planId,null);
  assert.equal(ws.importPlanning(batch,'batch')[0].id,imported[0].id);
  const restored=manager({storage});assert.equal(restored.importPlanning(null,'batch').length,1);
  assert.equal(restored.jobs.filter(j=>j.planningBatch==='batch').length,1);
  imported[0].boxes[0].weight=6;assert.equal(batch.drafts[0].boxes[0].weight,5);
});

test('expired planning suggestions cannot partially create workspace drafts',()=>{
  const ws=manager(),before=ws.jobs.length;
  assert.throws(()=>ws.importPlanning({createdAt:0,drafts:[{}]},'expired'),/expired/);
  assert.equal(ws.jobs.length,before);
});

test('Amazon suggestions use the nearest carton count rather than always rounding up',()=>{
  const app=createShipment();
  const item={prepType:'BOX',qty:1,amountCarton:88,suggestion:{quantity:357,snapshotDate:app.today}};
  app.useSuggestion(item);assert.equal(item.qty,4);assert.equal(item.qty*item.amountCarton,352);
  item.suggestion.quantity=420;app.useSuggestion(item);assert.equal(item.qty,5);
  item.suggestion.quantity=1;app.useSuggestion(item);assert.equal(item.qty,1);
});

test('three full cartons stay three ten-kilo boxes in the Amazon payload',async()=>{
  const app=createShipment();
  app.shipmentItems=[{sellerSku:'a',title:'Toy',qty:3,quantity:54,prepType:'BOX',amountCarton:18}];
  app.request=async()=>({specs:{a:{cartonType:'Klein',unitWeight:500}}});
  await app.prepareDraft();
  assert.equal(app.boxes.length,1);assert.equal(app.boxes[0].count,3);
  assert.equal(app.boxes[0].units,18);assert.equal(app.boxes[0].weight,10);
  app.groups=[{id:'group',items:[{msku:'a',quantity:54}]}];
  const box=app.packingPayload().packageGroupings[0].boxes[0];
  assert.equal(box.quantity,3);assert.equal(box.weight.value,10);assert.equal(box.items[0].quantity,18);
  app.boxes[0].weight=10.5;app.shipmentItems[0].qty=4;app.shipmentItems[0].quantity=72;
  await app.prepareDraft();assert.equal(app.boxes[0].count,4);assert.equal(app.boxes[0].weight,10.5);
});

test('reopening a draft fills missing Slide dimensions and uses its recorded carton weight per box',async()=>{
  const app=createShipment();
  app.shipmentItems=[{sellerSku:'8I-CAQ1-N9PZ',title:'Goo Jit Zu',qty:3,quantity:96,prepType:'BOX',amountCarton:32}];
  app.boxes=[{sku:'8I-CAQ1-N9PZ',count:3,units:32,length:0,width:0,height:0,weight:0}];
  app.request=async()=>({specs:{'8I-CAQ1-N9PZ':{cartonType:'Slide',unitWeight:556,amountCarton:32,weightCarton:20000}}});
  await app.prepareDraft();
  const box=app.boxes[0];
  assert.deepEqual([box.length,box.width,box.height,box.weight,box.count,box.units],[60,35,34.5,20,3,32]);
  app.groups=[{id:'group',items:[{msku:box.sku,quantity:96}]}];
  const payload=app.packingPayload().packageGroupings[0].boxes[0];
  assert.equal(payload.weight.value,20);assert.equal(payload.quantity,3);
  box.weight=19.5;box.length=62;
  await app.prepareDraft();assert.equal(app.boxes[0].weight,19.5);assert.equal(app.boxes[0].length,62);
});

test('a recorded full-carton weight does not apply to loose units or a different units-per-box count',async()=>{
  const app=createShipment();
  const spec={cartonType:'Slide',unitWeight:556,amountCarton:32,weightCarton:20000};
  app.request=async()=>({specs:{a:spec}});
  app.shipmentItems=[{sellerSku:'a',qty:16,quantity:16,prepType:'UNIT'}];
  await app.prepareDraft();assert.equal(app.boxes[0].weight,9.7);
  app.shipmentItems=[{sellerSku:'a',qty:1,quantity:32,prepType:'BOX',amountCarton:32}];
  app.boxes=[{sku:'a',count:2,units:16,length:60,width:35,height:34.5,weight:0}];app.individualBoxes=[];
  await app.prepareDraft();assert.equal(app.boxes[0].count,2);assert.equal(app.boxes[0].weight,9.7);
});

test('reopening mixed loose units repairs missing dimensions while preserving measured fields',async()=>{
  const app=createShipment();
  app.shipmentItems=[{sellerSku:'a',qty:3,quantity:3,prepType:'UNIT'}];
  app.request=async()=>({specs:{a:{cartonType:'Slide',unitWeight:556,amountCarton:32,weightCarton:20000}}});
  await app.prepareDraft();
  Object.assign(app.boxes[0],{length:0,width:37,height:0,weight:0});
  await app.prepareDraft();
  assert.deepEqual([app.boxes[0].length,app.boxes[0].width,app.boxes[0].height,app.boxes[0].weight],[60,37,34.5,2.47]);
});

test('full cartons are kept separate from a mixed loose-unit box',async()=>{
  const app=createShipment();
  app.shipmentItems=[{sellerSku:'a',qty:3,quantity:54,prepType:'BOX',amountCarton:18},
    {sellerSku:'b',qty:3,quantity:3,prepType:'UNIT'},{sellerSku:'c',qty:2,quantity:2,prepType:'UNIT'}];
  app.request=async()=>({specs:{a:{cartonType:'Klein',unitWeight:500},b:{cartonType:'Slide',unitWeight:200},c:{cartonType:'Slide',unitWeight:100}}});
  await app.prepareDraft();assert.equal(app.boxes.length,2);
  assert.equal(app.boxes[0].count,3);assert.equal(app.boxes[0].weight,10);
  assert.equal(app.boxes[1].count,1);assert.equal(app.boxes[1].weight,1.6);
  assert.deepEqual(app.boxes[1].contents,[{msku:'b',quantity:3},{msku:'c',quantity:2}]);
  app.validateDraftBoxes();
});

test('reopening a legacy aggregated draft rebuilds full cartons per physical box',async()=>{
  const app=createShipment();
  app.shipmentItems=[{sellerSku:'a',qty:3,quantity:54,prepType:'BOX',amountCarton:18}];
  app.boxes=[{sku:'mixed-draft',count:1,units:54,weight:28,contents:[{msku:'a',quantity:54}]}];
  app.request=async()=>({specs:{a:{cartonType:'Klein',unitWeight:500}}});
  await app.prepareDraft();assert.equal(app.boxes[0].count,3);assert.equal(app.boxes[0].weight,10);
});

test('destination listing lookup uses the latest report without requiring it to be yesterday',async()=>{
  const app=createShipment();
  Object.defineProperty(app,'today',{get:()=> '2026-10-12'});
  app.request=async url=>url.startsWith('/api/get_listings') ? [{sellerSku:'toy',title:'Toy',amountCarton:18,viable:true}] :
    {snapshotDate:'2026-10-12',status:'ready',items:{toy:{quantity:45,shipDate:'2026-10-18'}}};
  await app.fetchListings(42);
  assert.equal(app.listings[0].suggestion.quantity,45);assert.equal(app.listings[0].qty,1);
  assert.match(app.suggestionStatus,/2026-10-12/);
  assert.equal(app.hasSuggestion(app.listings[0]),true);
  Object.defineProperty(app,'today',{get:()=> '2026-10-13'});
  assert.equal(app.hasSuggestion(app.listings[0]),true);
  app.useSuggestion(app.listings[0]);assert.equal(app.listings[0].qty,3);
});

test('missing suggestion endpoint leaves product search usable',async()=>{
  const app=createShipment();
  app.request=async url=>{if(url.startsWith('/api/get_listings'))return [{sellerSku:'toy',amountCarton:18,viable:true}];throw new Error('404');};
  await app.fetchListings(42);assert.equal(app.listings.length,1);assert.equal(app.error,'');
  assert.match(app.suggestionStatus,/unavailable/);
});
