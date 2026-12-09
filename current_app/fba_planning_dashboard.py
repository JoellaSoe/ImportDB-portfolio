"""Presentation for operational recommendations; never changes stock or submits orders."""
import csv
import io
import logging
import time
import json
from datetime import timedelta

from flask import abort, current_app, make_response, render_template, request, jsonify
from fba_restock import local_today
from fba_planning import MARKETS, DE, EU, latest_snapshot, planning_directory, analyze
from fba_shipment_model import recommendations, build_drafts, mixed_box_suggestions, listing_options
from fba_planning_view import destination_for, mixed_for_destinations, product_tiles, group_product_rows
from db import fetch_all
from product_deletion import deleted_product_asins


def checked_preferences(value):
    if not isinstance(value,dict) or len(value)>100 or not all(isinstance(k,str) and len(k)<=100 and isinstance(v,str) and len(v)<=255 for k,v in value.items()):
        raise ValueError('Invalid test-listing preferences.')
    return value


def query_preferences():
    raw=request.args.get('skuPrefs','{}')
    if len(raw)>20000:abort(400)
    try:return checked_preferences(json.loads(raw))
    except (ValueError,TypeError):abort(400)


def load_plan():
    directory=planning_directory()
    deleted_asins = deleted_product_asins(fetch_all)
    signature=(frozenset(deleted_asins),local_today().isoformat(),tuple(sorted((p.name,p.stat().st_mtime_ns) for p in directory.glob('*.enc') if not p.name.startswith('pending-'))))
    key='fba-planning-readonly'
    cached=current_app.extensions.get(key)
    if cached and cached[0]==signature and time.monotonic()-cached[1]<60:
        return cached[2]
    market_data={m:{kind:latest_snapshot(kind,m,directory) for kind in ['inventory','health','catalog','charges']} for m in MARKETS}
    for m in MARKETS:market_data[m]['previousCatalog']=latest_snapshot('catalog',m,directory,before=local_today()-timedelta(days=1))
    pan=latest_snapshot('pan',DE,directory)
    rows=[row for row in analyze(market_data,pan,30) if str(row.get('asin') or '').upper() not in deleted_asins]
    sources=[{'market':MARKETS[m],**{kind:(data[kind] or {}).get('capturedAt') for kind in ['inventory','health','catalog','charges']}} for m,data in market_data.items()]
    payload={'rows':rows,'sources':sources,'panDate':(pan or {}).get('date')}
    current_app.extensions[key]=(signature,time.monotonic(),payload)
    return payload


def filtered_rows(rows):
    market=request.args.get('market','all');action=request.args.get('action','all');q=request.args.get('q','').strip().lower()
    if market not in {'all','EU',*MARKETS}:abort(400)
    if action not in {'all','Send','Fill box','Review removal','Investigate','Review data','Out of stock','Awaiting stock','Hold','changed'}:abort(400)
    if len(q)>200:abort(400)
    selected=[r for r in rows if (market=='all' or market=='EU' and any(m!='A1F83G8C2ARO7P' for m in r['markets']) or market in r['markets'])
        and (action=='all' or action=='changed' and r['trend'] not in {'Stable','Unknown'} or action==r['action'])
        and (not q or q in (r['title']+' '+str(r['asin'] or '')+' '+r['sku']).lower())]
    order={'Send':0,'Fill box':1,'Review removal':2,'Investigate':3,'Review data':4,'Out of stock':5,'Awaiting stock':6,'Hold':7}
    sort=request.args.get('sort','priority')
    if sort not in {'priority','fees','sales','stock'}:abort(400)
    selected.sort(key=lambda r:(-(r['agedFeeEstimate'] or 0),r['id']) if sort=='fees' else (-(r['sales30'] or 0),r['id']) if sort=='sales'
        else (-(r['available'] or 0),r['id']) if sort=='stock' else (order[r['action']],r['coverDays'] or 0,r['id']))
    return selected,{'market':market,'action':action,'q':request.args.get('q',''),'sort':sort,'skuPrefs':json.dumps(query_preferences(),sort_keys=True)}


def page():
    error=None
    preferences=query_preferences()
    try:
        plan=load_plan();raw_rows=plan['rows']
        try:rows=recommendations(raw_rows,preferences)
        except ValueError as exc:
            error=str(exc);preferences={};rows=recommendations(raw_rows)
        plan={**plan,'rows':rows};selected,filters=filtered_rows(plan['rows'])
        filters['skuPrefs']=json.dumps(preferences,sort_keys=True)
    except (OSError,ValueError,RuntimeError) as exc:
        logging.error('FBA planning unavailable: %s',type(exc).__name__)
        plan={'rows':[],'sources':[],'panDate':None};raw_rows=[];selected=[];filters={'market':'all','action':'all','q':'','sort':'priority','skuPrefs':'{}'}
        error='Planning data is unavailable. Existing snapshots are retained; no stock or orders were changed.'
    try:page_number=max(1,int(request.args.get('page','1')))
    except ValueError:abort(400)
    pan_destination=request.args.get('panDestination',DE)
    if pan_destination not in EU:abort(400)
    products=group_product_rows(plan['rows'],selected)
    all_products=group_product_rows(plan['rows'],plan['rows'])
    size=60;total=len(products)
    first=(page_number-1)*size
    visible_products=product_tiles(plan['rows'],[r for product in products[first:first+size] for r in product],pan_destination)
    visible=[r for product in visible_products for r in product['pools']]
    days=[(local_today()-timedelta(days=n)).isoformat() for n in range(90,0,-1)]
    for row in visible:
        maximum=max(row['dailySales'].values(),default=1) or 1
        row['bars']=[{'day':day,'units':row['dailySales'].get(day),
                      'height':round(row['dailySales'].get(day,0)/maximum*48,1)} for day in days]
    mixed=mixed_for_destinations(plan['rows'],pan_destination)
    visible_keys={f"{r['pool']}:{r['asin']}" for r in visible}
    options=[]
    for destination in MARKETS:
        routed=[r for r in raw_rows if destination_for(r,pan_destination)==destination]
        options.extend({**g,'market':MARKETS[destination]} for g in listing_options(routed,destination) if g['key'] in visible_keys)
    return render_template('fba_planning.html',products=visible_products,total=total,filters=filters,markets=MARKETS,
        sources=plan['sources'],pan_date=plan['panDate'],error=error,page_number=page_number,has_next=first+size<total,
        mixed_boxes=mixed['boxes'],mix_warnings=mixed['warnings'],pan_destination=pan_destination,eu_markets=EU,
        sku_options=options,sku_preferences=preferences,
        counts={name:sum(any(r['action']==name for r in product) for product in all_products) for name in ['Send','Fill box','Review removal','Investigate','Review data']})


