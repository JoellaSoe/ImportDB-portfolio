"""Read-only FBA planning. Stock pools are physical FNSKUs, not country totals."""
import csv
import io
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fba_restock import cache_directory, local_today, read_encrypted, MAX_BYTES
from fba_seasonality import forecast, cover_days, demand

MARKETS = {'A1PA6795UKMFR9':'Germany','A13V1IB3VIYZZH':'France',
           'A1RKKUPIHCS9HS':'Spain','APJ6JRA9NG5V4':'Italy','A1F83G8C2ARO7P':'United Kingdom'}
DE = 'A1PA6795UKMFR9'
UK = 'A1F83G8C2ARO7P'
EU = set(MARKETS) - {UK}
COUNTRIES={DE:'DE',UK:'GB','A13V1IB3VIYZZH':'FR','A1RKKUPIHCS9HS':'ES','APJ6JRA9NG5V4':'IT'}
REPORT_TYPES = {'health':'GET_FBA_INVENTORY_PLANNING_DATA', 'pan':'GET_PAN_EU_OFFER_STATUS',
                'charges':'GET_FBA_FULFILLMENT_LONGTERM_STORAGE_FEE_CHARGES_DATA'}


def planning_directory():
    return cache_directory() / 'planning'


def latest_snapshot(kind, market, directory=None, before=None):
    directory = Path(directory) if directory is not None else planning_directory()
    candidates=[]
    for path in directory.glob(f'{kind}-????-??-??-{market}.enc'):
        try:
            stamp=date.fromisoformat(path.name[len(kind)+1:len(kind)+11])
        except ValueError:
            continue
        if stamp<=(before or local_today()):
            candidates.append((stamp,path))
    return read_encrypted(max(candidates,key=lambda p:p[0])[1]) if candidates else None


def number(value):
    if value is None or str(value).strip() in {'','--','N/A','n/a'}:
        return None
    try:
        result=Decimal(str(value))
        return float(result) if result.is_finite() and result>=0 else None
    except InvalidOperation:
        return None


def tsv_rows(payload):
    if len(payload)>MAX_BYTES:
        raise ValueError('Planning report is too large.')
    reader=csv.DictReader(io.StringIO(payload.decode('utf-8-sig')),delimiter='\t')
    normalize=lambda k:re.sub('[^a-z0-9]','',k.lower())
    fields={normalize(k):k for k in reader.fieldnames or []}
    for row in reader:
        yield {key:(row.get(name) or '').strip() for key,name in fields.items()}


def parse_report(kind,payload):
    items={}
    for row in tsv_rows(payload):
        if kind=='pan':
            key=row.get('fnsku')
            if not key:
                continue
            status=row.get('paneustatus','').lower()
            # Eligibility/opt-in alone does not prove active enrollment.
            enrolled=status in {'enrolled','enabled','active','registriert','produktregistrierung endet bald'}
            expires=row.get('datepaneuexpires') or row.get('paneuablaufdatum')
            items[key]={'enrolled':enrolled,'status':row.get('paneustatus') or 'Unknown',
                        'asin':row.get('asin'),'sku':row.get('merchantsku'),'expires':expires}
            continue
        sku=row.get('sku')
        if not sku:
            raise ValueError('Planning report is missing the SKU column.')
        if row.get('condition') and row['condition'].lower() not in {'new','newitem','neu'}:
            continue
        if kind=='charges':
            key=(sku,row.get('fnsku'),row.get('snapshotdate'),row.get('surchargeagetier'),row.get('country'))
            if key in items:
                continue
            items[key]={'sku':sku,'fnsku':row.get('fnsku'),'currency':row.get('currency'),
                        'charged':number(row.get('amountcharged')),'quantity':number(row.get('qtycharged')),
                        'chargeDate':row.get('snapshotdate'),'country':row.get('country'),'ageTier':row.get('surchargeagetier')}
            continue
        if kind!='health':
            raise ValueError('Unsupported planning report.')
        fields={'available':'available','sales7':'unitsshippedt7','sales30':'unitsshippedt30',
                'sales60':'unitsshippedt60','sales90':'unitsshippedt90','pendingRemoval':'pendingremovalquantity',
                'excess':'estimatedexcessquantity','recommended':'recommendedshipinquantity',
                'storageEstimate':'estimatedstoragecostnextmonth'}
        data={key:number(row.get(column)) for key,column in fields.items()}
        # Read only disjoint age bands; do not add overlapping legacy 365+ and newer bands.
        age_keys=['invage181to270days','invage271to365days','invage366to455days','invage456plusdays']
        aged=[number(row.get(k)) for k in age_keys if k in row]
        data['agedUnits']=sum(v for v in aged if v is not None) if aged else None
        fee_keys=[k for k in row if k.startswith('estimatedais') and not (k=='estimatedais365plusdays' and 'estimatedais366455days' in row)]
        fees=[number(row[k]) for k in fee_keys]
        data['agedFeeEstimate']=sum(v for v in fees if v is not None) if any(v is not None for v in fees) else None
        data.update(sku=sku,asin=row.get('asin'),fnsku=row.get('fnsku'),title=row.get('productname'),
                    currency=row.get('currency'),snapshotDate=row.get('snapshotdate'),
                    action=row.get('recommendedaction'),alert=row.get('alert'),shipDate=row.get('recommendedshipindate'))
        if sku in items and items[sku]!=data:
            raise ValueError('Conflicting health rows for one SKU.')
        items[sku]=data
    if kind=='charges':
        return list(items.values())
    return items


