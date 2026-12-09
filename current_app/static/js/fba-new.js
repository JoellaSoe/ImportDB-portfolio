/* Each workspace shipment owns its requests and operation checkpoints. */
function createShipment() {
  return {
    steps: ['Products', 'Boxes', 'Delivery', 'Transport', 'Complete'],
    instructions: ['Select a destination, add products and enter whole quantities.',
      'Check dimensions and actual gross weight for each product’s boxes.',
      'Boxes are ready from tomorrow. Amazon schedules partnered UPS delivery; own-carrier shipments use a delivery window.',
      'The app confirms the selected carrier and transport automatically.',
      'Open shipments to retrieve labels and prepare for collection.'],
    stage: 0, busy: false, task: '', pollDetail: '', amazonResponse: null, error: '', uncertain: false,
    retryAction: '', destinationCountry: 'A1PA6795UKMFR9', listings: [], shipmentItems: [],
    suggestionStatus: '',
    loadingListings: false, searched: false, lookupVersion: 0,
    planId: null, prepOwner: 'NONE', packingOption: null, groups: [], boxes: [],
    packingMode: 'mixed', individualBoxes: [],
    placement: null, shipments: [], readyDate: '', checkpoints: {}, initialized: false,
    pendingMutation: null, cloneSource: null, replacePlanId: null, replacementCancelled: false, replaceFailedCreateOperationId: null,
    get totalUnits() { return this.shipmentItems.reduce((n, i) => n + i.quantity, 0); },
    get today() {
      const d = new Date();
      return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
    },
    get tomorrow() {
      const d = new Date(); d.setDate(d.getDate() + 1);
      return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
    },
    init() {
      if (this.initialized) return;
      this.initialized = true;
      this.readyDate = this.tomorrow;
      this.beforeUnload = e => {
        if (this.stage < 4 && (this.planId || this.busy)) { e.preventDefault(); e.returnValue = ''; }
      };
      window.addEventListener('beforeunload', this.beforeUnload);
    },
    destroy() {
      this.lookupVersion++;
      window.removeEventListener('beforeunload', this.beforeUnload);
    },
    onDestinationChange() {
      if (this.planId || this.busy) return;
      this.lookupVersion++;
      this.shipmentItems = []; this.listings = []; this.searched = false;
      this.loadingListings = false; this.error = '';
    },
    async fetchListings(productId) {
      const version = ++this.lookupVersion;
      const country = this.destinationCountry;
      this.loadingListings = true; this.searched = true; this.listings = []; this.error = ''; this.suggestionStatus='';
      try {
        const data = await this.request(`/api/get_listings?marketplaceId=${encodeURIComponent(country)}&productId=${encodeURIComponent(productId)}`);
        if (version !== this.lookupVersion || country !== this.destinationCountry) return;
        this.listings = (data.payload?.listings ?? data).filter(i => i.viable)
          .map(i => ({...i, productId: Number(productId), prepType: Number(i.amountCarton) > 0 ? 'BOX' : 'UNIT', qty: 1}));
        if (['A1PA6795UKMFR9','A1F83G8C2ARO7P'].includes(country) && this.listings.length) {
          try {
            const params=new URLSearchParams({marketplaceId:country});
            this.listings.forEach(i=>params.append('sellerSku',i.sellerSku));
            const suggestions=await this.request(`/api/fba-new/restock-suggestions?${params}`);
            if(version!==this.lookupVersion || country!==this.destinationCountry)return;
            this.suggestionStatus=suggestions.status==='ready' ? `Latest Amazon report: ${suggestions.snapshotDate}.` : 'Amazon suggestions are not available yet.';
            this.listings=this.listings.map(i=>({...i,suggestion:suggestions.status==='ready' && suggestions.items?.[i.sellerSku] ? {...suggestions.items[i.sellerSku],snapshotDate:suggestions.snapshotDate} : null}));
          } catch {
            if(version===this.lookupVersion && country===this.destinationCountry)this.suggestionStatus='Amazon suggestions are unavailable. Enter quantities manually.';
          }
        }
      } catch (e) { if (version === this.lookupVersion) this.error = e.message; }
      finally { if (version === this.lookupVersion) this.loadingListings = false; }
    },
    addToShipment(item) {
      if (this.busy || this.planId) return;
      const qty = Number(item.qty), carton = Number(item.amountCarton);
      if (!Number.isSafeInteger(qty) || qty <= 0 || (item.prepType === 'BOX' && (!Number.isSafeInteger(carton) || carton <= 0))) {
        this.error = 'Enter a positive whole quantity. Full cartons also need a valid units-per-carton value.'; return;
      }
      if (this.shipmentItems.some(i => i.sellerSku === item.sellerSku)) {
        this.error = 'This SKU is already in the shipment. Remove it before changing its quantity.'; return;
      }
      const quantity = item.prepType === 'BOX' ? qty * carton : qty;
      if (!Number.isSafeInteger(quantity)) { this.error = 'Quantity is too large.'; return; }
      this.shipmentItems.push({...item, qty, quantity}); this.error = '';
    },
    useSuggestion(item) {
      if(this.busy || this.planId || !this.hasSuggestion(item) || item.suggestion.quantity<=0)return;
      const carton=Number(item.amountCarton);
      item.qty=item.prepType==='BOX' && Number.isSafeInteger(carton) && carton>0 ? Math.max(1, Math.round(item.suggestion.quantity/carton)) : item.suggestion.quantity;
    },
    hasSuggestion(item) { return /^\d{4}-\d{2}-\d{2}$/.test(item.suggestion?.snapshotDate || '') && item.suggestion.snapshotDate<=this.today && Number.isSafeInteger(item.suggestion?.quantity); },
    async request(url, method = 'GET', body) {
      const mutating = method !== 'GET' && !['/api/box-specs', '/api/fba-new/clone-listings'].includes(url) && !url.endsWith('/sync-cancellation');
      if (mutating) { this.pendingMutation = {url, method}; this.onState?.(); }
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 60000);
      try {
        const response = await fetch(url, {method, signal: controller.signal,
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
          ...(body === undefined ? {} : {body: JSON.stringify(body)})});
        const data = await response.json().catch(() => null);
        if (!response.ok || !data || data.errors?.length) {
          const message = data?.error || data?.message || data?.errors?.[0]?.message || `Request failed (HTTP ${response.status}): ${method} ${url}`;
          const error = new Error(typeof message === 'string' ? message : JSON.stringify(message));
          error.status = response.status;
          error.code = data?.code;
          error.missingEndpoint = response.status === 404 && !data;
          // A lost server response does not prove a mutation failed.
          if (mutating && (response.status >= 500 || !data) && data?.noMutation !== true) error.uncertain = true;
          throw error;
        }
        return data;
      } catch (e) {
        if (mutating && !e.status) e.uncertain = true;
        if (mutating && !e.uncertain) { this.pendingMutation = null; this.onState?.(); }
        throw e;
      } finally { clearTimeout(timeout); }
    },
    async pollOperation(id) {
      if (!id) throw new Error('Amazon returned no operation ID.');
      for (let attempt = 0; attempt < 120; attempt++) {
        this.pollDetail = `Waiting for Amazon · check ${attempt + 1} · operation ${id}`;
        this.onFeedback?.();
        let data;
        try { data = await this.request(`/api/inbound/fba/2024-03-20/operations/${encodeURIComponent(id)}`); }
        catch (e) {
          if (e.status && e.status !== 429 && e.status < 500) throw e;
          await this.pause(Math.min(10000, 2000 + attempt * 250)); continue;
        }
        this.amazonResponse = data;
        this.onFeedback?.();
        const op = data.operation && typeof data.operation === 'object' ? data.operation : data;
        const status = op.operationStatus || op.status;
        if (status === 'SUCCESS') { this.pollDetail = ''; return; }
        if (['FAILED','FAILURE','FATAL','ROLLBACK_FAILURE','REVERSAL_FAILURE','CANCELLED'].includes(status)) {
          const error = new Error(`Amazon operation ${status}: ${JSON.stringify(op.operationProblems || data)}`);
          error.operationFailed = true; throw error;
        }
        await this.pause(2000);
      }
      throw new Error(`Amazon is still processing operation ${id}. Retry to keep checking the same operation.`);
    },
    pause(ms) { return new Promise(resolve => setTimeout(resolve, ms)); },
    async operation(key, url, body = {}) {
      let entry = this.checkpoints[key];
      if (!entry) {
        const data = await this.request(url, 'POST', body);
        const id = data.operationId || data.prepSet?.operationId;
        if (!id && !data.alreadyCancelled && !data.replacementReady) { const e = new Error('Amazon returned no operation ID. Check the plan before continuing.'); e.uncertain = true; throw e; }
        entry = this.checkpoints[key] = {id, data, done: !!(data.alreadyCancelled || data.replacementReady)};
        this.pendingMutation = null; this.onState?.();
      }
      if (!entry.done) {
        try { await this.pollOperation(entry.id); }
        catch (e) {
          if (e.operationFailed && key === 'create') entry.failed = true;
          // Explicit failure permits another attempt; timeouts retain the ID
          // so Retry polls rather than submits a duplicate mutation.
          if (e.operationFailed && key !== 'create') {
            delete this.checkpoints[key];
            if (key==='transportConfirmation') {
              for (const shipment of this.shipments) shipment.option=null;
              delete this.checkpoints[this.transportKey()];
            }
          }
          throw e;
        }
        entry.done = true;
        this.onState?.();
      }
      return entry.data;
    },
    async run(action, title) {
      if (this.busy || this.uncertain) return;
      this.busy = true; this.error = ''; this.task = title; this.retryAction = action;
      this.onRender?.();
      try { await this[action](); this.retryAction = ''; }
      catch (e) { this.error = e.message || String(e); this.uncertain = !!e.uncertain; }
      finally { this.busy = false; this.pollDetail = ''; this.onRender?.(); }
    },
    retry() { return this.run(this.retryAction, 'Resuming the current step'); },
    planPath() { return `/api/inbound/fba/2024-03-20/inboundPlans/${this.planId}`; },
    async pages(url, field) {
      const items = []; let token; const seen = new Set();
      do {
        const data = await this.request(`${url}${token ? `?paginationToken=${encodeURIComponent(token)}` : ''}`);
        items.push(...(data[field] || [])); token = data.pagination?.nextToken;
        if (token && seen.has(token)) throw new Error('Amazon returned a repeated pagination token.');
        seen.add(token);
      } while (token);
      return items;
    },
    async prepare() {
      if (!this.destinationCountry || !this.shipmentItems.length) throw new Error('Choose a country and add products.');
      if (!this.planId) {
        if (this.checkpoints.prep && !this.checkpoints.prep.done) await this.operation('prep', '/api/inbound-prep/resolve');
        const payload = {destinationMarketplace: this.destinationCountry, labelOwner: 'SELLER', prepOwner: this.prepOwner,
          items: this.shipmentItems.map(i => ({msku: i.sellerSku, quantity: i.quantity}))};
        let response;
        // Only explicit prep errors justify retrying creation. Never retry a lost response.
        for (let attempt = 0; attempt < 3; attempt++) {
          try { response = await this.request('/api/inbound-plan', 'POST', {...payload, prepOwner: this.prepOwner}); break; }
          catch (e) {
            if (e.uncertain || attempt === 2) throw e;
            if (e.message.includes('FBA_INB_0182') && !this.checkpoints.prep?.done) {
              await this.operation('prep', '/api/inbound-prep/resolve', {marketplaceId: this.destinationCountry, mskus: payload.items.map(i => i.msku)});
            } else throw e;
          }
        }
        if (!response.inboundPlanId || !response.operationId) {
          const e = new Error('Amazon returned an incomplete plan response. Check Seller Central before retrying.'); e.uncertain = true; throw e;
        }
        this.planId = response.inboundPlanId;
        this.checkpoints.create = {id: response.operationId, data: response, done: false};
        this.pendingMutation = null; this.onState?.();
      }
      try { await this.operation('create', '/api/inbound-plan'); }
      catch (e) {
        if (!e.operationFailed) throw e;
        if (e.message.includes('FBA_INB_0182') && !this.checkpoints.prep?.done) {
          await this.operation('prep', '/api/inbound-prep/resolve', {marketplaceId: this.destinationCountry, mskus: this.shipmentItems.map(i => i.sellerSku)});
        } else throw e;
        this.planId = null; delete this.checkpoints.create;
        return this.prepare();
      }
      await this.operation('packingOptions', `/api/inbound-plan/${this.planId}/packing-options`);
      if (!this.packingOption) {
        const options = await this.pages(`/api/inbound-plan/${this.planId}/packing-options`, 'packingOptions');
        this.packingOption = options.find(o => !(o.discounts || []).length) || options[0];
        if (!this.packingOption?.packingGroups?.length) throw new Error('Amazon returned no packing groups.');
      }
      await this.operation('packingConfirmation', `/api/inbound-plan/${this.planId}/packing-options/${this.packingOption.packingOptionId}/confirmation`);
      if (!this.groups.length) {
        const groups = [];
        for (const id of this.packingOption.packingGroups) {
          const items = await this.pages(`/api/inbound-plan/${this.planId}/packing-groups/${id}/items`, 'items');
          groups.push({id, items});
        }
        this.groups = groups;
      }
      if (!this.boxes.length) {
        const data = await this.request('/api/box-specs', 'POST', {marketplaceId: this.destinationCountry, mskus: this.shipmentItems.map(i => i.sellerSku)});
        this.boxes = this.shipmentItems.map(i => this.boxFromSpecs(i, data.specs?.[i.sellerSku] || {}));
      }
      this.stage = 1;
      if (!this.individualBoxes.length) this.individualBoxes = this.boxes.map(b => ({...b}));
    },
    setPackingMode() {
      if (this.busy || this.checkpoints.packingInfo) return;
      if (this.packingMode === 'separate') {
        this.boxes = this.individualBoxes.map(b => ({...b}));
        return;
      }
      if (this.boxes.every(b => !b.contents)) this.individualBoxes = this.boxes.map(b => ({...b}));
      this.boxes = this.buildMixedBoxes(this.groups);
    },
    packingPayload() {
      for (const box of this.boxes) {
        if (![box.count, box.units].every(n => Number.isSafeInteger(n) && n > 0)) throw new Error(`Enter whole box counts and units per box for ${box.title}.`);
        if (!['length','width','height','weight'].every(k => Number.isFinite(Number(box[k])) && Number(box[k]) > 0)) throw new Error(`Enter positive dimensions and gross weight for ${box.title}.`);
        if (box.weight > 20) throw new Error(`${box.title}: box exceeds 20 kg. Repack before continuing; weights cannot be capped.`);
      }
      const seen = new Set();
      const packageGroupings = this.groups.map(group => {
        const boxes = this.boxes.filter(b => b.contents ? b.groupId === group.id : group.items.some(i => i.msku === b.sku));
        const totals = new Map();
        const payloadBoxes = boxes.map(box => {
          if (seen.has(box.sku)) throw new Error('Amazon packing groups do not match the selected quantities. Review the plan in Seller Central.');
          seen.add(box.sku);
          const contents = box.contents || [{...group.items.find(i => i.msku === box.sku), quantity: box.units}];
          const items = contents.map(item => {
            const qty = Number(item.quantity);
            if (!Number.isSafeInteger(qty) || qty <= 0) throw new Error('Box contents must have positive whole quantities.');
            totals.set(item.msku, (totals.get(item.msku) || 0) + qty * box.count);
            const planItem=group.items.find(i=>i.msku===item.msku);
            const owners=this.checkpoints.create?.data?.itemOwners?.[item.msku];
            return {msku: item.msku, quantity: qty, labelOwner: planItem?.labelOwner || owners?.labelOwner || 'SELLER', prepOwner: planItem?.prepOwner || owners?.prepOwner || this.prepOwner};
          });
          return {contentInformationSource: 'BOX_CONTENT_PROVIDED', quantity: box.count,
            dimensions: {unitOfMeasurement: 'CM', length: Number(box.length), width: Number(box.width), height: Number(box.height)},
            weight: {unit: 'KG', value: Number(box.weight)}, items};
        });
        if (totals.size !== group.items.length || group.items.some(i => totals.get(i.msku) !== Number(i.quantity))) throw new Error('Amazon packing groups do not match the selected quantities. Review the plan in Seller Central.');
        return {packingGroupId: group.id, boxes: payloadBoxes};
      });
      if (seen.size !== this.boxes.length) throw new Error('Some products are missing from Amazon packing groups.');
      return {packageGroupings};
    },
    async pack() {
      await this.operation('packingInfo', `/api/inbound-plan/${this.planId}/packingInformation`, this.packingPayload());
      await this.operation('placementOptions', `${this.planPath()}/placementOptions`);
      if (!Object.keys(this.checkpoints).some(key=>key.startsWith('transport-') || key==='transportConfirmation')) this.readyDate = this.tomorrow;
      this.stage = 2;
      if (!this.checkpoints.placementConfirmation && !this.checkpoints.transportConfirmation) {
        const entry=this.checkpoints.placementOptions;
        if (!entry.options) {
          entry.options=await this.pages(`${this.planPath()}/placementOptions`, 'placementOptions');
          this.onState?.();
        }
        // Check transport before locking the warehouse. Amazon may offer
        // partnered UPS for only one of otherwise equivalent placements.
        const options=[...entry.options].sort((a,b)=>Number(!!a.discounts?.length)-Number(!!b.discounts?.length));
        if(this.placement)options.sort((a,b)=>Number(b.placementOptionId===this.placement.placementOptionId)-Number(a.placementOptionId===this.placement.placementOptionId));
        if (!options.length) throw new Error('Amazon returned no placement options.');
        for (let index=0;index<options.length;index++) {
          const candidate=options[index];
          if (!candidate.shipmentIds?.length) throw new Error('Amazon returned no shipment IDs.');
          if(this.placement?.placementOptionId!==candidate.placementOptionId) {
            this.placement=candidate;
            this.shipments=candidate.shipmentIds.map(id=>({id,windows:[],windowId:'',option:null}));
            this.onState?.();
          }
          try { await this.quote(); break; }
          catch(error) {
            if(error.code!=='PREFERRED_TRANSPORT_UNAVAILABLE' || index===options.length-1)throw error;
          }
        }
      } else {
        // A saved confirmation may already have reached Amazon. Resume that
        // placement rather than switching to a different warehouse.
        await this.operation('placementConfirmation', `/api/inbound-plan/${this.planId}/placement-options/${this.placement.placementOptionId}/confirmation`);
        await this.quote();
      }
      await this.operation('placementConfirmation', `/api/inbound-plan/${this.planId}/placement-options/${this.placement.placementOptionId}/confirmation`);
      for (const shipment of this.shipments) {
        if (!this.requiresDeliveryWindow(shipment)) continue;
        const path = `${this.planPath()}/shipments/${shipment.id}/deliveryWindowOptions`;
        await this.operation(`windows-${shipment.id}`, path);
        if (!shipment.windows.length) {
          const windows = await this.pages(path, 'deliveryWindowOptions');
          shipment.windows = windows.filter(w => w.startDate.slice(0,10) > this.today)
            .sort((a,b) => a.startDate.localeCompare(b.startDate));
          if (!shipment.windows.length) throw new Error(`No future delivery window for shipment ${shipment.id}.`);
          const selected = shipment.windows[0];
          shipment.windowId = selected.deliveryWindowOptionId;
        }
      }
      await this.confirm();
    },
    requiresDeliveryWindow(shipment) {
      return shipment.option?.shippingSolution==='USE_YOUR_OWN_CARRIER' || shipment.option?.preconditions?.includes('CONFIRMED_DELIVERY_WINDOW');
    },
    transportKey() {
      const legacy=`transport-${this.readyDate}`;
      return this.checkpoints[legacy] ? legacy : `${legacy}-${this.placement?.placementOptionId}`;
    },
    windowLabel(shipment) {
      if(shipment.option?.shippingSolution==='AMAZON_PARTNERED_CARRIER')return `Ship date: ${this.readyDate} · Amazon schedules delivery`;
      const window = shipment.windows.find(w => w.deliveryWindowOptionId === shipment.windowId);
      return window ? `Delivery: ${window.startDate.slice(0,10)} – ${window.endDate.slice(0,10)}` : '';
    },
    carrierLabel(option) { return `${typeof option?.carrier === 'string' ? option.carrier : option?.carrier?.name || 'Carrier'} · ${option?.shippingSolution === 'AMAZON_PARTNERED_CARRIER' ? 'Amazon partnered' : 'Your own carrier'}`; },
    quoteLabel(option) {
      const cost = option?.quote?.cost;
      return cost ? `Carrier charge: ${cost.amount} ${cost.code || cost.currencyCode || ''}` : 'No Amazon quote returned; your carrier may charge separately.';
    },
    async quote() {
      const key=this.transportKey();
      if (this.checkpoints.transportConfirmation || (this.checkpoints[key]?.done && this.shipments.length && this.shipments.every(s=>s.option))) { this.stage=3;return; }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(this.readyDate) || (!this.checkpoints[key] && this.readyDate < this.tomorrow)) throw new Error('Choose a ready-to-ship date from tomorrow onward.');
      const reusedQuotes=!!this.checkpoints[key]?.done;
      await this.operation(key, `${this.planPath()}/transportationOptions`, {
        placementOptionId: this.placement.placementOptionId,
        shipmentTransportationConfigurations: this.shipments.map(s => ({shipmentId: s.id,
          readyToShipWindow: {start: `${this.readyDate}T00:00:00Z`},
          contactInformation: {name: 'Importtoys', email: 'contact-1@example.test', phoneNumber: '+31651405467'}}))});
      try {
        for (const s of this.shipments) {
          s.option = await this.request(`${this.planPath()}/transportationOptions/${s.id}?marketplaceId=${encodeURIComponent(this.destinationCountry)}`);
          if (!s.option.transportationOptionId) throw new Error('Amazon returned no transportation option ID.');
        }
      } catch(error) {
        if(error.code==='PREFERRED_TRANSPORT_UNAVAILABLE' && !this.checkpoints.transportConfirmation) {
          // Quotes were generated successfully but lack our carrier. A user
          // retry must generate fresh quotes, rather than reread them forever.
          delete this.checkpoints[key];
          for(const shipment of this.shipments)shipment.option=null;
          this.onState?.();
          // Existing failed drafts can refresh on their first retry after the
          // update. The recursive call has no cached generation checkpoint.
          if(reusedQuotes)return this.quote();
        }
        throw error;
      }
      this.stage = 3;
    },
    async confirm() {
      for (const s of this.shipments) {
        if (!this.requiresDeliveryWindow(s)) continue;
        const window=s.windows.find(w=>w.deliveryWindowOptionId===s.windowId);
        if(!window || this.readyDate>window.endDate.slice(0,10))throw new Error('Boxes must be ready by the end of every delivery window.');
        await this.operation(`delivery-${s.id}`, `${this.planPath()}/shipments/${s.id}/deliveryWindowOptions/${s.windowId}/confirmation`);
      }
      await this.operation('transportConfirmation', `${this.planPath()}/transportationOptions/confirmation`, {
        transportationSelections: this.shipments.map(s => ({shipmentId: s.id, transportationOptionId: s.option.transportationOptionId}))});
      this.stage = 4;
    },
    validateDraftBoxes() {
      if (!this.shipmentItems.length || !this.boxes.length) throw new Error('Add products and set up the boxes first.');
      const totals = new Map();
      for (const box of this.boxes) {
        if (![box.count, box.units].every(n => Number.isSafeInteger(n) && n > 0) ||
            !['length','width','height','weight'].every(k => Number.isFinite(Number(box[k])) && Number(box[k]) > 0)) throw new Error('Enter positive box specifications and whole box counts.');
        if (box.weight > 20) throw new Error('A box exceeds 20 kg. Repack it before sending.');
        for (const item of box.contents || [{msku: box.sku, quantity: box.units}]) {
          if (!Number.isSafeInteger(Number(item.quantity)) || Number(item.quantity) <= 0) throw new Error('Box contents must have positive whole quantities.');
          totals.set(item.msku, (totals.get(item.msku) || 0) + Number(item.quantity)*box.count);
        }
      }
      if (totals.size !== this.shipmentItems.length || this.shipmentItems.some(i => totals.get(i.sellerSku) !== i.quantity)) throw new Error('Box contents must match the selected product quantities.');
    },
    boxFromSpecs(item, spec, old) {
      const dims = {'Groot':[60,60,60,1600], 'Klein':[60,60,40,1000], 'Slide':[60,35,34.5,800], 'LOL':[73,68,36.5,1800], 'USA':[60,50,50,1000], 'Zwaard Doos':[103,53,33,0]};
      const d = dims[(spec.cartonType || '').trim()] || [0,0,0,0];
      const positive = value => Number.isFinite(Number(value)) && Number(value)>0;
      const sameContents = old && old.count*old.units===item.quantity;
      const units = sameContents ? old.units : item.prepType==='BOX' ? Number(item.amountCarton) : item.quantity;
      const count = sameContents ? old.count : item.prepType==='BOX' ? item.qty : 1;
      const recordedCarton = item.prepType==='BOX' && Number(units)===Number(spec.amountCarton) && positive(spec.weightCarton);
      const estimate = recordedCarton ? Number(spec.weightCarton)/1000 : positive(spec.unitWeight) && d[3] ? Math.round((Number(spec.unitWeight)*units+d[3])/10)/100 : 0;
      return {...old,sku:item.sellerSku,title:item.title,units,count,
        unitWeight:Number(spec.unitWeight) || 0,packagingWeight:d[3],
        length:positive(old?.length)?old.length:d[0],width:positive(old?.width)?old.width:d[1],height:positive(old?.height)?old.height:d[2],
        weight:old && Number(old.units)===Number(units) && positive(old.weight)?old.weight:estimate};
    },
    async prepareDraft() {
      if (!this.destinationCountry || !this.shipmentItems.length) throw new Error('Choose a country and add products.');
      const data = await this.request('/api/box-specs','POST',{marketplaceId:this.destinationCountry,mskus:this.shipmentItems.map(i=>i.sellerSku)});
      const previous = [...this.boxes.filter(b=>!b.contents),...this.individualBoxes];
      this.individualBoxes = this.shipmentItems.map(i => this.boxFromSpecs(i, data.specs?.[i.sellerSku] || {}, previous.find(b=>b.sku===i.sellerSku)));
      if (this.packingMode === 'mixed' && this.boxes.some(b=>b.contents)) {
        const totals=new Map();
        for(const box of this.boxes)for(const item of box.contents || [])
          totals.set(item.msku,(totals.get(item.msku) || 0)+Number(item.quantity)*box.count);
        const includesFullCartons=this.boxes.some(b=>(b.contents || []).some(c=>this.shipmentItems.some(i=>i.sellerSku===c.msku && i.prepType==='BOX')));
        if(includesFullCartons || totals.size!==this.shipmentItems.length || this.shipmentItems.some(i=>totals.get(i.sellerSku)!==i.quantity))
          this.setDraftPackingMode();
        else for(const box of this.boxes) {
          const first=this.individualBoxes.find(b=>b.sku===box.contents[0]?.msku) || {};
          for(const field of ['length','width','height'])if(!Number.isFinite(Number(box[field])) || Number(box[field])<=0)box[field]=first[field] || 0;
          if(!Number.isFinite(Number(box.weight)) || Number(box.weight)<=0)box.weight=this.mixedGrossWeight(box.contents,first);
        }
      } else {
        this.boxes=this.individualBoxes.map(b=>({...b}));
        if(this.packingMode==='mixed')this.setDraftPackingMode();
      }
      this.stage=1;
    },
    mixedGrossWeight(contents, carton) {
      const tare=Number(carton.packagingWeight);
      if(!Number.isFinite(tare) || tare<=0)return 0;
      let grams=tare;
      for(const item of contents) {
        const unitWeight=Number(this.individualBoxes.find(b=>b.sku===item.msku)?.unitWeight);
        if(!Number.isFinite(unitWeight) || unitWeight<=0)return 0;
        grams+=unitWeight*Number(item.quantity);
      }
      return Math.round(grams/10)/100;
    },
    buildMixedBoxes(groups) {
      const fullSkus=new Set(this.shipmentItems.filter(i=>i.prepType==='BOX').map(i=>i.sellerSku));
      const boxes=this.individualBoxes.filter(b=>fullSkus.has(b.sku)).map(b=>({...b}));
      const contentsGroups=groups || [{id:'draft',items:this.shipmentItems.filter(i=>i.prepType!=='BOX').map(i=>({msku:i.sellerSku,quantity:i.quantity}))}];
      for(const group of contentsGroups) {
        const contents=group.items.filter(i=>!fullSkus.has(i.msku)).map(i=>({...i}));
        if(!contents.length)continue;
        const first=this.individualBoxes.find(b=>b.sku===contents[0].msku) || {};
        boxes.push({sku:`mixed-${group.id}`,title:'Mixed loose units',count:1,
          ...(groups?{groupId:group.id}:{}),units:contents.reduce((n,i)=>n+Number(i.quantity),0),
          length:first.length || 0,width:first.width || 0,height:first.height || 0,
          weight:this.mixedGrossWeight(contents,first),contents});
      }
      return boxes;
    },
    setDraftPackingMode() {
      if (this.planId || this.checkpoints.packingInfo) return this.setPackingMode();
      if (this.packingMode==='separate') { this.boxes=this.individualBoxes.map(b=>({...b})); return; }
      if (this.boxes.every(b=>!b.contents)) this.individualBoxes=this.boxes.map(b=>({...b}));
      this.boxes=this.buildMixedBoxes();
    },
    assignMixedGroups() {
      const boxes=[];
      for (const box of this.boxes) {
        if(!box.contents){boxes.push(box);continue;}
        const groups=this.groups.filter(g=>box.contents.some(i=>g.items.some(item=>item.msku===i.msku)));
        if(box.contents.some(i=>!groups.some(g=>g.items.some(item=>item.msku===i.msku))))
          throw new Error('A product is missing from Amazon packing groups. Review the plan before continuing.');
        for(const group of groups) {
          const contents=box.contents.filter(i=>group.items.some(g=>g.msku===i.msku))
            .map(i=>({...i,...group.items.find(g=>g.msku===i.msku),quantity:i.quantity}));
          const split={...box,sku:`${box.sku}-${boxes.length}`,groupId:group.id,contents,
            units:contents.reduce((n,i)=>n+Number(i.quantity),0)};
          if(groups.length>1)split.weight=this.mixedGrossWeight(contents,this.individualBoxes.find(b=>b.sku===contents[0].msku) || {});
          boxes.push(split);
        }
      }
      this.boxes=boxes;
    },
    async send() {
      this.validateDraftBoxes();
      if (this.packingMode==='separate') this.individualBoxes=this.boxes.map(b=>({...b}));
      if (this.replacePlanId && !this.replacementCancelled) {
        this.task=this.replaces?'Replacing the original shipment':'Updating shipment'; this.onFeedback?.();
        const result=await this.operation('cancelOriginal',`/api/fba-new/plans/${this.replacePlanId}/cancel-for-replacement`,
          this.replaceFailedCreateOperationId?{failedCreateOperationId:this.replaceFailedCreateOperationId}:{});
        if(result.cancellationSynced)this.checkpoints.cancellationSynced={done:true};
        this.replacementCancelled=true; this.onState?.();
      }
      if (this.replacePlanId && !this.checkpoints.cancellationSynced) {
        await this.request(`/api/fba-new/plans/${this.replacePlanId}/sync-cancellation`,'POST',{});
        this.checkpoints.cancellationSynced={done:true}; this.onState?.();
      }
      this.task='Creating plan & packing options'; this.onFeedback?.();
      await this.prepare();
      this.assignMixedGroups();
      this.task='Sending boxes, delivery & transport'; this.onFeedback?.();
      await this.pack();
    },
    failedCreateOperationId() {
      const entry=this.checkpoints.create;
      const op=this.amazonResponse?.operation && typeof this.amazonResponse.operation==='object' ? this.amazonResponse.operation : this.amazonResponse;
      const failed=entry?.failed || (entry?.id && op?.operationId===entry.id && ['FAILED','FAILURE','FATAL','CANCELLED'].includes(op.operationStatus || op.status));
      return failed?entry.id:null;
    },
    canReturnToProducts() {
      return !this.busy && !this.queued && !this.cancelled && this.stage<4 && !this.pendingMutation &&
        (!this.uncertain || !!(this.planId && this.failedCreateOperationId()));
    },
    returnToProducts() {
      if(!this.canReturnToProducts())return false;
      const previous=this.checkpoints;
      if(this.planId) {
        this.replacePlanId=this.planId;this.replaceFailedCreateOperationId=this.failedCreateOperationId();
        this.replacementCancelled=false;this.checkpoints={};
      } else {
        // Reopening an edit must retain an in-progress/completed cancellation.
        this.checkpoints=Object.fromEntries(['cancelOriginal','cancellationSynced'].filter(k=>previous[k]).map(k=>[k,previous[k]]));
      }
      this.planId=null;this.packingOption=null;this.groups=[];this.placement=null;this.shipments=[];
      for(const box of [...this.boxes,...this.individualBoxes]) {
        delete box.groupId;
        for(const item of box.contents || []) {delete item.prepOwner;delete item.labelOwner;}
      }
      this.cloneSource=null;this.stage=0;this.paused=false;this.uncertain=false;
      this.error='';this.retryAction='';this.queuedAction='';this.task='';this.pollDetail='';this.amazonResponse=null;
      this.lookupVersion++;this.loadingListings=false;
      return true;
    },
    async resolveCloneItems(source, items) {
      try {
        const data=await this.request('/api/fba-new/clone-listings','POST',{
          sourceMarketplaceId:source.country,marketplaceId:this.destinationCountry,items});
        return data.items || [];
      } catch(error) {
        // Static files can update before a running Python worker reloads its routes.
        // Only fall back for a missing route, never for a structured API failure.
        if (!error.missingEndpoint) throw error;
        const mapped=[];
        for(const item of items) {
          if(!Number.isSafeInteger(Number(item.productId)) || Number(item.productId)<=0)
            throw new Error('The server has not loaded the clone endpoint and this saved product has no catalog ID. Restart the app server, then retry this shipment.');
          const data=await this.request(`/api/get_listings?marketplaceId=${encodeURIComponent(this.destinationCountry)}&productId=${encodeURIComponent(item.productId)}`);
          const rows=data.payload?.listings ?? data;
          if(!Array.isArray(rows))throw new Error('The destination listing lookup returned an invalid response.');
          const eligible=Array.from(new Map(rows.filter(i=>i.viable && i.sellerSku &&
            !i.sellerSku.startsWith('amzn.gr.') && !i.sellerSku.startsWith('Amazon.Found.') &&
            (!item.asin || i.asin===item.asin)).map(i=>[i.sellerSku,i])).values());
          const listing=eligible.find(i=>i.sellerSku===item.sellerSku) || (eligible.length===1 ? eligible[0] : null);
          if(!listing)throw new Error(`${eligible.length ? 'Several eligible SKUs; choose the product manually' : 'No eligible listing'} for ${item.title || item.sellerSku} in the destination.`);
          mapped.push({sourceSku:item.sellerSku,listing:{...listing,productId:Number(item.productId)}});
        }
        return mapped;
      }
    },
    async cloneAndSend() {
      if (!this.cloneSource) return this.send();
      if (!this.checkpoints.cloneMapped) {
        const source=this.cloneSource;
        const resolved=[];
        for (let offset=0;offset<source.items.length;offset+=10) {
          resolved.push(...await this.resolveCloneItems(source,source.items.slice(offset,offset+10)));
        }
        const mapping=new Map(resolved.map(i=>[i.sourceSku,i.listing]));
        if (mapping.size!==source.items.length || source.items.some(i=>!mapping.has(i.sellerSku))) throw new Error('Not all products could be mapped to the destination.');
        const skuMap=new Map(source.items.map(i=>[i.sellerSku,mapping.get(i.sellerSku).sellerSku]));
        if (new Set(skuMap.values()).size!==source.items.length) throw new Error('Several source products map to the same destination SKU. Adjust this copy before sending.');
        this.shipmentItems=source.items.map(i=>({...i,...mapping.get(i.sellerSku),qty:i.qty,quantity:i.quantity,amountCarton:i.amountCarton}));
        this.boxes=JSON.parse(JSON.stringify(source.boxes)).map(box=>({...box,
          sku:box.contents?box.sku:skuMap.get(box.sku),
          ...(box.contents?{contents:box.contents.map(i=>({...i,msku:skuMap.get(i.msku)}))}:{})}));
        this.individualBoxes=JSON.parse(JSON.stringify(source.individualBoxes || [])).map(b=>({...b,sku:skuMap.get(b.sku)}));
        this.packingMode=source.packingMode; this.stage=1;
        this.checkpoints.cloneMapped={done:true}; this.onState?.();
      }
      return this.send();
    }
  };
}
function escapeShipmentHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function createProductSearch(app, showResults) {
  let version = 0;
  return {
    cancel() { version++; },
    async search(query) {
      const current = ++version, country = app.destinationCountry;
      const term = query.trim();
      if (!term || !country || app.busy || app.planId) { showResults([], ''); return; }
      showResults([], 'Searching products…');
      try {
        const results = await app.request(`/api/products?q=${encodeURIComponent(term)}`);
        if (current !== version || country !== app.destinationCountry) return;
        if (!Array.isArray(results)) throw new Error('Product search returned an invalid response. Reload and try again.');
        showResults(results, results.length ? `${results.length} matching products. Select a product below.` : 'No products found. Try another name or ASIN.');
      } catch (e) {
        if (current === version && country === app.destinationCountry) showResults([], `Could not search products: ${e.message}`);
      }
    }
  };
}

