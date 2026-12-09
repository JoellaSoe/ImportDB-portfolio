"""Carton-aware replenishment and approximate packing of editable local drafts."""
import copy
import math
import hashlib
import json
from datetime import date, timedelta
from itertools import permutations

from fba_planning import DE, EU, MARKETS, local_today
from fba_seasonality import demand, cover_days

CARTONS = {'Groot': (60, 60, 60, 1600), 'Klein': (60, 60, 40, 1000),
           'Slide': (60, 35, 34.5, 800), 'LOL': (73, 68, 36.5, 1800), 'USA': (60, 50, 50, 1000)}
REORDER_DAYS = 7
PREPARE_DAYS = 14
FILLER_DAYS = 21
BOX_FILL_TARGET = 0.9
TIGHT_CARTON_FILL = 0.75


class PackageSpaceEstimate:
    """Approximate gaps left by missing packages in a mostly full known carton.

    This does not infer the actual carton layout or interlocking packaging.
    Each missing package provides one separate, package-shaped spare space.
    """

    def __init__(self, dimensions, count):
        self.spaces = [tuple(dimensions)] * count

    def take(self, dimensions, count):
        if not all(dimensions):
            return 0
        orientations = sorted(set(permutations(dimensions)))
        packed = 0
        while packed < count:
            choices = []
            for index, space in enumerate(self.spaces):
                for size in orientations:
                    if all(a <= b + 1e-6 for a, b in zip(size, space)):
                        slack = tuple(max(0, b-a) for a, b in zip(size, space))
                        choices.append((math.prod(space)-math.prod(size), tuple(sorted(slack)), index, size))
            if not choices:
                break
            _, _, index, size = min(choices)
            space = self.spaces.pop(index)
            # Disjoint slices: no leftover space can be reused by two products.
            for axis in range(3):
                remainder = list(space)
                remainder[:axis] = size[:axis]
                remainder[axis] = max(0, space[axis]-size[axis])
                if min(remainder) > 1e-6:
                    self.spaces.append(tuple(remainder))
            packed += 1
        return packed


def positive(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError):
        return None


def nearest_full_quantity(amount, capacity, limit):
    candidates={0}
    for count in {math.floor(amount/capacity),math.ceil(amount/capacity),math.floor(limit/capacity)}:
        quantity=count*capacity
        if 0<=quantity<=limit:candidates.add(quantity)
    return min(candidates,key=lambda q:(abs(q-amount),-q))


def product_key(row):
    return f"{row['pool']}:{row['asin']}"


def listing_options(rows,destination):
    groups={}
    for row in rows:
        if not row['asin']:continue
        for member in row['members']:
            if member['market']!=destination or member['catalog'].get('active')==0:continue
            group=groups.setdefault(product_key(row),{'key':product_key(row),'title':row['title'],'options':{}})
            group['options'][member['sku']]={'sku':member['sku'],'sales30':member['health'].get('sales30')}
    return [{**g,'options':sorted(g['options'].values(),key=lambda o:(-(o['sales30'] or 0),o['sku']))} for g in groups.values() if len(g['options'])>1]


def prefer_listings(rows,preferences):
    groups={}
    for row in rows:
        if row['asin']:groups.setdefault(product_key(row),[]).append(row)
        row.update(listingNote='',preferredSku=None,chosenListing=True)
    for key,variants in groups.items():
        best=max(variants,key=lambda r:((r['sales30'] or 0),(r['sales7'] or 0),(r['sales90'] or 0),r['id']))
        wanted=preferences.get(key)
        chosen=next((r for r in variants if any(m['sku']==wanted for m in r['members'])),None) if wanted else best
        if chosen is None:raise ValueError('A selected test SKU is no longer available. Choose the listing again.')
        if wanted:
            chosen['preferredSku']=wanted;chosen['sku']=wanted
            chosen['listingNote']='Test listing selected explicitly.'
            if (chosen['rate'] or 0)<(best['rate'] or 0) and not best['reasons']:
                chosen['rate']=best['rate'];chosen['target']=best['target']
                for field in ['baselineRate','forecastDate','leadDays','dispatchDays','forecastStart','forecastEnd']:
                    if field in best:chosen[field]=best[field]
                chosen['coverDays']=cover_days(chosen,chosen['available'])
                horizon=30+chosen.get('leadDays',0)
                chosen['need']=max(0,math.ceil(demand(chosen,horizon)-chosen['effective']-1e-9)) if chosen['effective'] is not None else None
                chosen['reasons']=[r for r in chosen['reasons'] if r!='FBA sales history is unavailable; no zero-sales assumption is made.']
                chosen['listingNote']+=' Quantity uses the established sales pace of '+best['sku']+'; FNSKU stock stays separate.'
                if not chosen['reasons'] and chosen['effective'] is not None and (chosen['warehouse'] or 0)>0:chosen['action']='Send'
        if chosen['action']=='Hold' and not chosen['reasons'] and (chosen['need'] or 0)>0 and (chosen['warehouse'] or 0)>0:chosen['action']='Send'
        for row in variants:
            if row is chosen:continue
            row['chosenListing']=False
            if row['action']=='Send':row['action']='Hold';row['send']=0
            row['listingNote']='Replenishment uses '+chosen['sku']+' for this product. This FNSKU stock remains separate.'