def inventory_rows(response):
    result={}
    for item in response:
        if item.get('condition') not in {'NewItem','New'}:
            continue
        sku=item.get('sellerSku')
        if not sku:
            continue
        details=item.get('inventoryDetails') or {}
        reserved=details.get('reservedQuantity') or {}
        row={'sku':sku,'asin':item.get('asin'),'fnsku':item.get('fnSku'),'title':item.get('productName'),
             'available':number(details.get('fulfillableQuantity')),
             'inbound':sum(int(details.get(k) or 0) for k in ['inboundWorkingQuantity','inboundShippedQuantity','inboundReceivingQuantity']),
             'transfer':int(reserved.get('pendingTransshipmentQuantity') or 0),
             'processing':int(reserved.get('fcProcessingQuantity') or 0),
             'customerReserved':int(reserved.get('pendingCustomerOrderQuantity') or 0),
             'unfulfillable':int((details.get('unfulfillableQuantity') or {}).get('totalUnfulfillableQuantity') or 0),
             'lastUpdated':item.get('lastUpdatedTime')}
        if sku in result and result[sku]!=row:
            raise ValueError('Conflicting inventory rows for one SKU.')
        result[sku]=row
    return result


def captured_age(snapshot):
    if not snapshot:
        return math.inf
    try:
        return max(0,(datetime.now(timezone.utc)-datetime.fromisoformat(snapshot['capturedAt'].replace('Z','+00:00'))).total_seconds()/3600)
    except (KeyError,ValueError):
        return math.inf