function mountShipment(root) {
  if (root.dataset.initialized) return;
  root.dataset.initialized = 'true';
  let storage=null,journal=null;
  try { storage=window.sessionStorage; journal=window.localStorage; } catch {}
  const workspace=createShipmentWorkspace({userId:root.dataset.user,storage,journal,locks:navigator.locks});
  const planningToken=new URLSearchParams(window.location.search).get('planningDraft');
  if(planningToken && /^[a-zA-Z0-9-]{1,64}$/.test(planningToken)) {
    const key=`fba-planning-drafts-${root.dataset.user}-${planningToken}`;
    try {
      workspace.importPlanning(JSON.parse(storage?.getItem(key) || 'null'),planningToken);
      if(!workspace.storageError){
        storage?.removeItem(key);
        const url=new URL(window.location.href);url.searchParams.delete('planningDraft');
        window.history.replaceState(null,'',url);
      }
    } catch(e) { workspace.storageError=e.message; }
  }
  let app=workspace.active();
  const h = escapeShipmentHtml;
  const stage = root.querySelector('#fba-stage'), feedback = root.querySelector('#fba-feedback');
  const sidebar=root.querySelector('#fba-sidebar'),clonePanel=root.querySelector('#fba-clone-panel');
  let searchTimer;
  let productSearch;
  const showResults = (results, message) => {
    const container = root.querySelector('#product-results');
    if (!container) return;
    container.innerHTML = `<p role="status">${h(message)}</p><ul class="fba-search-results">${results.map(p => `<li><button type="button" class="btn btn-link" data-product="${h(p.id)}">${h(p.text)}</button></li>`).join('')}</ul>`;
  };
  const disabled = condition => condition ? ' disabled' : '';
  const action = (name, title, text, blocked = false) => `<button type="button" class="btn btn-primary" data-action="${name}" data-task="${h(title)}"${disabled(app.busy || app.queued || app.uncertain || app.cancelled || blocked)}>${text}</button>`;
  const backButton = () => `<button type="button" class="btn btn-outline-secondary" data-back-to-products${disabled(!app.canReturnToProducts() || (!!(app.planId || app.replacePlanId) && root.dataset.canReplace!=='true'))}>Back to products</button>`;
  function renderSidebar() {
    sidebar.innerHTML=`<h2>Your shipments</h2><nav>${workspace.jobs.map(job=>`<div class="fba-job-card"><button class="fba-job${job.id===workspace.activeId?' active':''}" type="button" data-select-shipment="${h(job.id)}"${job.id===workspace.activeId?' aria-current="true"':''}><strong>${h(job.label)}</strong><small>${h(FBA_DESTINATIONS.find(([id])=>id===job.destinationCountry)?.[1] || 'Choose destination')} · ${job.totalUnits} units</small><span class="fba-job-status ${job.error || job.uncertain?'attention':job.stage===4?'done':''}">${h(workspace.status(job))}</span></button>${workspace.canRemove(job)?`<button class="fba-remove-draft" type="button" data-remove-draft="${h(job.id)}" aria-label="Remove draft: ${h(job.label)}" title="Remove draft"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18M9 6V4h6v2M5 6l1 14h12l1-14M10 10v6M14 10v6"/></svg></button>`:''}</div>`).join('')}</nav>`;
  }
  function renderClonePanel() {
    if (!app.boxes.length || app.uncertain) { clonePanel.innerHTML=''; return; }
    clonePanel.innerHTML=`<section class="fba-panel"><h2>Clone to other countries</h2><p>Reuse these products, quantities and box specifications. The app finds the destination’s eligible SKUs and sends each copy automatically.</p><div class="fba-clone-options">${FBA_DESTINATIONS.filter(([id])=>id!==app.destinationCountry).map(([id,label])=>`<label><input type="checkbox" data-clone-country="${id}"${app.cloneDestinations.includes(id)?' checked':''}${disabled(app.busy || app.queued)}> ${label}</label>`).join('')}</div>${app.stage===4?`<button class="btn btn-primary" data-clone-now${disabled(!app.cloneDestinations.length)}>Clone selected countries</button>`:'<small>Selected copies are created when you send this shipment. No repeated product or box setup is needed.</small>'}</section>`;
  }
  function renderFeedback() {
    feedback.innerHTML = `<section class="fba-panel fba-progress" aria-label="Shipment progress">
      <ol>${app.steps.map((label,i) => `<li class="${app.stage === i ? 'active' : app.stage > i ? 'complete' : ''}"${app.stage === i ? ' aria-current="step"' : ''}><span>${app.stage > i ? '✓' : i+1}</span><strong>${h(label)}</strong></li>`).join('')}</ol>
      <div class="progress" role="progressbar" aria-valuenow="${app.stage*25}" aria-valuemin="0" aria-valuemax="100" aria-label="Completed shipment stages"><div class="progress-bar" style="width:${app.stage*25}%"></div></div>
      <div class="fba-next" role="status" aria-live="polite"><strong>${h(app.queued?'Queued':app.busy ? app.task : workspace.status(app))}</strong><p>${h(app.busy || app.queued ? 'This shipment keeps processing while you work on another one. Keep this workspace tab open.' : app.instructions[app.stage])}</p><small>${h(app.pollDetail)}</small></div>
      ${app.amazonResponse !== null ? `<div class="mt-3"><strong>Amazon response</strong><pre class="bg-light border rounded p-2 mt-2 mb-0" style="max-height:300px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">${h(JSON.stringify(app.amazonResponse, null, 2))}</pre></div>` : ''}
      ${app.planId ? `<p class="fba-plan">Plan: ${h(app.planId)}</p>` : ''}</section>
      ${workspace.storageError?`<div class="alert alert-warning">${h(workspace.storageError)}</div>`:''}
      ${app.paused && !app.uncertain && !app.busy && !app.queued ? '<div class="alert alert-info">This shipment was paused when the workspace closed. <button class="btn btn-sm btn-primary" data-resume-shipment>Resume shipment</button></div>':''}
      ${app.cancelled ? `<div class="alert alert-info">The original plan was cancelled for replacement. Use the edited shipment in the sidebar and discard old labels.</div>` : ''}
      ${app.error ? `<div class="alert alert-danger" role="alert">${h(app.error)} ${app.retryAction && !app.uncertain ? `<button class="btn btn-sm btn-outline-danger ms-3" data-action="retry"${disabled(app.busy)}>Retry this step</button>` : ''}${app.uncertain ? '<p class="mb-0 mt-2">Amazon may have received the request. Check this plan in Seller Central before starting another shipment.</p>' : ''}${app.stage!==1 && app.stage<4 && app.planId?`<div class="mt-3">${backButton()}</div>`:''}</div>` : ''}`;
  }
  function render() {
    productSearch?.cancel(); clearTimeout(searchTimer);
    app=workspace.active();
    const searchJobId=app.id;
    productSearch=createProductSearch(app,(...args)=>{if(workspace.activeId===searchJobId)showResults(...args);});
    renderSidebar(); renderFeedback(); renderClonePanel();
    const locked = app.busy || app.queued || !!app.planId || app.cancelled || app.uncertain;
    if (app.stage === 0) {
      const countries = [['','Select country'],['A1PA6795UKMFR9','Germany'],['A13V1IB3VIYZZH','France'],['A1RKKUPIHCS9HS','Spain'],['APJ6JRA9NG5V4','Italy'],['A1F83G8C2ARO7P','United Kingdom']];
      stage.innerHTML = `<section class="fba-panel"><h2>1. Destination &amp; products</h2><fieldset${disabled(locked)}>
        <label for="destination-country">Destination country</label><select id="destination-country" class="form-select">${countries.map(([id,label]) => `<option value="${id}"${app.destinationCountry===id ? ' selected' : ''}>${label}</option>`).join('')}</select>
        <label for="product-search" class="mt-3">Search by product name or ASIN</label><input id="product-search" class="form-control" type="search" placeholder="Type a product name or ASIN" autocomplete="off" aria-describedby="search-help"${disabled(!app.destinationCountry || locked)}>
        <small id="search-help">${app.destinationCountry ? 'Type to search, then select a matching product.' : 'Select a destination to search products.'}</small><div id="product-results"></div>
        ${app.loadingListings ? '<p role="status">Checking available listings…</p>' : app.searched && !app.listings.length ? '<p role="status">No eligible listings found for this destination. Try another product.</p>' : ''}
        ${app.suggestionStatus ? `<p role="status">${h(app.suggestionStatus)}</p>` : ''}
        ${app.listings.map((item,index) => `<div class="fba-listing"><div><strong>${h(item.title)}</strong><small>${h(item.sellerSku)}</small></div><select class="form-select" aria-label="Packing type" data-listing="${index}" data-field="prepType"><option value="BOX"${item.prepType==='BOX' ? ' selected' : ''}>Full cartons</option><option value="UNIT"${item.prepType==='UNIT' ? ' selected' : ''}>Loose units</option></select><input class="form-control" type="number" min="1" step="1" aria-label="Quantity" value="${h(item.qty)}" data-listing="${index}" data-field="qty"><small>${item.prepType==='BOX' ? `${h(item.amountCarton)} units/carton` : 'units'}</small><button class="btn btn-outline-primary" data-add="${index}">Add</button></div>`).join('')}
        ${app.listings.map((item,index)=>app.hasSuggestion(item)?`<p>Amazon recommends <strong>${h(item.suggestion.quantity)} units</strong> for ${h(item.title)}.${item.prepType==='BOX' && item.suggestion.quantity>0 && Number(item.amountCarton)>0?` Full cartons: ${h(Math.max(1, Math.round(item.suggestion.quantity/Number(item.amountCarton))))} × ${h(item.amountCarton)} = ${h(Math.max(1, Math.round(item.suggestion.quantity/Number(item.amountCarton)))*Number(item.amountCarton))} units.`:''}${item.suggestion.shipDate?` Ship date: ${h(item.suggestion.shipDate)}.`:''} ${item.suggestion.quantity>0?`<button type="button" class="btn btn-sm btn-outline-primary" data-use-suggestion="${index}">Use suggestion</button>`:''}</p>`:'').join('')}
        ${app.shipmentItems.length ? `<div class="table-responsive"><table class="table"><thead><tr><th>Product</th><th>Packing quantity</th><th>Total units</th><th></th></tr></thead><tbody>${app.shipmentItems.map((i,index) => `<tr><td><strong>${h(i.title)}</strong><small>${h(i.sellerSku)}</small></td><td><input class="form-control" style="max-width:100px" aria-label="Quantity for ${h(i.title)}" type="number" min="1" step="1" data-item="${index}" value="${h(i.qty)}"><small>${i.prepType==='BOX'?'cartons':'loose units'}</small></td><td data-item-total="${index}">${h(i.quantity)}</td><td><button class="btn btn-sm btn-outline-danger" data-remove="${index}">Remove</button></td></tr>`).join('')}</tbody></table></div>` : ''}</fieldset>
        ${app.replacePlanId && app.replaces?'<p>Sending this edited shipment cancels the original Amazon plan and creates a replacement. Discard the original labels. Dispatched shipments cannot be replaced here.</p>':''}
        <div class="fba-actions"><span>${app.shipmentItems.length} products · ${app.totalUnits} units</span>${action('prepareDraft','Loading box specifications','Continue to boxes',app.loadingListings || !app.shipmentItems.length || !app.destinationCountry)}</div></section>`;
    } else if (app.stage === 1) {
      stage.innerHTML = `<section class="fba-panel"><h2>2. Check every box</h2><p>Check each box’s contents, outside dimensions and actual gross weight, including packaging. Box count × units per box must match each product’s total.</p>
        <fieldset${disabled(app.busy || app.queued || !!app.checkpoints.packingInfo || app.cancelled)}>
        ${app.boxes.map((box,index) => `<div class="fba-box"><h3>${h(box.title)}</h3><p>${box.contents ? h(box.contents.map(i => `${i.msku}: ${i.quantity} units`).join(' · ')) : h(`${box.count} boxes × ${box.units} units · ${box.sku}`)}</p><div class="fba-grid">${(box.contents ? ['length','width','height','weight'] : ['count','units','length','width','height','weight']).map(field => `<label>${h({count:'Number of identical boxes',units:'Units per box',length:'Length (cm)',width:'Width (cm)',height:'Height (cm)',weight:'Gross weight per box (kg)'}[field])}<input class="form-control" type="number" min="${['count','units'].includes(field) ? '1' : '0.01'}" step="${['count','units'].includes(field) ? '1' : '0.01'}" value="${h(box[field])}" data-box="${index}" data-field="${field}"></label>`).join('')}</div></div>`).join('')}</fieldset>
        <p>Full cartons use the saved carton weight when available; other weights are estimated from product weights and packaging. Check against the packed box’s actual gross weight. Missing weight data requires manual entry.</p>
        ${app.replacePlanId && app.replaces?'<p>Sending cancels the original Amazon plan and replaces it with these contents. Discard the old labels.</p>':''}
        <p>Sending automatically confirms transport and accepts Amazon partnered UPS charges, or selects your own DPD carrier for the UK. Boxes are ready from tomorrow. Amazon schedules UPS delivery; DPD uses the next Amazon delivery window starting after today.</p>
        <div class="fba-actions">${backButton()}${action('sendNext','Sending shipment automatically',app.replacePlanId && app.replaces?'Replace & start next shipment':'Send & start next shipment')}</div></section>`;
    } else if (app.stage === 2) {
      stage.innerHTML = `<section class="fba-panel"><h2>Finding transport automatically</h2><p>Ready to ship: ${h(app.readyDate)}. Checking carrier availability before confirming the destination.</p>${app.busy ? '' : action('send','Sending shipment automatically','Resume sending')}</section>`;
    } else if (app.stage === 3) {
      stage.innerHTML = `<section class="fba-panel"><h2>Confirming transport automatically</h2>${app.shipments.map(s => `<div class="fba-box"><h3>${h(s.id)}</h3><p>${h(app.carrierLabel(s.option))}</p><p>${h(app.quoteLabel(s.option))}</p><small>${h(app.windowLabel(s))}</small></div>`).join('')}${!app.busy?action('send','Sending shipment automatically','Resume sending'):''}</section>`;
    } else {
      stage.innerHTML = `<section class="fba-panel"><h2>${app.cancelled?'Original shipment replaced':'Shipment confirmed'}</h2><p>${app.cancelled?'Use the edited shipment in the sidebar.':'Your boxes and transport are confirmed with Amazon.'}</p>${app.shipments.map(s=>`<div class="fba-box"><h3>${h(s.id)}</h3><p>${h(app.carrierLabel(s.option))} · ${h(app.quoteLabel(s.option))}</p><small>${h(app.windowLabel(s))}</small></div>`).join('')}<div class="table-responsive"><table class="table"><thead><tr><th>Product</th><th>Units</th></tr></thead><tbody>${app.shipmentItems.map(i=>`<tr><td>${h(i.title)}<small>${h(i.sellerSku)}</small></td><td>${h(i.quantity)}</td></tr>`).join('')}</tbody></table></div><a class="btn btn-primary" href="/list_shipments_with_boxes">Open shipments &amp; labels</a>${!app.cancelled && root.dataset.canReplace==='true'?'<button class="btn btn-outline-secondary ms-2" data-edit-shipment>Edit &amp; replace shipment</button>':''}</section>`;
    }
  }
  root.addEventListener('input', event => {
    const el = event.target;
    if (el.id === 'product-search') {
      productSearch.cancel(); clearTimeout(searchTimer);
      searchTimer = setTimeout(() => productSearch.search(el.value), 250);
    } else if (el.dataset.box !== undefined) app.boxes[Number(el.dataset.box)][el.dataset.field] = Number(el.value);
    else if (el.dataset.listing !== undefined && el.dataset.field === 'qty') app.listings[Number(el.dataset.listing)].qty = Number(el.value);
    else if (el.dataset.item !== undefined) {
      const item=app.shipmentItems[Number(el.dataset.item)]; item.qty=Number(el.value);
      item.quantity=item.prepType==='BOX'?item.qty*Number(item.amountCarton):item.qty;
      root.querySelector(`[data-item-total="${el.dataset.item}"]`).textContent=item.quantity;
    }
    if (el.id!=='product-search') workspace.touch(app);
  });
  root.addEventListener('change', event => {
    const el = event.target;
    if (el.id === 'destination-country') { app.destinationCountry = el.value; app.onDestinationChange(); render(); }
    else if (el.dataset.field === 'prepType') { app.listings[Number(el.dataset.listing)].prepType = el.value; render(); }
    else if (el.dataset.cloneCountry) {
      app.cloneDestinations=Array.from(root.querySelectorAll('[data-clone-country]:checked')).map(input=>input.dataset.cloneCountry);
      const cloneButton=root.querySelector('[data-clone-now]'); if(cloneButton)cloneButton.disabled=!app.cloneDestinations.length;
    }
    workspace.touch(app);
  });
  root.addEventListener('keydown', event => {
    if (event.target.id !== 'product-search') return;
    if (event.key === 'ArrowDown' || event.key === 'Enter') {
      const first = root.querySelector('[data-product]');
      if (first) { event.preventDefault(); event.key === 'Enter' ? first.click() : first.focus(); }
    } else if (event.key === 'Escape') { productSearch.cancel(); root.querySelector('#product-results').textContent = ''; }
  });
  root.addEventListener('click', async event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.hasAttribute('data-new-shipment')) { workspace.newShipment(); return; }
    if (button.dataset.selectShipment) { workspace.select(button.dataset.selectShipment); return; }
    if (button.dataset.removeDraft) { workspace.remove(workspace.jobs.find(job=>job.id===button.dataset.removeDraft)); return; }
    if (app.busy || app.queued) return;
    const selectedJob=app;
    if (button.dataset.product !== undefined && !app.planId) {
      const pending = selectedJob.fetchListings(button.dataset.product); render(); await pending; workspace.touch(selectedJob,true);
    } else if (button.dataset.useSuggestion !== undefined) { app.useSuggestion(app.listings[Number(button.dataset.useSuggestion)]); workspace.touch(app,true); }
    else if (button.dataset.add !== undefined) { app.addToShipment(app.listings[Number(button.dataset.add)]); workspace.touch(app,true); }
    else if (button.dataset.remove !== undefined && !app.planId) { app.shipmentItems.splice(Number(button.dataset.remove),1); workspace.touch(app,true); }
    else if (button.hasAttribute('data-back-to-products')) await workspace.backToProducts(app);
    else if (button.hasAttribute('data-edit-shipment')) workspace.edit(app);
    else if (button.hasAttribute('data-clone-now')) {
      try { workspace.cloneTo(app,app.cloneDestinations); }
      catch(e) { app.error=e.message;workspace.touch(app,true); }
    } else if (button.hasAttribute('data-resume-shipment') || button.dataset.action==='retry') workspace.enqueue(app,app.retryAction || app.queuedAction || (app.cloneSource?'cloneAndSend':'send'));
    else if (button.dataset.action==='sendNext') {
      try { workspace.send(app); workspace.newShipment(); }
      catch(e) { app.error=e.message;workspace.touch(app,true); }
    } else if (button.dataset.action) workspace.enqueue(app,button.dataset.action);
  });
  workspace.onChange=(job,full)=>{
    renderSidebar();
    if (!job || job.id===workspace.activeId) full?render():renderFeedback();
  };
  window.addEventListener('beforeunload',e=>{
    if(workspace.jobs.some(job=>job.busy || job.queued || job.pendingMutation)) {e.preventDefault();e.returnValue='';}
  });
  render();
  return workspace;
}

if (typeof document !== 'undefined') {
  const boot = () => { const root = document.getElementById('fba-new'); if (root) mountShipment(root); };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, {once:true});
  else boot();
}
if (typeof module !== 'undefined') module.exports = {createShipment, createProductSearch, escapeShipmentHtml};
