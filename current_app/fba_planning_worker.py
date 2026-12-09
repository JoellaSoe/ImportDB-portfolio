"""Cached FBA stock, health/Pan-EU/charged-surcharge reports and local sales context."""
import argparse
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fba_restock import local_today, read_encrypted, save_encrypted, REPORTS
from fba_restock_worker import load_environment, RestockAPI, worker_lock
from fba_planning import (MARKETS, DE, REPORT_TYPES, planning_directory, inventory_rows,
                          parse_report, latest_snapshot, captured_age)


def snapshot(directory,kind,market,items,extra=None):
    day=local_today().isoformat()
    data={'date':day,'marketplaceId':market,'capturedAt':datetime.now(timezone.utc).isoformat(),'items':items,**(extra or {})}
    save_encrypted(directory/f'{kind}-{day}-{market}.enc',data)
    return data


def refresh_inventory(api,directory,market):
    existing=latest_snapshot('inventory',market,directory)
    if captured_age(existing)<0.75:
        return
    catalog=(latest_snapshot('catalog',market,directory) or {}).get('items',{})
    health=(latest_snapshot('health',market,directory) or {}).get('items',{})
    # Bulk inventory includes obsolete and generated listings. Query all known
    # relevant SKUs in the API's 50-SKU batches instead of paging the entire archive.
    skus=sorted({sku for sku,row in catalog.items() if row.get('active') or sku in health} | set(health))
    skus=[sku for sku in skus if not sku.startswith(('amzn.gr.','Amazon.Found.'))]
    if not skus:raise ValueError('No catalog SKUs available for a scoped inventory refresh.')
    summaries=[]
    for offset in range(0,len(skus),50):
        token=None;seen=set()
        for _ in range(100):
            params={'details':'true','granularityType':'Marketplace','granularityId':market,'marketplaceIds':market,'sellerSkus':','.join(skus[offset:offset+50])}
            if token:params['nextToken']=token
            data=api.call('fba/inventory/v1/summaries',params=params)
            if data.get('errors') or 'inventorySummaries' not in data.get('payload',{}):
                raise ValueError('Inventory API returned no complete inventory payload.')
            summaries.extend(data['payload']['inventorySummaries'])
            token=(data.get('pagination') or {}).get('nextToken')
            if not token:break
            if token in seen:raise ValueError('Inventory pagination repeated a token.')
            seen.add(token);time.sleep(0.6)
        else:raise ValueError('Inventory batch pagination did not finish; retaining old snapshot.')
        if offset%500==0:logging.info('%s inventory progress: %s/%s catalog SKUs',MARKETS[market],min(offset+50,len(skus)),len(skus))
        time.sleep(0.6)
    snapshot(directory,'inventory',market,inventory_rows(summaries))
    logging.info('%s complete inventory snapshot saved: %s rows',MARKETS[market],len(summaries))


