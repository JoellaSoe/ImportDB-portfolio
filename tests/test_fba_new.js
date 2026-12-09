const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createShipment, createProductSearch, escapeShipmentHtml} = require('../current_app/static/js/fba-new.js');

function fixture() {
  const app = createShipment();
  app.destinationCountry = 'DE';
  app.shipmentItems = [
    {sellerSku:'sku-a', title:'Product A', prepType:'BOX', qty:2, amountCarton:6, quantity:12},
    {sellerSku:'sku-b', title:'Product B', prepType:'UNIT', qty:3, quantity:3}
  ];
  app.readyDate = app.tomorrow;
  return app;
}

function mockAPI(app, prefix = 'plan') {
  const calls = [];
  app.request = async (url, method = 'GET', body) => {
    calls.push({url,method,body});
    if (url === '/api/inbound-plan') return {inboundPlanId:prefix,operationId:'create-op'};
    if (url.includes('/operations/')) return {operationStatus:'SUCCESS'};
    if (method === 'POST' && url !== '/api/box-specs') return {operationId:url};
    if (url.endsWith('/packing-options')) return {packingOptions:[{packingOptionId:'pack',packingGroups:['group-a','group-b']}]};
    if (url.includes('group-a/items')) return {items:[{msku:'sku-a',quantity:12,prepOwner:'SELLER'}]};
    if (url.includes('group-b/items')) return {items:[{msku:'sku-b',quantity:3,prepOwner:'NONE'}]};
    if (url === '/api/box-specs') return {specs:{'sku-a':{cartonType:'Klein',unitWeight:100},'sku-b':{cartonType:'Slide',unitWeight:200}}};
    if (url.endsWith('/placementOptions')) return {placementOptions:[{placementOptionId:'placement',shipmentIds:['shipment-a','shipment-b']}]};
    if (url.endsWith('/deliveryWindowOptions')) return {deliveryWindowOptions:[{deliveryWindowOptionId:'window', startDate:`${app.tomorrow}T00:00:00Z`,endDate:`${app.tomorrow}T23:59:59Z`}]};
    if (url.includes('/transportationOptions/')) return {transportationOptionId:url,carrier:{name:'UPS'},shippingSolution:'AMAZON_PARTNERED_CARRIER',quote:{cost:{amount:12,code:'EUR'}}};
    throw new Error(`Unexpected mock request ${url}`);
  };
  app.pause = async () => {};
  return calls;
}

test('complete flow automatically confirms all groups and split shipments', async () => {
  const app = fixture(), calls = mockAPI(app);
  await app.run('prepare','Preparing');
  assert.equal(app.stage,1); assert.equal(app.busy,false); assert.equal(app.boxes.length,2);
  assert.notEqual(app.boxes[0].weight,app.boxes[1].weight);
  await app.run('pack','Packing');
  assert.equal(app.stage,4); assert.equal(app.shipments.length,2);
  const payload = calls.find(c=>c.url.endsWith('/packingInformation')).body;
  assert.equal(payload.packageGroupings.length,2);
  assert.equal(payload.packageGroupings[0].boxes[0].items[0].prepOwner,'SELLER');
  assert.ok(calls.some(c=>c.url.endsWith('/transportationOptions/confirmation')));
  const transport = calls.find(c=>c.url.endsWith('/transportationOptions') && c.method === 'POST').body;
  assert.equal(transport.shipmentTransportationConfigurations.length,2);
  assert.deepEqual(transport.shipmentTransportationConfigurations[0].readyToShipWindow,{start:`${app.tomorrow}T00:00:00Z`});
  assert.equal(app.stage,4);
  assert.equal(calls.find(c=>c.url.endsWith('/transportationOptions/confirmation')).body.transportationSelections.length,2);
  assert.equal(calls.some(c=>c.url.includes('/deliveryWindowOptions')),false);
  const placementIndex=calls.findIndex(c=>c.url.includes('/placement-options/placement/confirmation'));
  assert.ok(calls.findIndex(c=>c.url.includes('/transportationOptions/shipment-b'))<placementIndex);
  assert.match(app.windowLabel(app.shipments[0]),/Amazon schedules delivery/);
});

