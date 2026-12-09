"""Business seasonal estimate, based on the recurring annual pattern, not SKU training.

November/December average five times the normal daily pace. The approximate
shape ramps in October, peaks in early December and falls before Christmas.
"""
import math
from bisect import bisect_right
from datetime import date, timedelta
from functools import lru_cache

LEAD_DAYS = 14  # Planning allowance, not a promise of Amazon receiving time.
ANCHORS = ((1, 1, 1), (10, 1, 1), (10, 15, 1.1), (11, 1, 2.2),
           (11, 15, 4.5), (11, 25, 6.5), (12, 1, 7), (12, 10, 7.5),
           (12, 15, 7), (12, 20, 2), (12, 31, 1))


@lru_cache(maxsize=32)
def year_profile(year):
    start = date(year, 1, 1)
    end = date(year + 1, 1, 1)
    anchors = [((date(year, m, d)-start).days, value) for m, d, value in ANCHORS]
    anchors.append(((end-start).days, 1))
    raw = []
    for day in range((end-start).days):
        i = bisect_right([a[0] for a in anchors], day)-1
        left, right = anchors[i], anchors[i+1]
        raw.append(left[1]+(right[1]-left[1])*(day-left[0])/(right[0]-left[0]))
    peak_start = (date(year, 11, 1)-start).days
    scale = 4/(sum(raw[peak_start:])/len(raw[peak_start:])-1)
    prefix = [0.0]
    for value in raw:
        prefix.append(prefix[-1]+1+(value-1)*scale)
    return tuple(prefix)


@lru_cache(maxsize=4096)
def exposure(start, days):
    """Sum the daily seasonal weights over a calendar interval."""
    total = 0.0
    while days:
        profile = year_profile(start.year)
        offset = (start-date(start.year, 1, 1)).days
        count = min(days, len(profile)-1-offset)
        total += profile[offset+count]-profile[offset]
        days -= count
        if days:
            start = date(start.year+1, 1, 1)
    return total


def baseline(sales7, sales30, report_end):
    """Remove season already present in observed sales before projecting ahead."""
    pace30 = sales30/exposure(report_end-timedelta(days=30), 30)
    pace7 = sales7/exposure(report_end-timedelta(days=7), 7)
    prior = (sales30-sales7)/exposure(report_end-timedelta(days=30), 23)
    # A seasonal rise alone must not trigger a second growth uplift.
    return (pace7+pace30)/2 if sales7 >= 5 and (prior == 0 or pace7 >= 2*prior) else pace30


def demand(row, days, offset=0):
    if row.get('baselineRate') is None or not row.get('forecastDate'):
        return (row.get('rate') or 0)*days
    return row['baselineRate']*exposure(date.fromisoformat(row['forecastDate'])+timedelta(days=offset), days)


def cover_days(row, units):
    if units is None or not row.get('rate'):
        return None
    if row.get('baselineRate') is None or not row.get('forecastDate'):
        return units/row['rate']
    pace = row['baselineRate']
    if not pace:
        return None
    start = date.fromisoformat(row['forecastDate'])
    low, high = 0, min(36500, max(1, math.ceil(units/pace)))
    while low < high:
        mid = (low+high+1)//2
        if pace*exposure(start, mid) <= units+1e-9:
            low = mid
        else:
            high = mid-1
    day_rate = pace*exposure(start+timedelta(days=low), 1)
    return low+max(0, units-pace*exposure(start, low))/day_rate


def forecast(country_sales, today, target_days=30):
    pace = 0.0
    for sales7, sales30, report_end in country_sales:
        pace += baseline(sales7, sales30, report_end)
    seasonal = exposure(today-timedelta(days=30),30)>30+1e-9 or exposure(today,LEAD_DAYS+target_days)>LEAD_DAYS+target_days+1e-9
    row = {'baselineRate': pace, 'forecastDate': today.isoformat(), 'leadDays': LEAD_DAYS,
           'dispatchDays': LEAD_DAYS if seasonal else 7}
    target = demand(row, target_days, LEAD_DAYS)
    row.update(rate=target/target_days, target=math.ceil(target-1e-9),
               forecastStart=(today+timedelta(days=LEAD_DAYS)).isoformat(),
               forecastEnd=(today+timedelta(days=LEAD_DAYS+target_days-1)).isoformat())
    return row