def collect_catalog(directory,market):
    import os
    import mysql.connector
    from config import Config
    config=Config.CLONE_DB if Config.USE_CLONE else Config.NEW_DB
    conn=mysql.connector.connect(**config);cursor=conn.cursor(dictionary=True)
    try:
        cursor.execute('''SELECT s.sku_id,s.seller_sku AS sku,s.asin,s.is_active AS active,p.idProductInfo AS productId,
            p.ProductTitle AS title,p.AmountCarton AS carton,p.Carton AS cartonType,p.Weight AS unitWeight,
            p.WeightCarton AS cartonWeight,p.Volume AS unitVolume,p.Length AS unitLength,p.Width AS unitWidth,p.Height AS unitHeight,
            p.inventory_item_id AS inventoryId,
            p.inventory_multiplier AS multiplier,p.PurchasePrice AS buyPrice,i.Importtoys AS warehousePieces,
            mapped.matches AS catalogMatches
            FROM skus s LEFT JOIN (SELECT ASIN,MIN(idProductInfo) AS id,COUNT(*) AS matches FROM active_products AS ProductInfo GROUP BY ASIN) mapped ON mapped.ASIN=s.asin
            LEFT JOIN active_products p ON p.idProductInfo=mapped.id LEFT JOIN Inventory i ON i.inventory_item_id=p.inventory_item_id
            WHERE s.marketplace_id=%s AND s.item_condition='New'
            AND s.seller_sku NOT LIKE 'amzn.gr.%%' AND s.seller_sku NOT LIKE 'Amazon.Found.%%' ''',(market,))
        items={row['sku']:row for row in cursor.fetchall()}
        seller=os.environ.get('AMAZON_SELLER_ID_EUROPE')
        if not seller:raise ValueError('Own seller ID must be configured for Buy Box analysis.')
        cursor.execute('''SELECT o.sku_id,o.seller_id,o.is_buy_box,o.landed_price,o.fulfillment_channel,o.currency_code,o.last_updated,
            TIMESTAMPDIFF(SECOND,o.last_updated,NOW())/3600 AS ageHours
            FROM offers o WHERE o.marketplace_id=%s AND (o.seller_id=%s OR o.is_buy_box=1)
            ORDER BY o.last_updated DESC,o.offer_id DESC''',(market,seller))
        offers=cursor.fetchall();own={};winners={}
        for offer in offers:
            if offer['seller_id']==seller:own.setdefault(offer['sku_id'],offer)
            if offer['is_buy_box']:winners.setdefault(offer['sku_id'],offer)
        for item in items.values():
            offer=own.get(item['sku_id']);winner=winners.get(item['sku_id'])
            item.update(offerFound=bool(offer),buybox=offer['is_buy_box'] if offer else None,
                price=float(offer['landed_price']) if offer else None,
                buyboxPrice=float(winner['landed_price']) if winner and winner['ageHours'] is not None and float(winner['ageHours'])<=24 else None,
                offerUpdated=str(offer['last_updated']) if offer else None,
                offerCurrency=offer['currency_code'] if offer else None)
            item['buyboxCurrency']=winner['currency_code'] if winner else None
            if offer and offer['ageHours'] is not None:item['offerAgeHours']=max(0,float(offer['ageHours']))
        # Indexed, bounded order history; missing days remain absent (not fabricated zeroes).
        cutoff=local_today()-timedelta(days=90)
        currency='GBP' if market=='A1F83G8C2ARO7P' else 'EUR'
        cursor.execute('''SELECT om.sku_id,om.metric_date,SUM(om.unit_count) AS units FROM order_metrics om
            JOIN skus s ON s.sku_id=om.sku_id WHERE s.marketplace_id=%s AND om.currency_code=%s
            AND s.seller_sku NOT LIKE 'amzn.gr.%%' AND s.seller_sku NOT LIKE 'Amazon.Found.%%'
            AND om.metric_date>=%s AND om.metric_date<%s GROUP BY om.sku_id,om.metric_date''',
            (market,currency,cutoff,local_today()))
        by_id={i['sku_id']:i for i in items.values()}
        for row in cursor.fetchall():
            if row['sku_id'] in by_id:
                by_id[row['sku_id']].setdefault('dailySales',{})[row['metric_date'].isoformat()]=int(row['units'])
        serial=json.loads(json.dumps(items,default=str))
        snapshot(directory,'catalog',market,serial)
        logging.info('%s local sales/warehouse/Buy Box snapshot saved',MARKETS[market])
    finally:
        cursor.close();conn.close()