test('checks other placements for partnered UPS before confirming any warehouse',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;
  app.request=async(url,method,...args)=>{
    if(url.endsWith('/placementOptions') && method!=='POST')return {placementOptions:[
      {placementOptionId:'dtm1',shipmentIds:['unavailable']},
      {placementOptionId:'ber8',shipmentIds:['available']}]};
    if(url.includes('/transportationOptions/unavailable'))throw Object.assign(new Error('No partnered UPS'),{code:'PREFERRED_TRANSPORT_UNAVAILABLE'});
    return original(url,method,...args);
  };
  await app.prepare();await app.pack();
  assert.equal(app.stage,4);assert.equal(app.placement.placementOptionId,'ber8');
  const generations=calls.filter(c=>c.url.endsWith('/transportationOptions') && c.method==='POST');
  assert.deepEqual(generations.map(c=>c.body.placementOptionId),['dtm1','ber8']);
  assert.deepEqual(calls.filter(c=>c.url.includes('/placement-options/') && c.url.endsWith('/confirmation')).map(c=>c.url),['/api/inbound-plan/plan/placement-options/ber8/confirmation']);
  assert.equal(calls.some(c=>c.url.includes('/deliveryWindowOptions')),false);
});

test('no preferred carrier leaves all placements unconfirmed',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;
  app.request=async(url,...args)=>{
    if(url.includes('/transportationOptions/shipment-'))throw Object.assign(new Error('No UPS'),{code:'PREFERRED_TRANSPORT_UNAVAILABLE'});
    return original(url,...args);
  };
  await app.prepare();await assert.rejects(app.pack(),/No UPS/);
  assert.equal(calls.some(c=>c.url.includes('/placement-options/') || c.url.endsWith('/transportationOptions/confirmation')),false);
  assert.equal(app.canReturnToProducts(),true);
});

test('an interrupted transport read retries the same placement and operation',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;let fail=true;
  app.request=async(url,...args)=>{
    if(url.includes('/transportationOptions/shipment-a') && fail){fail=false;throw new Error('Read timed out');}
    return original(url,...args);
  };
  await app.prepare();await assert.rejects(app.pack(),/Read timed out/);
  assert.equal(app.checkpoints.placementConfirmation,undefined);
  const checkpoint=app.checkpoints[app.transportKey()];assert.equal(checkpoint.done,true);
  await app.pack();assert.equal(app.stage,4);
  assert.equal(calls.filter(c=>c.url.endsWith('/transportationOptions') && c.method==='POST').length,1);
});

test('a saved confirmed placement is resumed without selecting another warehouse',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;
  await app.prepare();
  app.placement={placementOptionId:'already-confirmed',shipmentIds:['shipment-a']};
  app.shipments=[{id:'shipment-a',windows:[],windowId:'',option:null}];
  app.checkpoints.placementConfirmation={id:'confirmed',done:true};
  app.request=async(url,method,...args)=>{
    if(url.endsWith('/placementOptions') && method!=='POST')throw new Error('Must not read other placements');
    return original(url,method,...args);
  };
  await app.pack();assert.equal(app.stage,4);
  assert.equal(app.placement.placementOptionId,'already-confirmed');
  assert.equal(calls.some(c=>c.url.includes('/placement-options/')),false);
});

test('separate page instances never share plans or checkpoints', async () => {
  const a = fixture(), b = fixture(); mockAPI(a,'plan-a'); mockAPI(b,'plan-b');
  await Promise.all([a.prepare(),b.prepare()]);
  assert.equal(a.planId,'plan-a'); assert.equal(b.planId,'plan-b');
  a.checkpoints.extra = {done:true}; assert.equal(b.checkpoints.extra,undefined);
  a.boxes[0].weight = 19; assert.notEqual(b.boxes[0].weight,19);
});