def recommendations(rows,preferences=None):
    rows = copy.deepcopy(rows)
    prefer_listings(rows,preferences or {})
    budgets = {}
    for row in rows:
        if row['inventoryId'] and row['warehousePieces'] is not None:
            pieces = max(0, int(row['warehousePieces']))
            budgets[row['inventoryId']] = min(budgets.get(row['inventoryId'], pieces), pieces)
    for row in rows:
        row.update(rawSend=row['send'], fullCartons=0, looseUnits=0, fillerUnits=0, packingNote='', reviewDate=None,supplyCoverDays=None,sendTiming='',stockAllocationNote='')
        capacity = positive(row.get('carton'))
        capacity = int(capacity) if capacity and capacity.is_integer() else None
        rate = positive(row['rate'])
        supply_cover=cover_days(row,row['effective'])
        if supply_cover is not None:row['supplyCoverDays']=round(supply_cover,1)
        if row['action']=='Send' and rate and supply_cover>PREPARE_DAYS:
            row['send']=0
            row['action']='Awaiting stock' if row['available']==0 and (row['inbound'] or row['transfer'] or row['processing']) else 'Hold'
            row['packingNote']='Enough combined Amazon supply remains. Recheck at 14 forecast days remaining for the seasonal receiving allowance.' if row.get('dispatchDays',REORDER_DAYS)>REORDER_DAYS else 'Enough combined Amazon supply remains. Prepare within 14 days of supply; aim to send around 7 days left.'
        elif row['action'] == 'Send' and capacity and rate:
            local = row['warehouse']
            if row['inventoryId']:
                local = min(local, budgets[row['inventoryId']] // row['multiplier'])
            if local<row['warehouse']:row['stockAllocationNote']=f"Shared stock budget available for this pool: {local} of {row['warehouse']} local units. Other suggestions or lower stock snapshots limit the remainder."
            # Rounding and small warehouse leftovers may extend the target by
            # at most two weeks. They never justify a large slow-selling overstock.
            limit = min(local, max(0, math.floor(demand(row,44) - row['effective']+1e-9)))
            quantity = nearest_full_quantity(row['target'], capacity, limit)
            if quantity:
                ideal=capacity*math.floor(row['target']/capacity+0.5)
                if ideal>limit and quantity<min(row['target'],limit):
                    quantity=min(row['target'],limit)
                    row['packingNote']='Another full carton exceeds the available stock or coverage limit. The remaining monthly quantity goes in mixed packing.'
                remainder = local - quantity
                if 0 < remainder <= max(1, math.ceil(demand(row,REORDER_DAYS)-1e-9)) and local <= limit:
                    quantity = local
                    row['packingNote'] = 'Small warehouse remainder added to a mixed box.'
                row['fullCartons'], row['looseUnits'] = divmod(quantity, capacity)
                if row['inventoryId']:
                    budgets[row['inventoryId']] -= quantity * row['multiplier']
            else:
                quantity=min(row['target'],limit)
                row['looseUnits']=quantity
                row['packingNote']='Loose units for a ready-made mixed box, capped by one month of demand and available local stock.'
            row['send'] = quantity
            dispatch=row.get('dispatchDays',REORDER_DAYS)
            row['sendTiming']='Due now · seasonal receiving allowance' if dispatch>REORDER_DAYS and supply_cover<=dispatch else 'Due now' if supply_cover<=REORDER_DAYS else 'Prepare soon · aim to send around 7 days left'
            if not row['fullCartons'] and quantity and row['inventoryId']:
                budgets[row['inventoryId']] -= quantity * row['multiplier']
            if not quantity:row['action']='Hold'
        elif row['action'] == 'Send':
            row['send']=None;row['action']='Review data'
            row['packingNote'] = 'Units per carton are missing; enter packing quantities manually.'
    for row in rows:
        rate=positive(row['rate']);capacity=positive(row.get('carton'))
        capacity=int(capacity) if capacity and capacity.is_integer() else None
        if row['action'] in {'Hold','Awaiting stock'} and row['chosenListing'] and not row['reasons'] and capacity and rate and row['effective'] is not None and PREPARE_DAYS<cover_days(row,row['effective'])<=FILLER_DAYS and (row['warehouse'] or 0)>0:
            local=row['warehouse']
            if row['inventoryId']:local=min(local,budgets[row['inventoryId']]//row['multiplier'])
            if local<row['warehouse']:row['stockAllocationNote']=f"Shared stock budget available for this pool: {local} of {row['warehouse']} local units. Other suggestions or lower stock snapshots limit the remainder."
            row['fillerUnits']=min(row['target'],local,max(0,math.floor(demand(row,44)-row['effective']+1e-9)))
            if row['fillerUnits']:
                row['action']='Fill box'
                row['packingNote']='Optional early filler for a departing mixed box; it does not create a separate shipment.'
                if row['inventoryId']:budgets[row['inventoryId']]-=row['fillerUnits']*row['multiplier']
        if rate and row['effective'] is not None:
            supply = row['effective'] + (row['send'] or 0)
            days = max(1, math.floor(cover_days(row,supply) - row.get('dispatchDays',REORDER_DAYS)))
            row['reviewDate'] = (date.fromisoformat(row['forecastDate']) + timedelta(days=days)).isoformat() if row.get('forecastDate') else (local_today()+timedelta(days=days)).isoformat()
        if capacity and row['send']:
            parts = []
            if row['fullCartons']:
                parts.append(f"{row['fullCartons']} full cartons × {capacity}")
            if row['looseUnits']:
                parts.append(f"{row['looseUnits']} loose units for mixed packing")
            row['packingSummary'] = ' + '.join(parts)
        else:
            row['packingSummary'] = ''
        if row['fillerUnits']:row['packingSummary']=f"Up to {row['fillerUnits']} loose units to fill a mixed box"
        row['draftable'] = row['action'] == 'Send' and bool(capacity) and not row['reasons']
    return rows


def mixed_box_suggestions(rows,destination):
    candidates=[];warnings=[]
    for row in rows:
        if destination not in row['markets']:continue
        filler=bool(row.get('fillerUnits'))
        if not filler and (not row.get('draftable') or not row['looseUnits']):continue
        loose=copy.deepcopy(row);loose['fullCartons']=0;loose['looseUnits']=row['fillerUnits'] if filler else row['looseUnits']
        loose['send']=loose['looseUnits'];loose['draftable']=True;loose['boxFiller']=filler
        # Validate packing independently; fillers cannot start a real box.
        validation={**loose,'boxFiller':False}
        try:build_drafts([validation],destination)
        except ValueError as exc:
            warnings.append(f"{row['title']}: {exc}");continue
        candidates.append(loose)
        if len(candidates)==100:break
    result=[]
    if candidates:
        drafts=[]
        while candidates:
            try:
                drafts=build_drafts(candidates,destination);break
            except ValueError as exc:
                if 'over 100 drafts' not in str(exc):raise
                omitted=candidates.pop();warnings.append(f"{omitted['title']}: more boxes are due than can be shown in one batch.")
        for draft in drafts:
            key=hashlib.sha256(json.dumps(draft,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:20]
            result.append({'id':key,'draft':draft})
    return {'boxes':result,'warnings':warnings}


def packing_spec(meta,mixed=False):
    kind = (meta.get('cartonType') or '').strip()
    dims = CARTONS.get(kind)
    capacity = positive(meta.get('carton'))
    unit_weight = positive(meta.get('unitWeight'))
    carton_weight = positive(meta.get('cartonWeight'))
    unit_dims=[positive(meta.get(k)) for k in ['unitLength','unitWidth','unitHeight']]
    measured_volume=positive(meta.get('unitVolume')) or (math.prod(unit_dims) if all(unit_dims) else None)
    if not capacity or not capacity.is_integer():
        raise ValueError('Carton type or units per carton are missing. Update the product packing data.')
    if not unit_weight and carton_weight:
        unit_weight = carton_weight / capacity  # conservative: includes a packaging share
    if not unit_weight:
        raise ValueError('Product and carton weights are missing. Update the product packing data.')
    known_carton=bool(dims)
    if not dims and mixed and measured_volume:
        fitting=[(name,box) for name,box in CARTONS.items() if measured_volume*1.15<=math.prod(box[:3]) and
                 unit_weight+box[3]<=20000 and (not all(unit_dims) or all(a<=b for a,b in zip(sorted(unit_dims),sorted(box[:3]))))]
        if fitting:kind,dims=min(fitting,key=lambda pair:math.prod(pair[1][:3]))
    if not dims:raise ValueError('Carton type or product size is missing. Update the product packing data.')
    volume = max(math.prod(dims[:3]) / capacity if known_carton else 0, (measured_volume or 0) * 1.15)
    return {'kind': kind, 'dims': dims, 'capacity': int(capacity), 'unitWeight': unit_weight,
            'unitVolume': volume, 'cartonWeight': carton_weight or unit_weight * capacity + dims[3],
            'unitDimensions': unit_dims, 'knownCarton': known_carton}


def build_drafts(rows, destination):
    """One SKU per full-carton draft; one mixed box per loose-unit draft."""
    if destination not in MARKETS:
        raise ValueError('Choose a supported destination.')
    drafts, loose = [], []
    for row in rows:
        if not row.get('draftable'):
            raise ValueError(f"{row['title']}: this recommendation cannot create a draft. Refresh the planning list.")
        if destination not in row['markets'] and not (row['pooled'] and destination in EU):
            raise ValueError(f"{row['title']}: choose a destination belonging to this stock pool.")
        members=[m for m in row['members'] if m['market']==destination]
        member=next((m for m in members if m['sku']==row.get('preferredSku')),None)
        if member is None and members:
            member=max(members,key=lambda m:((m['health'].get('sales30') or 0),(m['health'].get('sales7') or 0),m['sku']))
        if not member:
            raise ValueError(f"{row['title']}: no destination listing is available in the snapshot.")
        meta=member['catalog']
        if member['catalogAge']>24 or meta.get('catalogMatches')!=1 or meta.get('active')==0:
            raise ValueError(f"{row['title']}: destination product data is stale, ambiguous or inactive. Refresh before creating drafts.")
        if meta.get('inventoryId')!=row['inventoryId'] or int(meta.get('multiplier') or 1)!=row['multiplier']:
            raise ValueError(f"{row['title']}: destination stock mapping differs from this recommendation. Review the product mapping.")
        spec = packing_spec(member['catalog'],mixed=not row['fullCartons'])
        if spec['capacity']!=int(row['carton']):
            raise ValueError(f"{row['title']}: destination carton quantities differ. Refresh the recommendation.")
        item = {'sellerSku': member['sku'], 'title': row['title'], 'asin': row['asin'],
                'productId': meta['productId'], 'amountCarton': spec['capacity']}
        count, remainder = row['fullCartons'], row['looseUnits']
        if count:
            if spec['cartonWeight'] > 20000:
                raise ValueError(f"{row['title']}: the saved full carton exceeds 20 kg. Adjust the packing data.")
            box = {'sku': item['sellerSku'], 'title': item['title'], 'count': count, 'units': spec['capacity'],
                   'length': spec['dims'][0], 'width': spec['dims'][1], 'height': spec['dims'][2],
                   'weight': round(spec['cartonWeight'] / 1000, 2), 'unitWeight': spec['unitWeight'],
                   'packagingWeight': spec['dims'][3]}
            drafts.append({'label': f"{MARKETS[destination]} · {item['title']}", 'destinationCountry': destination,
                'shipmentItems': [{**item, 'prepType': 'BOX', 'qty': count, 'quantity': count * spec['capacity']}],
                'boxes': [box], 'individualBoxes': [box], 'packingMode': 'separate', 'stage': 1})
        if remainder:
            if row.get('boxFiller'):item['planningTiming']=f"Early box filler · {row['supplyCoverDays']} days of supply"
            loose.append({'item': item, 'spec': spec, 'remaining': remainder,'filler':bool(row.get('boxFiller'))})
    # Larger estimated units first; fill one physical mixed box at a time.
    loose.sort(key=lambda r: (r['filler'],-r['spec']['unitVolume'],r['item']['sellerSku']))
    while any(r['remaining'] and not r['filler'] for r in loose):
        first = next(r for r in loose if r['remaining'] and not r['filler'])
        used_volume = 0; grams = first['spec']['dims'][3]; contents = []; items = []; individual = []
        dims = first['spec']['dims']; box_volume = math.prod(dims[:3])
        gaps = None
        for entry in loose:
            spec = entry['spec']
            if entry['filler'] and max(used_volume/box_volume,grams/20000)>=BOX_FILL_TARGET:continue
            unit_dims = spec['unitDimensions']
            if all(unit_dims) and any(a > b for a, b in zip(sorted(unit_dims), sorted(dims[:3]))):
                continue
            fit = min(entry['remaining'], math.floor((box_volume - used_volume + 1e-6) / spec['unitVolume']),
                      math.floor((20000 - grams + 1e-6) / spec['unitWeight']))
            if entry['filler']:
                fit=min(fit,max(0,math.ceil((BOX_FILL_TARGET*box_volume-used_volume)/spec['unitVolume'])),
                        max(0,math.ceil((BOX_FILL_TARGET*20000-grams)/spec['unitWeight'])))
            if gaps is not None:
                fit = gaps.take(unit_dims, fit)
            if fit <= 0:
                continue
            # Known carton counts allow nesting/orientations that a rigid 3D
            # model cannot reconstruct. Near capacity, however, dispersed air
            # must not become one imaginary gap for extra products.
            if entry is first and spec['knownCarton'] and all(unit_dims) and TIGHT_CARTON_FILL <= fit/spec['capacity'] <= 1 and spec['capacity']-fit <= 128:
                gaps = PackageSpaceEstimate(unit_dims, spec['capacity']-fit)
            entry['remaining'] -= fit; used_volume += fit * spec['unitVolume']; grams += fit * spec['unitWeight']
            item = {**entry['item'], 'prepType': 'UNIT', 'qty': fit, 'quantity': fit}
            items.append(item); contents.append({'msku': item['sellerSku'], 'quantity': fit})
            individual.append({'sku': item['sellerSku'], 'title': item['title'], 'units': fit, 'count': 1,
                'length': dims[0], 'width': dims[1], 'height': dims[2], 'unitWeight': spec['unitWeight'],
                'packagingWeight': dims[3], 'weight': round((fit * spec['unitWeight'] + dims[3]) / 1000, 2)})
        if not contents:
            raise ValueError(f"{first['item']['title']}: loose units do not fit the estimated carton or 20 kg limit.")
        # Shrink an underfilled box when all chosen products still fit safely.
        product_grams=grams-dims[3]
        included={item['msku'] for item in contents}
        unit_sizes=[entry['spec']['unitDimensions'] for entry in loose if entry['item']['sellerSku'] in included]
        fitting=[box for box in CARTONS.values() if used_volume<=math.prod(box[:3])+1e-6 and product_grams+box[3]<=20000 and
                 all(not all(size) or all(a<=b for a,b in zip(sorted(size),sorted(box[:3]))) for size in unit_sizes)]
        # Spare-package estimates depend on this known carton's capacity.
        if fitting and gaps is None:dims=min(fitting,key=lambda box:(math.prod(box[:3]),box[3]))
        grams=product_grams+dims[3];box_volume=math.prod(dims[:3])
        for single in individual:
            single.update(length=dims[0],width=dims[1],height=dims[2],packagingWeight=dims[3],weight=round((single['units']*single['unitWeight']+dims[3])/1000,2))
        box = {'sku': 'mixed-draft', 'title': 'Mixed loose units', 'count': 1, 'units': sum(i['quantity'] for i in contents),
               'length': dims[0], 'width': dims[1], 'height': dims[2], 'weight': math.ceil((grams - 1e-6) / 10) / 100,
               'contents': contents,'fillPercent':round(used_volume/box_volume*100,1),'weightPercent':round(grams/20000*100,1),
               'packingEstimate':('Spare package spaces estimated using product dimensions; actual orientation and nesting may differ.' if gaps is not None
                                  else 'Volume and individual product sizes estimated; check the actual arrangement.')}
        drafts.append({'label': f"{MARKETS[destination]} · Mixed box {sum(bool(d['boxes'][0].get('contents')) for d in drafts) + 1}",
            'destinationCountry': destination, 'shipmentItems': items, 'boxes': [box], 'individualBoxes': individual,
            'packingMode': 'mixed', 'stage': 1})
        if len(drafts) > 100:
            raise ValueError('This selection creates over 100 drafts. Choose fewer products.')
    return drafts