def report_step(api,directory,kind,market,day=None):
    day=day or local_today().isoformat()
    existing=latest_snapshot(kind,market,directory)
    if existing and existing['date']==day:return True
    if kind=='charges':
        end=date.fromisoformat(day).replace(day=1);start=(end-timedelta(days=1)).replace(day=1)
        period=start.isoformat()[:7]
        if existing and existing.get('period')==period:return True
    else:
        start=end=None;period=None
    state_path=directory/f'pending-{kind}-{day}-{market}.enc'
    state=read_encrypted(state_path) or {}
    report_type=REPORT_TYPES[kind]
    if not state.get('reportId'):
        if state.get('requestStarted'):
            result=api.call(REPORTS,params={'reportTypes':report_type,'marketplaceIds':market,'createdSince':state['requestStarted'],'pageSize':100})
            candidates=[r for r in result.get('reports',[]) if r.get('reportType')==report_type and r.get('marketplaceIds')==[market]]
            if candidates:state['reportId']=candidates[0]['reportId']
            else:
                if (datetime.now(timezone.utc)-datetime.fromisoformat(state['requestStarted'])).total_seconds()>180:
                    state.pop('requestStarted',None);save_encrypted(state_path,state)
                return False
        else:
            throttle=directory/'.last-create'
            if throttle.exists() and time.time()-float(throttle.read_text())<65:return False
            throttle.write_text(str(time.time()))
            state['requestStarted']=datetime.now(timezone.utc).isoformat();save_encrypted(state_path,state)
            body={'reportType':report_type,'marketplaceIds':[market]}
            if start:body.update(dataStartTime=start.isoformat()+'T00:00:00Z',dataEndTime=end.isoformat()+'T00:00:00Z')
            state['reportId']=api.call(REPORTS,body)['reportId']
        save_encrypted(state_path,state);logging.info('%s %s report accepted',MARKETS[market],kind)
        return False
    report=api.call(REPORTS+'/'+state['reportId'])
    if report.get('reportType')!=report_type or report.get('marketplaceIds')!=[market]:raise ValueError('Report identity mismatch.')
    if kind=='charges' and (report.get('dataStartTime','')[:10]!=start.isoformat() or report.get('dataEndTime','')[:10]!=end.isoformat()):
        raise ValueError('Charged surcharge report period does not match the requested calendar month.')
    status=report.get('processingStatus')
    if status in {'IN_QUEUE','IN_PROGRESS'}:return False
    if status!='DONE':raise ValueError('Amazon report did not complete: '+str(status))
    items=parse_report(kind,api.download(report['reportDocumentId']))
    snapshot(directory,kind,market,items,{'date':day,'reportId':state['reportId'],'period':period})
    state_path.unlink(missing_ok=True);logging.info('%s %s snapshot saved: %s rows',MARKETS[market],kind,len(items))
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reports',action='store_true',help='Also refresh health, Pan-EU and last-month charged surcharge reports.')
    parser.add_argument('--once',action='store_true',help='Advance each report one step.')
    parser.add_argument('--catalog-only',action='store_true',help='Refresh local stock and product packing data without calling Amazon.')
    parser.add_argument('--resume-reports',action='store_true',help='Poll saved report requests only; do not refresh inventory or request new daily reports.')
    parser.add_argument('--max-minutes',type=int,default=45)
    args=parser.parse_args();load_environment()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    directory=planning_directory()
    with worker_lock(directory) as acquired:
        if not acquired:return 0
        api=RestockAPI();errors=False
        if args.resume_reports:
            for state_path in directory.glob('pending-*.enc'):
                parts=state_path.stem.split('-')
                if len(parts)!=6 or parts[1] not in REPORT_TYPES:continue
                kind=parts[1];day='-'.join(parts[2:5]);market=parts[5]
                if market not in MARKETS:continue
                state=read_encrypted(state_path)
                if not state or state.get('failed'):continue
                try:report_step(api,directory,kind,market,day)
                except Exception as error:
                    errors=True;logging.error('%s %s report resume failed: %s',MARKETS[market],kind,type(error).__name__)
                    if isinstance(error,ValueError):
                        state['failed']=type(error).__name__;save_encrypted(state_path,state)
            return int(errors)
        for market in MARKETS:
            operations=(lambda:collect_catalog(directory,market),) if args.catalog_only else (lambda:collect_catalog(directory,market),lambda:refresh_inventory(api,directory,market))
            for operation in operations:
                try:operation()
                except Exception as error:
                    errors=True;logging.error('%s snapshot refresh failed: %s',MARKETS[market],type(error).__name__)
        if not args.reports:return int(errors)
        jobs=[('pan',DE)]+[('health',m) for m in MARKETS]+[('charges',m) for m in MARKETS]
        deadline=time.monotonic()+args.max_minutes*60
        while jobs and time.monotonic()<deadline:
            for job in list(jobs):
                try:
                    if report_step(api,directory,*job):jobs.remove(job)
                except Exception as error:
                    errors=True;jobs.remove(job)
                    logging.error('%s %s report unavailable: %s',MARKETS[job[1]],job[0],type(error).__name__)
            if args.once:break
            if jobs:time.sleep(20)
        return int(errors or bool(jobs) and not args.once)


if __name__=='__main__':
    raise SystemExit(main())