test('Amazon plan preparation uses recorded carton specifications when no draft boxes exist',async()=>{
  const app=fixture();mockAPI(app);const original=app.request;
  app.request=async(...args)=>args[0]==='/api/box-specs' ? {specs:{'sku-a':{cartonType:'Slide',unitWeight:556,amountCarton:6,weightCarton:5000}}} : original(...args);
  await app.prepare();
  assert.deepEqual([app.boxes[0].length,app.boxes[0].width,app.boxes[0].height,app.boxes[0].weight,app.boxes[0].count],[60,35,34.5,5,2]);
});

test('a slow operation resumes polling without repeating its POST', async () => {
  const app = fixture(); let posts=0, polls=0;
  app.request = async()=>{posts++;return {operationId:'op'};};
  app.pollOperation = async()=>{if (++polls === 1) throw new Error('Still processing');};
  await assert.rejects(app.operation('packing','/packing'),/processing/);
  await app.operation('packing','/packing'); assert.equal(posts,1); assert.equal(polls,2);
});

test('a failed downstream read resumes the existing plan', async () => {
  const app=fixture(), calls=mockAPI(app), original=app.request; let fail=true;
  app.request=async(...args)=>{if(args[0].endsWith('/packing-options') && args[1] !== 'POST' && fail) {fail=false;throw new Error('Read failed');} return original(...args);};
  await app.run('prepare','Preparing'); assert.match(app.error,/Read failed/);
  await app.retry(); assert.equal(app.stage,1);
  assert.equal(calls.filter(c=>c.url==='/api/inbound-plan').length,1);
});

test('unavailable preferred transport permits fresh quotes on retry without creating or booking a shipment',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;let fail=true;
  app.planId='existing';app.placement={placementOptionId:'placement'};
  app.shipments=[{id:'shipment-a',windowId:'window',windows:[{deliveryWindowOptionId:'window',startDate:app.tomorrow,endDate:app.tomorrow}],option:null}];
  app.request=async(url,...args)=>{
    if(url.includes('/transportationOptions/shipment-a') && fail){fail=false;const error=new Error('No partnered UPS');error.code='PREFERRED_TRANSPORT_UNAVAILABLE';throw error;}
    return original(url,...args);
  };
  await assert.rejects(app.quote(),/No partnered UPS/);
  assert.equal(app.checkpoints[app.transportKey()],undefined);assert.equal(app.planId,'existing');
  assert.equal(calls.filter(c=>c.method==='POST').length,1);
  await app.quote();assert.equal(app.stage,3);
  assert.equal(calls.filter(c=>c.url.endsWith('/transportationOptions') && c.method==='POST').length,2);
  assert.equal(calls.some(c=>c.url==='/api/inbound-plan' || c.url.endsWith('/confirmation')),false);
});

test('an ordinary option read error retains the generated quote operation',async()=>{
  const app=fixture();app.planId='existing';app.placement={placementOptionId:'placement'};
  app.shipments=[{id:'shipment',windowId:'window',windows:[{deliveryWindowOptionId:'window',endDate:app.tomorrow}]}];
  app.checkpoints[`transport-${app.readyDate}`]={id:'generated',done:true,data:{operationId:'generated'}};
  app.request=async()=>{throw new Error('Read timed out');};
  await assert.rejects(app.quote(),/Read timed out/);assert.equal(app.checkpoints[`transport-${app.readyDate}`].id,'generated');
});

