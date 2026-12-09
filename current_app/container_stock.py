"""Validate additional container reservations against shared piece stock."""
from collections import defaultdict


class ContainerStockShortage(ValueError):
    def __init__(self, items):
        self.items = items
        super().__init__('Het opgegeven aantal is hoger dan de beschikbare Importtoys-voorraad. Pas het aantal aan of negeer de waarschuwing om de resterende Importtoys-voorraad op 0 te zetten.')

    def payload(self):
        return {'ok': False, 'code': 'IMPORTTOYS_SHORTAGE', 'error': str(self), 'items': self.items}


def check_container_stock(plans):
    """Combine singles/sets sharing one Inventory row; releases offset additions."""
    groups = defaultdict(list)
    for plan in plans:
        groups[plan['inventory_item_id']].append(plan)
    shortages = []
    for inventory_id, group in groups.items():
        needed = sum(plan['delta_units'] for plan in group)
        have = int(group[0]['product'].get('Importtoys') or 0)
        if needed > 0 and needed > max(0, have):
            shortages.append({
                'inventory_item_id': inventory_id,
                'available_units': max(0, have), 'needed_units': needed,
                'products': [{'idProductInfo': plan['product_id'],
                              'asin': plan['product'].get('ASIN'),
                              'title': plan['product'].get('ProductTitle'),
                              'additional_quantity': plan['delta_products'],
                              'pack_size': plan['inventory_multiplier']}
                             for plan in group if plan['delta_products'] > 0],
            })
    if shortages:
        raise ContainerStockShortage(shortages)
