from datetime import datetime
from pathlib import Path
import sys


CURRENT_APP = Path(__file__).resolve().parents[1] / "current_app"
if str(CURRENT_APP) not in sys.path:
    sys.path.insert(0, str(CURRENT_APP))

from product_fba_history import (  # noqa: E402
    active_container_item_total,
    destination_region,
    merge_fba_history,
)


def test_destination_regions_keep_us_out_of_eu():
    assert destination_region("DE") == "EU"
    assert destination_region("GB") == "UK"
    assert destination_region("UK") == "UK"
    assert destination_region("US") == "US"


def test_merge_adds_us_totals_and_deduplicates_confirmation_ids():
    regional = [
        {
            "shipment_confirmation_id": "EU-1",
            "country_code": "DE",
            "item_amount": 10,
            "shipment_date": datetime(2026, 1, 1),
        },
        {
            "shipment_confirmation_id": "US-DUPLICATE",
            "country_code": "US",
            "item_amount": 4,
            "shipment_date": datetime(2026, 1, 2),
        },
    ]
    usa = [
        {
            "shipment_confirmation_id": "US-DUPLICATE",
            "item_amount": 4,
            "shipment_date": datetime(2026, 1, 2),
        },
        {
            "shipment_confirmation_id": "US-2",
            "item_amount": 7,
            "shipment_date": datetime(2026, 1, 3),
        },
    ]

    rows, totals = merge_fba_history(regional, usa)

    assert [row["shipment_confirmation_id"] for row in rows] == [
        "US-2",
        "US-DUPLICATE",
        "EU-1",
    ]
    assert totals == {"EU": 10, "UK": 0, "US": 11}


def test_active_container_total_excludes_arrived_history():
    lines = [
        {"shipping_status": "not_shipped", "item_amount": 12},
        {"shipping_status": "outbound", "item_amount": 8},
        {"shipping_status": "arrived_global", "item_amount": 30},
    ]
    assert active_container_item_total(lines) == 20