test('a saved unavailable quote refreshes once during the first retry after reload',async()=>{
  const app=fixture(),calls=mockAPI(app),original=app.request;let missing=true;
  app.planId='existing';app.placement={placementOptionId:'placement'};
  app.shipments=[{id:'shipment-a',windowId:'window',windows:[{deliveryWindowOptionId:'window',endDate:app.tomorrow}]}];
  app.checkpoints[`transport-${app.readyDate}`]={id:'old-quote',done:true,data:{operationId:'old-quote'}};
  app.request=async(url,...args)=>{
    if(url.includes('/transportationOptions/shipment-a') && missing){missing=false;throw Object.assign(new Error('No UPS'),{code:'PREFERRED_TRANSPORT_UNAVAILABLE'});}
    return original(url,...args);
  };
  await app.quote();assert.equal(app.stage,3);
  assert.equal(calls.filter(c=>c.url.endsWith('/transportationOptions') && c.method==='POST').length,1);
  assert.equal(app.planId,'existing');
});

test('structured transport error codes reach the client retry logic',async()=>{
  const app=fixture(),savedFetch=global.fetch,savedDocument=global.document;
  global.document={querySelector:()=>({content:'test-csrf'})};
  global.fetch=async()=>({ok:false,status:409,json:async()=>({error:'No partnered UPS',code:'PREFERRED_TRANSPORT_UNAVAILABLE'})});
  try {await assert.rejects(app.request('/transport-options'),e=>e.code==='PREFERRED_TRANSPORT_UNAVAILABLE' && e.status===409);}
  finally {global.fetch=savedFetch;if(savedDocument===undefined)delete global.document;else global.document=savedDocument;}
});

test('rapid clicks cannot start duplicate workflow actions', async()=>{
  const app=fixture(); let release, count=0;
  app.prepare=async()=>{count++;await new Promise(r=>release=r);};
  const pending=app.run('prepare','Prepare'); await app.run('prepare','Prepare');
  assert.equal(count,1); release(); await pending;
});

test('stale product search cannot overwrite a newer result', async()=>{
  const app=fixture(); let resolveOld;
  app.request=url=>url.includes('productId=1') ? new Promise(r=>resolveOld=r) : Promise.resolve([{viable:true,sellerSku:'new',amountCarton:6}]);
  const old=app.fetchListings(1); await app.fetchListings(2);
  resolveOld([{viable:true,sellerSku:'old'}]); await old;
  assert.equal(app.listings[0].sellerSku,'new'); assert.equal(app.loadingListings,false);
});

test('invalid and duplicate quantities cannot enter a plan', ()=>{
  const app=createShipment(), item={sellerSku:'x',title:'x',prepType:'BOX',amountCarton:6,qty:-2};
  app.addToShipment(item); assert.equal(app.shipmentItems.length,0);
  app.addToShipment({...item,qty:1.5}); assert.equal(app.shipmentItems.length,0);
  app.addToShipment({...item,qty:2}); assert.equal(app.totalUnits,12);
  app.addToShipment({...item,qty:2}); assert.equal(app.shipmentItems.length,1);
});

test('overweight boxes are rejected without altering their reported weight', async()=>{
  const app=fixture(); mockAPI(app); await app.prepare(); app.boxes[0].weight=21;
  assert.throws(()=>app.packingPayload(),/exceeds 20/); assert.equal(app.boxes[0].weight,21);
});

test('split boxes must preserve Amazon quantities', async()=>{
  const app=fixture(); mockAPI(app); await app.prepare();
  app.boxes[0].count=4; app.boxes[0].units=3;
  assert.equal(app.packingPayload().packageGroupings[0].boxes[0].quantity,4);
  app.boxes[0].units=4; assert.throws(()=>app.packingPayload(),/do not match/);
});

test('polling retries transient errors and understands nested operation responses', async()=>{
  const app=fixture(); let calls=0; app.pause=async()=>{};
  app.request=async()=>{if (++calls===1) {const e=new Error('Throttled');e.status=429;throw e;} return {operation:{operationStatus:'SUCCESS'}};};
  await app.pollOperation('op'); assert.equal(calls,2);
});