def analyze(market_data,pan=None,target_days=30,history=None,as_of=None):
    """Pool enrolled EU FNSKUs once. Unknown cross-country pools cannot produce actions."""
    today=as_of or local_today()
    pan_snapshot=pan
    pan=(pan or {}).get('items',{})
    records=[];fnsku_markets=defaultdict(set)
    for market,data in market_data.items():
        inventory=(data.get('inventory') or {}).get('items',{})
        health=(data.get('health') or {}).get('items',{})
        catalog=(data.get('catalog') or {}).get('items',{})
        for sku in sorted(set(inventory)|set(health)):
            if sku.startswith(('amzn.gr.','Amazon.Found.')):
                continue
            inv=inventory.get(sku);report=health.get(sku) or {};meta=catalog.get(sku) or {}
            if inv and not report and meta.get('active')!=1 and not any(inv.get(k) for k in ['available','inbound','transfer','processing','unfulfillable']):
                continue
            fnsku=(inv or {}).get('fnsku') or report.get('fnsku')
            record={'market':market,'sku':sku,'fnsku':fnsku,'inventory':inv,'health':report,'catalog':meta,
                    'inventoryAge':captured_age(data.get('inventory')),'healthAge':captured_age(data.get('health')),
                    'catalogAge':captured_age(data.get('catalog')),'healthDate':(data.get('health') or {}).get('date')}
            records.append(record)
            if market in EU and fnsku:
                fnsku_markets[fnsku].add(market)
    groups=defaultdict(list)
    for record in records:
        market,fnsku=record['market'],record['fnsku']
        enrolled=market in EU and fnsku and pan.get(fnsku,{}).get('enrolled') is True
        key=('PAN-EU',fnsku) if enrolled else (market,fnsku or record['sku'])
        groups[key].append(record)
    rows=[]
    for (pool,identity),members in groups.items():
        # The same physical FNSKU can have duplicate seller SKUs. Never sum its stock.
        first=next((r for r in members if r['market']==DE),members[0]);meta=first['catalog'];health=first['health']
        regions=sorted({r['market'] for r in members});pooled=pool=='PAN-EU'
        reasons=[];signals=[]
        inventories=[r['inventory'] for r in members if r['inventory'] is not None]
        stock_known=len(inventories)==len(members) and all(i.get('available') is not None for i in inventories)
        stock=lambda key:max((i.get(key) or 0 for i in inventories),default=0) if stock_known else None
        available,inbound,transfer,processing=stock('available'),stock('inbound'),stock('transfer'),stock('processing')
        unknown_pool=not pooled and pool in EU and len(fnsku_markets.get(identity,[]))>1
        if unknown_pool:
            reasons.append('This FNSKU appears in several EU countries, but active Pan-EU enrollment is not verified. Confirm the stock pool before sending or removing units.')
        if pooled and set(EU)-set(market_data):
            reasons.append('An EU country snapshot is missing; pooled demand may be incomplete.')
        if pooled and (captured_age(pan_snapshot)>48 or any(not market_data.get(m,{}).get('health') for m in EU)):
            reasons.append('Fresh Pan-EU enrollment and all four EU health reports are required for a pooled recommendation.')
        periods={}
        for key in ['sales7','sales30','sales60','sales90']:
            # Multiple SKUs representing a physical FNSKU in one country may repeat report sales.
            per_country=[max((r['health'].get(key) for r in members if r['market']==market and r['health'].get(key) is not None),default=None) for market in regions]
            periods[key]=sum(per_country) if all(v is not None for v in per_country) else None
        known_sales=periods['sales7'] is not None and periods['sales30'] is not None and periods['sales30']>=periods['sales7']
        recent=periods['sales7']/7 if known_sales else None
        previous=max(0,periods['sales30']-periods['sales7'])/23 if known_sales else None
        rate=periods['sales30']/30 if known_sales else None
        trend='Unknown'
        if known_sales:
            if periods['sales7']>=5 and previous==0:
                trend='Started selling';signals.append('At least 5 FBA units shipped in 7 days after zero shipments in the preceding 23 days.')
            elif periods['sales7']==0 and periods['sales30']>=5:
                trend='Stopped selling';signals.append('No FBA shipments in the last 7 days, after sales in the preceding 23 days.')
            elif periods['sales7']>=5 and recent>=2*previous:
                trend='Sales rising';signals.append('The recent 7-day sales rate is at least twice the preceding 23-day rate.')
            elif previous>=0.2 and recent<=0.5*previous:
                trend='Sales falling';signals.append('The recent 7-day sales rate is at most half the preceding 23-day rate.')
            else:
                trend='Stable'
            if trend in {'Started selling','Sales rising'}:
                rate=0.5*recent+0.5*rate
        observed_rate=rate
        prediction={}
        if known_sales:
            country_sales=[]
            for market in regions:
                country=[r for r in members if r['market']==market]
                end=today
                # The trailing counts end at the report date, not page-load time.
                stamp=next((r['health'].get('snapshotDate') for r in country if r['health'].get('snapshotDate')),None) or country[0]['healthDate']
                try:end=min(today,date.fromisoformat(str(stamp)[:10]))
                except (TypeError,ValueError):pass
                country_sales.append((max(r['health'].get('sales7') or 0 for r in country),
                                      max(r['health'].get('sales30') or 0 for r in country),end))
            prediction=forecast(country_sales,today,target_days)
            rate=prediction['rate']
        fresh_stock=max((r['inventoryAge'] for r in members),default=math.inf)<=24
        fresh_health=max((r['healthAge'] for r in members),default=math.inf)<=48
        if not fresh_stock:reasons.append('Inventory is missing or over 24 hours old.')
        if not fresh_health:reasons.append('Inventory-health report is missing or over 48 hours old.')
        if not known_sales:reasons.append('FBA sales history is unavailable; no zero-sales assumption is made.')
        if (available or 0)==0 and stock_known:signals.append('No sellable FBA stock now; low sales may reflect a stockout.')
        if stock_known and stock('unfulfillable'):signals.append(f"{int(stock('unfulfillable'))} unfulfillable units are excluded from sellable supply. Check return or disposal options.")
        losing=[r for r in members if r['catalog'].get('buybox')==0 and r['catalogAge']<=24 and float(r['catalog'].get('offerAgeHours',math.inf))<=24]
        if losing:signals.append('Current Buy Box is not ours in '+', '.join(MARKETS[r['market']] for r in losing)+'. Check pricing and offer eligibility; this alone does not prove why sales changed.')
        for member in losing:
            own_price=number(member['catalog'].get('price'));winner_price=number(member['catalog'].get('buyboxPrice'))
            if own_price and winner_price and own_price>winner_price and member['catalog'].get('offerCurrency')==member['catalog'].get('buyboxCurrency'):
                signals.append(f"Our landed price is {(own_price/winner_price-1)*100:.0f}% above the current Buy Box price in {MARKETS[member['market']]}. Review pricing and delivery competitiveness.")
        for member in members:
            old=(market_data[member['market']].get('previousCatalog') or {}).get('items',{}).get(member['sku'],{})
            current=member['catalog']
            if old.get('buybox')==1 and current.get('buybox')==0 and member in losing:
                signals.append('Buy Box changed from ours to another seller since the previous daily snapshot in '+MARKETS[member['market']]+'.')
            old_price=number(old.get('price'));new_price=number(current.get('price'))
            if old_price and new_price and abs(new_price/old_price-1)>=0.1:
                signals.append('Our price changed by at least 10% since the previous daily snapshot in '+MARKETS[member['market']]+'.')
        offer_missing=[r for r in members if not r['catalog'].get('offerFound')]
        if offer_missing:signals.append('Own offer data is missing for one or more destinations.')
        inactive=[r for r in members if r['catalog'].get('active')==0]
        if inactive:signals.append('An inactive listing needs an eligibility check before replenishing it.')
        charged_est=max((r['health'].get('agedFeeEstimate') for r in members if r['health'].get('agedFeeEstimate') is not None),default=None)
        aged=max((r['health'].get('agedUnits') for r in members if r['health'].get('agedUnits') is not None),default=None)
        pending_removal=max((r['health'].get('pendingRemoval') or 0 for r in members),default=0)
        effective=(available+inbound+transfer+processing) if stock_known else None
        target=prediction['target'] if prediction else None
        # Keep stock for the near term as well as the forecast arrival month.
        removal_target=max(target,math.ceil(demand(prediction,target_days)-1e-9)) if prediction else None
        demand_need=max(0,math.ceil(demand(prediction,target_days+prediction['leadDays'])-effective-1e-9)) if target is not None and effective is not None else None
        reliable=not reasons and stock_known and fresh_stock and fresh_health and known_sales
        warehouse=None
        if first['catalogAge']<=24 and meta.get('catalogMatches')==1 and meta.get('warehousePieces') is not None:
            warehouse=max(0,int(meta['warehousePieces']))//max(1,int(meta.get('multiplier') or 1))
        else:
            reasons.append('Local warehouse stock is missing, over 24 hours old or ambiguously mapped; shipment quantity requires review.')
        send=min(demand_need,target,warehouse) if reliable and warehouse is not None else None
        forecast_cover=cover_days(prediction,available) if prediction else None
        excess_cover=forecast_cover is not None and forecast_cover>3*target_days
        removal=max(0,int(available-removal_target-pending_removal)) if reliable and available is not None and removal_target is not None and (aged or (charged_est or 0)>0 or excess_cover) else None
        if removal:signals.append('Removal is a review candidate, not an order. Compare the fee exposure with return/shipping costs and the possibility of fixing the listing.')
        action='Review data' if not reliable else 'Send' if send else 'Review removal' if removal else 'Investigate' if trend in {'Stopped selling','Sales falling'} or losing else 'Hold'
        if reliable and demand_need and warehouse is None:action='Review data'
        if reliable and available==0 and warehouse==0:
            if effective>0:
                action='Awaiting stock'
                signals.insert(0,'No sellable FBA or local stock. Stock is inbound, transferring or being processed by Amazon.')
            else:
                action='Out of stock'
                signals.insert(0,'No sellable FBA stock and no local stock to replenish it. Restock the warehouse before sending more units.')
        if send and trend=='Stopped selling' and (available or 0)>0:action='Investigate';send=0
        if send and inactive:action='Investigate';send=0
        daily={}
        for market in regions:
            country_days=defaultdict(list)
            for member in members:
                if member['market']==market:
                    for day,units in member['catalog'].get('dailySales',{}).items():country_days[day].append(units)
            for day,units in country_days.items():daily[day]=daily.get(day,0)+max(units)
        charged_rows={}
        for member in members:
            for charge in (market_data[member['market']].get('charges') or {}).get('items',[]):
                if charge.get('fnsku')==identity or charge.get('sku')==member['sku']:
                    country=(charge.get('country') or '').upper()
                    if pool==UK and country not in {'GB','UK'}:continue
                    if pooled and country in {'GB','UK'}:continue
                    if not pooled and pool in EU and country!=COUNTRIES[pool]:continue
                    key=(charge.get('fnsku') or charge.get('sku'),)+tuple(charge.get(k) for k in ['chargeDate','ageTier','country','currency','quantity','charged'])
                    charged_rows[key]=charge
        charged_currencies={r['currency'] for r in charged_rows.values() if r.get('charged') is not None}
        charged=sum(r['charged'] for r in charged_rows.values() if r.get('charged') is not None) if len(charged_currencies)==1 else None
        rows.append({'id':f'{pool}:{identity}','pool':pool,'pooled':pooled,'title':meta.get('title') or health.get('title') or (first['inventory'] or {}).get('title') or first['sku'],
            'asin':meta.get('asin') or health.get('asin'),'sku':first['sku'],'productId':meta.get('productId'),'inventoryId':meta.get('inventoryId'),
            'multiplier':max(1,int(meta.get('multiplier') or 1)),'warehousePieces':meta.get('warehousePieces'),'warehouse':warehouse,
            'carton':meta.get('carton'),'markets':regions,'members':members,'available':available,'inbound':inbound,'transfer':transfer,'processing':processing,
            'customerReserved':stock('customerReserved'),'unfulfillable':stock('unfulfillable'),'effective':effective,**periods,
            **prediction,'rate':rate,'observedRate':observed_rate,
            'coverDays':round(forecast_cover,1) if forecast_cover is not None else None,
            'target':target,'need':demand_need,'send':send,'removal':removal,'action':action,'trend':trend,'signals':signals,'reasons':reasons,
            'agedUnits':aged,'agedFeeEstimate':charged_est,'currency':'GBP' if pool==UK else 'EUR','reportDate':first['health'].get('snapshotDate') or first['healthDate'],
            'storageEstimate':max((r['health'].get('storageEstimate') for r in members if r['health'].get('storageEstimate') is not None),default=None),
            'buyboxLost':bool(losing),'buyPrice':meta.get('buyPrice'),'price':meta.get('price'),'buyboxPrice':meta.get('buyboxPrice'),
            'dailySales':daily,'chargedSurcharge':charged,'chargeCurrency':next(iter(charged_currencies),None),
            'chargePeriod':(market_data[first['market']].get('charges') or {}).get('period')})
    # One warehouse budget across EU/UK and all products/sets sharing Importtoys pieces.
    rows.sort(key=lambda r:(r['action']!='Send',r['coverDays'] is None,r['coverDays'] or 0,r['id']))
    budgets={}
    for row in rows:
        if row['inventoryId'] and row['warehousePieces'] is not None:
            key=row['inventoryId'];pieces=max(0,int(row['warehousePieces']))
            budgets[key]=min(budgets.get(key,pieces),pieces)
    for row in rows:
        if row['inventoryId'] and row['warehousePieces'] is not None:
            key=row['inventoryId']
            if row['send']:
                row['send']=min(row['send'],budgets[key]//row['multiplier'])
                budgets[key]-=row['send']*row['multiplier']
                if row['send']<row['need']:row['signals'].append('Suggested send is capped by the shared local warehouse budget.')
                if not row['send']:row['action']='Hold'
    return rows
