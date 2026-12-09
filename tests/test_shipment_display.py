from pathlib import Path
import sys

from jinja2 import Environment, FileSystemLoader, select_autoescape
import pytest


CURRENT_APP = Path(__file__).resolve().parents[1] / "current_app"
sys.path.insert(0, str(CURRENT_APP))
from shipment_display import amsterdam_shipment_name


@pytest.mark.parametrize(('original', 'expected'), [
    ('FBA (07/12/2026 10:30)', 'FBA (07/12/2026 11:30)'),
    ('FBA (07/07/2026 10:30)', 'FBA (07/07/2026 11:30)'),
    ('FBA (31/12/2026 23:30)', 'FBA (01/01/2027 00:30)'),
    ('FBA (29/03/2026 00:30)', 'FBA (29/03/2026 01:30)'),
    ('FBA (29/03/2026 02:30)', 'FBA (29/03/2026 03:30)'),
    ('FBA (25/10/2026 00:30)', 'FBA (25/10/2026 01:30)'),
    ('FBA (25/10/2026 02:30)', 'FBA (25/10/2026 03:30)'),
    ('FBA (07/12/2026 10:30:45) - MAN1', 'FBA (07/12/2026 11:30:45) - MAN1'),
    ('Custom name', 'Custom name'),
    ('FBA (31/02/2026 10:30)', 'FBA (31/02/2026 10:30)'),
    ('FBA Plan 2026-12-07 10:30:00 UTC', 'FBA Plan 2026-12-07 10:30:00 UTC'),
    ('', ''),
    (None, None),
])
def test_name_dates(original, expected):
    assert amsterdam_shipment_name(original) == expected


def test_shipment_list_renders_local_time_and_preserves_original_and_escaping():
    env = Environment(loader=FileSystemLoader(CURRENT_APP / 'templates'), autoescape=select_autoescape())
    env.filters['amsterdam_shipment_name'] = amsterdam_shipment_name
    shipment = dict(shipment_id='1', printed=False, shipment_confirmation_id='FBA123',
                    shipment_name='<script> (07/12/2026 10:30)')
    rendered = env.get_template('partials/shipments_list.html').render(shipments=[shipment])
    assert '(07/12/2026 11:30)' in rendered
    assert '&lt;script&gt;' in rendered
    assert shipment['shipment_name'] == '<script> (07/12/2026 10:30)'
    shipment['shipment_name'] = None
    assert 'Unnamed Shipment' in env.get_template('partials/shipments_list.html').render(shipments=[shipment])