test('missing and failed operation IDs are surfaced', async()=>{
  const app=fixture(); await assert.rejects(app.pollOperation(null),/no operation ID/);
  app.request=async()=>({operationStatus:'FAILED',operationProblems:[{code:'bad',message:'Invalid boxes'}]});
  await assert.rejects(app.pollOperation('op'),/Invalid boxes/);
});

test('unknown outcome blocks resubmission', async()=>{
  const app=fixture(); let count=0;
  app.prepare=async()=>{count++;const e=new Error('Lost response');e.uncertain=true;throw e;};
  await app.run('prepare','Prepare'); await app.retry(); assert.equal(count,1); assert.equal(app.uncertain,true);
});

test('a terminal create failure remains editable and records its failed operation without another create',async()=>{
  const app=fixture();let creates=0;
  app.request=async(url)=>{
    if(url==='/api/inbound-plan'){creates++;return {inboundPlanId:'rejected',operationId:'rejected-op'};}
    return {operation:'createInboundPlan',operationId:'rejected-op',operationStatus:'FAILED',operationProblems:[{code:'FBA_INB_0465'}]};
  };
  await app.run('prepare','Preparing');
  assert.equal(app.uncertain,false);assert.equal(app.checkpoints.create.failed,true);assert.equal(creates,1);
  assert.equal(app.canReturnToProducts(),true);assert.equal(app.returnToProducts(),true);
  assert.equal(app.replaceFailedCreateOperationId,'rejected-op');assert.equal(app.shipmentItems.length,2);
});

test('replacement can continue after the server verifies a rejected create never became a shipment',async()=>{
  const app=fixture();app.replacePlanId='rejected';app.replaceFailedCreateOperationId='failed-create';
  let creates=0;
  app.validateDraftBoxes=()=>{};
  app.request=async(url,method,body)=>{
    assert.match(url,/cancel-for-replacement/);assert.equal(method,'POST');assert.equal(body.failedCreateOperationId,'failed-create');
    return {replacementReady:true,cancellationSynced:true};
  };
  app.prepare=async()=>{creates++;};app.assignMixedGroups=()=>{};app.pack=async()=>{};
  await app.send();assert.equal(creates,1);assert.equal(app.replacementCancelled,true);assert.equal(app.checkpoints.cancellationSynced.done,true);
});

test('prep classification is polled before creation retry without switching every SKU to SELLER', async()=>{
  const app=fixture(), calls=mockAPI(app), original=app.request; let creates=0;
  app.request=async(url,method,body)=>{
    if(url==='/api/inbound-plan' && ++creates<2) {
      const e=new Error('FBA_INB_0182');e.status=400;throw e;
    }
    return original(url,method,body);
  };
  await app.prepare(); assert.equal(app.prepOwner,'NONE');
  const prepPost=calls.findIndex(c=>c.url==='/api/inbound-prep/resolve');
  const prepPoll=calls.findIndex(c=>decodeURIComponent(c.url).includes('/operations//api/inbound-prep/resolve'));
  const create=calls.findIndex(c=>c.url==='/api/inbound-plan');
  assert.ok(prepPost<prepPoll && prepPoll<create);
  assert.equal(calls[create].body.prepOwner,'NONE');
});

test('mixed packing uses plan owners per SKU rather than stale box or shipment owners',()=>{
  const app=fixture();app.prepOwner='SELLER';
  app.groups=[{id:'g',items:[{msku:'sku-a',quantity:12,prepOwner:'NONE',labelOwner:'SELLER'},
    {msku:'sku-b',quantity:3}]}];
  app.checkpoints.create={data:{itemOwners:{'sku-b':{prepOwner:'SELLER',labelOwner:'NONE'}}}};
  app.boxes=[{sku:'mixed',groupId:'g',count:1,units:15,length:60,width:35,height:35,weight:3,
    contents:[{msku:'sku-a',quantity:12,prepOwner:'SELLER'},{msku:'sku-b',quantity:3,prepOwner:'NONE'}]}];
  const items=app.packingPayload().packageGroupings[0].boxes[0].items;
  assert.deepEqual(items.map(i=>[i.prepOwner,i.labelOwner]),[['NONE','SELLER'],['SELLER','NONE']]);
});