def export():
    try:selected,_=filtered_rows(recommendations(load_plan()['rows'],query_preferences()))
    except ValueError:abort(400)
    output=io.StringIO();writer=csv.writer(output)
    columns=['pool','title','asin','sku','available','inbound','warehouse','sales7','sales30','sales90','rate','coverDays','target',
             'observedRate','baselineRate','forecastDate','forecastStart','forecastEnd','leadDays','dispatchDays',
             'need','rawSend','send','fillerUnits','sendTiming','supplyCoverDays','fullCartons','looseUnits','reviewDate','packingSummary','removal','agedUnits','agedFeeEstimate','currency','chargedSurcharge','chargeCurrency','chargePeriod','action','trend','reportDate']
    writer.writerow(columns+['reasons','signals'])
    def cell(value):
        if value is None:return ''
        text=str(value)
        return "'"+text if text.startswith(('=','+','-','@','\t','\r')) else text
    for row in selected:writer.writerow([cell(row.get(c)) for c in columns]+[cell('; '.join(row['reasons'])),cell('; '.join(row['signals']))])
    response=make_response('\ufeff'+output.getvalue())
    response.headers['Content-Type']='text/csv; charset=utf-8'
    response.headers['Content-Disposition']='attachment; filename=fba_planning_'+local_today().isoformat()+'.csv'
    response.headers['Cache-Control']='no-store'
    return response


def drafts():
    data=request.get_json(silent=True) or {}
    if not isinstance(data,dict):return jsonify({'error':'Provide a JSON object with selected suggestions.'}),400
    ids=data.get('ids',[]);box_ids=data.get('boxIds',[]);destination=data.get('destination')
    pan_destination=data.get('panDestination',DE)
    if not all(isinstance(values,list) and all(isinstance(i,str) for i in values) for values in [ids,box_ids]) or not 1<=len(ids)+len(box_ids)<=100:
        return jsonify({'error':'Select between 1 and 100 full-carton shipments or mixed boxes.'}),400
    if destination is not None and (not isinstance(destination,str) or destination not in MARKETS):
        return jsonify({'error':'Choose a supported destination.'}),400
    if not isinstance(pan_destination,str) or pan_destination not in EU:
        return jsonify({'error':'Choose a supported shared EU destination.'}),400
    if 'rounding' in data and data['rounding']!=1:
        return jsonify({'error':'Carton fractions are no longer supported. Refresh FBA Planning.'}),400
    try:
        preferences=checked_preferences(data.get('skuPreferences',{}))
        wanted=set(ids)
        all_rows=recommendations(load_plan()['rows'],preferences)
        rows=[r for r in all_rows if r['id'] in wanted]
        if len(rows)!=len(wanted):
            return jsonify({'error':'Some suggestions are no longer available. Refresh the planning list.'}),409
        if any(not r['fullCartons'] for r in rows):
            return jsonify({'error':'Choose loose units using the ready-made mixed boxes. Refresh the planning list.'}),409
        result=[]
        for market in MARKETS:
            routed=[{**r,'looseUnits':0} for r in rows if (destination or destination_for(r,pan_destination))==market]
            if routed:result.extend(build_drafts(routed,market))
        if box_ids:
            suggestions=mixed_box_suggestions(all_rows,destination) if destination else mixed_for_destinations(all_rows,pan_destination)
            mixed={box['id']:box['draft'] for box in suggestions['boxes']}
            if any(key not in mixed for key in box_ids):
                return jsonify({'error':'The mixed-box contents changed with the latest data. Refresh and choose the updated boxes.'}),409
            result.extend(mixed[key] for key in dict.fromkeys(box_ids))
        if not result:return jsonify({'error':'No carton-sized shipment is due for this selection.'}),409
        if len(result)>100:return jsonify({'error':'This selection creates over 100 drafts. Choose fewer shipments or boxes.'}),409
        return jsonify({'drafts':result,'createdAt':time.time()}),200
    except ValueError as exc:
        return jsonify({'error':str(exc)}),409
    except (OSError,RuntimeError):
        logging.exception('Could not prepare shipment suggestions')
        return jsonify({'error':'Planning data is unavailable. No shipment was created.'}),503
