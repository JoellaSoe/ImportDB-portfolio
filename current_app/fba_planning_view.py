"""Product presentation and one destination per physical stock-pool suggestion."""
from collections import defaultdict

from fba_planning import MARKETS, DE
from fba_shipment_model import mixed_box_suggestions


def destination_for(row, pan_destination=DE):
    if not row['pooled']:
        return row['pool']
    return pan_destination if pan_destination in row['markets'] else next(m for m in MARKETS if m in row['markets'])


def mixed_for_destinations(rows, pan_destination=DE):
    boxes=[];warnings=[]
    for destination,name in MARKETS.items():
        routed=[r for r in rows if destination_for(r,pan_destination)==destination]
        mixed=mixed_box_suggestions(routed,destination)
        boxes.extend(mixed['boxes'])
        warnings.extend(f'{name}: {warning}' for warning in mixed['warnings'])
    return {'boxes':boxes,'warnings':warnings}


def group_product_rows(rows, selected):
    """Group before pagination, retaining the other pools of matching products."""
    asin_products=defaultdict(set)
    for row in rows:
        if row['asin'] and row['productId'] is not None:asin_products[row['asin']].add(row['productId'])
    def key(row):
        product=row['productId']
        if product is None and len(asin_products[row['asin']])==1:product=next(iter(asin_products[row['asin']]))
        return ('product',product) if product is not None else ('asin',row['asin']) if row['asin'] else ('pool',row['id'])
    groups=defaultdict(list)
    for row in rows:groups[key(row)].append(row)
    keys=list(dict.fromkeys(key(row) for row in selected))
    return [groups[identity] for identity in keys]


def product_tiles(rows, selected, pan_destination=DE):
    """One tile per product with independent marketplace figures."""
    tiles=[]
    for pools in group_product_rows(rows,selected):
        countries=[]
        for market,name in MARKETS.items():
            routed=[r for r in pools if destination_for(r,pan_destination)==market]
            physical=defaultdict(list)
            for row in pools:
                for member in row['members']:
                    if member['market']==market:physical[member.get('fnsku') or member['sku']].append(member)
            def total(section,field):
                values=[]
                for aliases in physical.values():
                    counts=[(m.get(section) or {}).get(field) for m in aliases]
                    if not any(v is not None for v in counts):return None
                    values.append(max(v for v in counts if v is not None))
                return sum(values) if values else None
            countries.append({'id':market,'name':name,'available':total('inventory','available'),
                'inbound':total('inventory','inbound'),'transfer':total('inventory','transfer'),
                'processing':total('inventory','processing'),
                'sales7':total('health','sales7'),'sales30':total('health','sales30'),'sales90':total('health','sales90'),
                'recommendations':routed,'sharedRoute':MARKETS[destination_for(next(r for r in pools if r['pooled'] and market in r['markets']),pan_destination)] if any(r['pooled'] and market in r['markets'] for r in pools) else None,
                'shared':any(r['pooled'] and market in r['markets'] for r in pools),
                'listed':bool(physical)})
        stocks={}
        for row in pools:
            stock_key=(row['inventoryId'],row['multiplier'])
            if stock_key not in stocks or stocks[stock_key]['units'] is None:
                stocks[stock_key]={'units':row['warehouse'],'sku':row['sku']}
            elif row['warehouse'] is not None:
                stocks[stock_key]['units']=min(stocks[stock_key]['units'],row['warehouse'])
        tiles.append({'title':pools[0]['title'],'asin':pools[0]['asin'],'pools':pools,
                      'countries':countries,'stocks':list(stocks.values())})
        for row in pools:row['draftDestination']=destination_for(row,pan_destination)
    return tiles