test('pagination gathers all pages and rejects repeated tokens', async()=>{
  const app=fixture(); app.request=async url=>url.includes('?') ? {items:[2]} : {items:[1],pagination:{nextToken:'next'}};
  assert.deepEqual(await app.pages('/items','items'),[1,2]);
  app.request=async()=>({items:[],pagination:{nextToken:'same'}});
  await assert.rejects(app.pages('/items','items'),/repeated/);
});

test('an accepted plan that fails prep is resolved before a replacement plan is created', async()=>{
  const app=fixture(), calls=mockAPI(app), original=app.request; let fail=true;
  app.request=async(url,...args)=>{
    if(url.endsWith('/operations/create-op') && fail) {fail=false;return {operationStatus:'FAILED',operationProblems:[{code:'FBA_INB_0182'}]};}
    return original(url,...args);
  };
  await app.prepare(); assert.equal(app.stage,1);
  assert.equal(calls.filter(c=>c.url==='/api/inbound-plan').length,2);
  assert.ok(app.checkpoints.prep.done);
});

test('a pending prep update is polled before any creation retry', async()=>{
  const app=fixture(), calls=mockAPI(app);
  app.checkpoints.prep={id:'pending-prep',done:false};
  await app.prepare();
  assert.ok(calls[0].url.includes('/operations/pending-prep'));
});

test('mixed products stay within their Amazon group and retain exact quantities', async()=>{
  const app=fixture(); app.shipmentItems[0].prepType='UNIT';app.shipmentItems[0].qty=12;mockAPI(app); await app.prepare();
  app.groups=[{id:'together',items:[{msku:'sku-a',quantity:12},{msku:'sku-b',quantity:3}]}];
  app.packingMode='mixed'; app.setPackingMode();
  assert.equal(app.boxes.length,1); assert.equal(app.boxes[0].weight,2.8);
  app.boxes[0].weight=5;
  const payload=app.packingPayload();
  assert.equal(payload.packageGroupings[0].boxes.length,1);
  assert.deepEqual(payload.packageGroupings[0].boxes[0].items.map(i=>i.quantity),[12,3]);
  app.packingMode='separate'; app.setPackingMode(); assert.equal(app.boxes.length,2);
});

test('suggested mixed boxes split by Amazon packing group with per-box weights and exact totals',()=>{
  const app=fixture();app.shipmentItems.forEach(i=>{i.prepType='UNIT';i.qty=i.quantity;});
  app.individualBoxes=[{sku:'sku-a',unitWeight:100,packagingWeight:1000},{sku:'sku-b',unitWeight:200,packagingWeight:1000}];
  app.groups=[{id:'a',items:[{msku:'sku-a',quantity:12,prepOwner:'NONE'}]},
    {id:'b',items:[{msku:'sku-b',quantity:3,prepOwner:'SELLER'}]}];
  app.boxes=[{sku:'mixed',count:1,units:15,length:60,width:40,height:40,weight:2.8,
    contents:[{msku:'sku-a',quantity:12},{msku:'sku-b',quantity:3}]}];
  app.assignMixedGroups();
  assert.equal(app.boxes.length,2);assert.deepEqual(app.boxes.map(b=>b.weight),[2.2,1.6]);
  const payload=app.packingPayload();assert.equal(payload.packageGroupings.length,2);
  assert.deepEqual(payload.packageGroupings.map(g=>g.boxes[0].items[0].quantity),[12,3]);
});

test('native product search sends name or ASIN queries without Select2', async()=>{
  const app=fixture(), updates=[]; let requested;
  app.request=async url=>{requested=url;return [{id:7,text:'Matching toy'}];};
  const search=createProductSearch(app,(...args)=>updates.push(args));
  await search.search(' B0TEST / toy ');
  assert.equal(requested,'/api/products?q=B0TEST%20%2F%20toy');
  assert.deepEqual(updates.at(-1)[0],[{id:7,text:'Matching toy'}]);
});

