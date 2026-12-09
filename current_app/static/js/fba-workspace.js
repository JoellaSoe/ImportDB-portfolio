const FBA_DESTINATIONS = [
  ['A1PA6795UKMFR9','Germany'], ['A13V1IB3VIYZZH','France'],
  ['A1RKKUPIHCS9HS','Spain'], ['APJ6JRA9NG5V4','Italy'], ['A1F83G8C2ARO7P','United Kingdom']
];
const FBA_JOB_FIELDS = ('id label createdAt updatedAt stage task pollDetail amazonResponse error uncertain retryAction destinationCountry shipmentItems listings searched planId prepOwner packingOption groups boxes packingMode individualBoxes placement shipments readyDate checkpoints pendingMutation cloneSource replacePlanId replaceFailedCreateOperationId replacementCancelled replaces replacedBy cancelled cloneDestinations cloneIds paused queuedAction planningBatch').split(' ');

function createShipmentWorkspace(options = {}) {
  const factory=options.factory || createShipment;
  const clone=value=>JSON.parse(JSON.stringify(value));
  const storage=options.storage || null, journal=options.journal || null;
  const key=`fba-workspace-v1-${options.userId || 'user'}`;
  const uuid=()=>options.uuid ? options.uuid() : crypto.randomUUID();
  const workspace={jobs:[],activeId:null,queue:[],running:0,maxRunning:2,storageError:'',onChange:null};
  workspace.snapshot=job=>Object.fromEntries(FBA_JOB_FIELDS.filter(k=>job[k]!==undefined).map(k=>[k,clone(job[k])]));
  workspace.save=()=>{
    if (!storage) return;
    try { storage.setItem(key,JSON.stringify({version:1,activeId:workspace.activeId,jobs:workspace.jobs.map(workspace.snapshot)})); }
    catch { workspace.storageError='Browser storage is unavailable. Keep this tab open; shipment progress cannot be saved for reload.'; }
  };
  workspace.touch=(job,full=false)=>{
    job.updatedAt=Math.max(Date.now(),Number(job.updatedAt || 0)+1);
    if (job.replacementCancelled && job.replaces) {
      const original=workspace.jobs.find(j=>j.id===job.replaces);
      if (original) {
        original.cancelled=true; original.replacedBy=job.id;
        original.updatedAt=Math.max(Date.now(),Number(original.updatedAt || 0)+1);
        if(journal)try{journal.setItem(`${key}:job:${original.id}`,JSON.stringify({...workspace.snapshot(original),wasBusy:false}));}catch{}
      }
    }
    if (journal && (!options.locks || job._journalOwner) && (job.busy || job.planId || job.replacePlanId || job.pendingMutation)) {
      try { journal.setItem(`${key}:job:${job.id}`,JSON.stringify({...workspace.snapshot(job),wasBusy:job.busy})); }
      catch { workspace.storageError='Progress could not be saved across tabs. Keep this tab open.'; }
    }
    workspace.save(); workspace.onChange?.(job,full);
  };
  workspace.make=(saved={})=>{
    const job=factory();
    Object.assign(job,{id:uuid(),label:`Shipment ${workspace.jobs.length+1}`,createdAt:Date.now(),updatedAt:Date.now(),cloneDestinations:[],cloneIds:{},paused:false,queued:false},saved);
    job.busy=false; job.loadingListings=false; job.queued=false; job.initialized=true;
    job.readyDate=job.readyDate || job.tomorrow;
    job.onState=()=>workspace.touch(job);
    job.onFeedback=()=>workspace.touch(job);
    job.onRender=()=>workspace.touch(job,true);
    return job;
  };
  workspace.newShipment=()=>{
    const country=workspace.active()?.destinationCountry;
    const job=workspace.make(FBA_DESTINATIONS.some(([id])=>id===country)?{destinationCountry:country}:{});
    workspace.jobs.unshift(job); workspace.activeId=job.id;
    workspace.save(); workspace.onChange?.(null,true); return job;
  };
  workspace.active=()=>workspace.jobs.find(j=>j.id===workspace.activeId) || workspace.jobs[0];
  workspace.importPlanning=(batch,token)=>{
    const existing=workspace.jobs.filter(j=>j.planningBatch===token);
    if(existing.length){workspace.select(existing[0].id);return existing;}
    if(!batch || !Array.isArray(batch.drafts) || !batch.drafts.length || batch.drafts.length>100 ||
       !Number.isFinite(batch.createdAt) || Math.abs(Date.now()/1000-batch.createdAt)>900)
      throw new Error('These planning drafts have expired. Create them again from FBA Planning.');
    const jobs=batch.drafts.map(d=>{
      if(!FBA_DESTINATIONS.some(([id])=>id===d.destinationCountry) || !Array.isArray(d.shipmentItems) || !Array.isArray(d.boxes))
        throw new Error('The planning draft is incomplete. Return to FBA Planning.');
      const job=workspace.make({label:d.label,destinationCountry:d.destinationCountry,shipmentItems:clone(d.shipmentItems),
        boxes:clone(d.boxes),individualBoxes:clone(d.individualBoxes || []),packingMode:d.packingMode,stage:1,planningBatch:token});
      job.validateDraftBoxes();return job;
    });
    workspace.jobs.unshift(...jobs);workspace.activeId=jobs[0].id;workspace.save();workspace.onChange?.(null,true);return jobs;
  };
  workspace.select=id=>{
    if (!workspace.jobs.some(j=>j.id===id)) return;
    workspace.activeId=id; workspace.save(); workspace.onChange?.(null,true);
  };
  workspace.status=job=>job.cancelled?'Replaced':job.uncertain?'Check Amazon':job.error?'Needs attention':job.queued?'Queued':job.busy?(job.task || 'Processing'):job.paused?'Paused':job.stage===4?'Confirmed':job.stage===1?'Boxes ready':'Draft';
  workspace.syncJournal=job=>{
    if (!journal) return;
    let saved;
    try { saved=JSON.parse(journal.getItem(`${key}:job:${job.id}`) || 'null'); } catch { return; }
    if (!saved || (!saved.planId && !saved.replacePlanId && !saved.pendingMutation)) return;
    if (saved.updatedAt<=job.updatedAt && saved.planId===job.planId && !job.paused && !job.error) return;
    for (const field of FBA_JOB_FIELDS) if (saved[field]!==undefined) job[field]=clone(saved[field]);
    job.busy=false; job.queued=false;
    if (saved.pendingMutation) { job.uncertain=true; job.error='A request was interrupted in another tab. Check the plan in Seller Central before continuing.'; }
  };
  workspace.start=async(job,action)=>{
    const execute=async()=>{
      job._journalOwner=true;
      const previousPlan=job.planId;
      workspace.syncJournal(job);
      if(previousPlan && !job.planId && job.replacePlanId===previousPlan) {job.queued=false;workspace.onChange?.(job,true);return;}
      if (job.stage===4 || job.uncertain || job.cancelled) { workspace.touch(job,true); return; }
      job.paused=false; job.queued=false;
      await job.run(action,action==='prepareDraft'?'Loading box specifications':'Sending shipment automatically');
      if (!job.error) job.queuedAction='';
      workspace.touch(job,true);
    };
    try {
      if (options.locks) await options.locks.request(`${key}:run:${job.id}`,{ifAvailable:true},async lock=>{
        if (!lock) { job.queued=false;job.paused=true; job.error='This shipment is processing in another tab. Return to that tab to follow its progress.'; workspace.touch(job,true); return; }
        await execute();
      });
      else await execute();
    } catch (e) { job.error=e.message || String(e); workspace.touch(job,true); }
    finally { job._journalOwner=false; }
  };
  workspace.pump=()=>{
    while (workspace.running<workspace.maxRunning && workspace.queue.length) {
      const {job,action}=workspace.queue.shift(); workspace.running++;
      workspace.start(job,action).finally(()=>{job.queued=false;workspace.running--;workspace.save();workspace.onChange?.(job,true);workspace.pump();});
    }
  };
  workspace.enqueue=(job,action)=>{
    const previousVersion=job.updatedAt,previousPlan=job.planId;
    workspace.syncJournal(job);
    if (job.updatedAt!==previousVersion) workspace.onChange?.(job,true);
    if(previousPlan && !job.planId && job.replacePlanId===previousPlan)return;
    if (job.busy || job.queued || job.uncertain || job.cancelled || job.stage===4) return;
    job.queued=true; job.queuedAction=action; job.error='';
    workspace.queue.push({job,action}); workspace.touch(job,true); workspace.pump();
  };
  workspace.blueprint=source=>clone({country:source.destinationCountry,items:source.shipmentItems,boxes:source.boxes,individualBoxes:source.packingMode==='separate'?source.boxes:source.individualBoxes,packingMode:source.packingMode});
  workspace.cloneTo=(source,destinations)=>{
    source.validateDraftBoxes();
    const blueprint=workspace.blueprint(source), children=[];
    for (const country of new Set(destinations)) {
      if (country===source.destinationCountry || !FBA_DESTINATIONS.some(([id])=>id===country)) continue;
      const existing=workspace.jobs.find(j=>j.id===source.cloneIds[country]);
      if (existing) { children.push(existing); continue; }
      const child=workspace.make({label:`${source.label} · ${FBA_DESTINATIONS.find(([id])=>id===country)[1]}`,destinationCountry:country,
        cloneSource:blueprint,shipmentItems:clone(source.shipmentItems),stage:0});
      source.cloneIds[country]=child.id; workspace.jobs.push(child); children.push(child);
    }
    workspace.touch(source);
    for (const child of children) workspace.enqueue(child,'cloneAndSend');
    return children;
  };
  workspace.send=(source)=>{
    if (source.busy || source.queued || source.uncertain) return [];
    source.validateDraftBoxes();
    workspace.enqueue(source,source.cloneSource?'cloneAndSend':'send');
    return workspace.cloneTo(source,source.cloneDestinations);
  };
  workspace.edit=source=>{
    workspace.syncJournal(source);
    if (source.busy || source.queued || source.uncertain || source.cancelled) return null;
    if (!source.planId) {
      if (source.cloneSource && !source.checkpoints.cloneMapped) { source.shipmentItems=[];source.boxes=[];source.individualBoxes=[]; }
      source.cloneSource=null; source.checkpoints={}; source.stage=0; source.paused=false;
      source.error='';source.retryAction='';source.queuedAction='';
      workspace.select(source.id); return source;
    }
    const existing=workspace.jobs.find(j=>j.replaces===source.id && !j.cancelled && j.stage!==4);
    if (existing) { workspace.select(existing.id); return existing; }
    const revision=workspace.make({label:`${source.label} · edited`,destinationCountry:source.destinationCountry,
      shipmentItems:clone(source.shipmentItems),boxes:clone(source.boxes),individualBoxes:clone(source.individualBoxes),
      packingMode:source.packingMode,replacePlanId:source.planId,replaces:source.id});
    workspace.jobs.unshift(revision); workspace.activeId=revision.id; workspace.save(); workspace.onChange?.(null,true); return revision;
  };
  workspace.backToProducts=async source=>{
    if(!workspace.jobs.includes(source) || source.busy || source.queued)return false;
    const reopen=()=>{
      workspace.syncJournal(source);
      if(!source.returnToProducts()) {workspace.onChange?.(source,true);return false;}
      workspace.touch(source,true);return true;
    };
    if(!options.locks)return reopen();
    return options.locks.request(`${key}:run:${source.id}`,{ifAvailable:true},async lock=>{
      if(!lock) {
        source.error='This shipment is processing in another tab. Wait for that operation before editing products.';
        workspace.onChange?.(source,true);return false;
      }
      source._journalOwner=true;
      try{return reopen();}finally{source._journalOwner=false;}
    });
  };
  workspace.canRemove=job=>!!job && !job.planId && (!job.replacePlanId || job.replacementCancelled) && !job.busy && !job.queued && !job.pendingMutation && !job.uncertain && job.stage<4;
  workspace.remove=job=>{
    if (!workspace.jobs.includes(job)) return false;
    workspace.syncJournal(job);
    if (!workspace.canRemove(job)) { workspace.onChange?.(job,true); return false; }
    const index=workspace.jobs.indexOf(job), wasActive=workspace.activeId===job.id;
    workspace.jobs.splice(index,1);
    if (!workspace.jobs.length) {
      const replacement=workspace.make({destinationCountry:job.destinationCountry});
      workspace.jobs.push(replacement);workspace.activeId=replacement.id;
    } else if (wasActive) workspace.activeId=workspace.jobs[Math.min(index,workspace.jobs.length-1)].id;
    workspace.save(); workspace.onChange?.(wasActive?null:job,true); return true;
  };
  try {
    const saved=storage && JSON.parse(storage.getItem(key) || 'null');
    if (saved?.version===1 && Array.isArray(saved.jobs)) {
      for (const snapshot of saved.jobs) {
        const job=workspace.make(snapshot);
        workspace.syncJournal(job);
        if (snapshot.retryAction || snapshot.queuedAction) job.paused=job.stage!==4;
        if (job.pendingMutation) { job.uncertain=true;job.error='A request was interrupted before its result was saved. Check this plan in Seller Central before continuing.'; }
        workspace.jobs.push(job);
      }
      workspace.activeId=saved.activeId;
    }
  } catch { workspace.storageError='Saved browser drafts could not be loaded. New shipments can still be created.'; }
  if (!workspace.jobs.length) workspace.newShipment();
  if (!workspace.jobs.some(j=>j.id===workspace.activeId)) workspace.activeId=workspace.jobs[0].id;
  return workspace;
}

if (typeof module !== 'undefined') module.exports={createShipmentWorkspace,FBA_DESTINATIONS};