test('native product search discards stale results and destination changes', async()=>{
  const app=fixture(), updates=[]; let old;
  app.request=url=>url.includes('old') ? new Promise(r=>old=r) : Promise.resolve([{id:2,text:'new'}]);
  const search=createProductSearch(app,(...args)=>updates.push(args));
  const pending=search.search('old'); await search.search('new'); old([{id:1,text:'old'}]); await pending;
  assert.equal(updates.at(-1)[0][0].text,'new');
  const before=updates.length; app.destinationCountry=''; await search.search('test');
  assert.equal(updates.length,before+1); assert.deepEqual(updates.at(-1),[[],'']);
});

test('search failures are visible instead of leaving an empty dropdown', async()=>{
  const app=fixture(), updates=[];
  app.request=async()=>{throw new Error('Session expired');};
  await createProductSearch(app,(...args)=>updates.push(args)).search('toy');
  assert.match(updates.at(-1)[1],/Could not search products: Session expired/);
});

test('delivery skips the current week and confirms the earliest window starting after today', async()=>{
  const app=fixture(); mockAPI(app); const original=app.request;
  app.destinationCountry='A1F83G8C2ARO7P';
  Object.defineProperty(app,'today',{get:()=> '2026-10-13'});
  Object.defineProperty(app,'tomorrow',{get:()=> '2026-10-14'});
  app.request=async(url,...args)=>url.endsWith('/deliveryWindowOptions') && args[0]!=='POST' ? {
    deliveryWindowOptions:[{deliveryWindowOptionId:'later',startDate:'2026-10-25T00:00Z',endDate:'2026-10-31T00:00Z'},
      {deliveryWindowOptionId:'current-week',startDate:'2026-10-11T00:00Z',endDate:'2026-10-17T00:00Z'},
      {deliveryWindowOptionId:'next-week',startDate:'2026-10-18T00:00Z',endDate:'2026-10-24T00:00Z'}]
  } : url.includes('/transportationOptions/shipment-') ? {transportationOptionId:url,shippingSolution:'USE_YOUR_OWN_CARRIER',carrier:{name:'DPD'},preconditions:['CONFIRMED_DELIVERY_WINDOW']} : original(url,...args);
  await app.prepare(); await app.pack();
  assert.equal(app.stage,4); assert.equal(app.readyDate,app.tomorrow);
  assert.ok(app.shipments.every(s=>s.windowId==='next-week'));
  assert.ok(app.shipments.every(s=>app.windowLabel(s)==='Delivery: 2026-10-18 – 2026-10-24'));
  assert.ok(app.checkpoints['delivery-shipment-a'].done);
});

test('delivery does not fall back to an underway window when no next window exists',async()=>{
  const app=fixture();mockAPI(app);const original=app.request;
  Object.defineProperty(app,'today',{get:()=> '2026-10-18'});
  app.request=async(url,...args)=>url.endsWith('/deliveryWindowOptions') && args[0]!=='POST' ? {
    deliveryWindowOptions:[{deliveryWindowOptionId:'starts-today',startDate:'2026-10-18T00:00Z',endDate:'2026-10-24T00:00Z'}]
  } : url.includes('/transportationOptions/shipment-') ? {transportationOptionId:url,shippingSolution:'USE_YOUR_OWN_CARRIER',carrier:{name:'DPD'}} : original(url,...args);
  await app.prepare();await assert.rejects(app.pack(),/No future delivery window/);
});

test('server-provided text is escaped before rendering search and shipment HTML', ()=>{
  assert.equal(escapeShipmentHtml('<img onerror="bad">&\''),'&lt;img onerror=&quot;bad&quot;&gt;&amp;&#39;');
});
