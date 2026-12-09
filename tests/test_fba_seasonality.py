import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
from fba_seasonality import exposure, forecast, demand, cover_days, baseline
from fba_planning import analyze, UK, DE, EU
from fba_shipment_model import recommendations, product_key, build_drafts
from test_fba_shipment_model import market
from test_fba_planning import snapshot


def seasonal_market(day, pace=1, available=0, warehouse=10000, **kwargs):
    source=market(sales=pace*exposure(day-timedelta(days=30),30),warehouse=warehouse,**kwargs)
    for item in source['health']['items'].values():
        item['sales7']=pace*exposure(day-timedelta(days=7),7)
        item['snapshotDate']=day.isoformat()
    source['health']['date']=day.isoformat()
    for item in source['inventory']['items'].values():item.update(available=available,transfer=0,processing=0)
    return source


class SeasonalityTests(unittest.TestCase):
    def test_winter_averages_five_times_normal_including_leap_years(self):
        for year in [2026,2027,2028]:
            self.assertAlmostEqual(exposure(date(year,11,1),61)/61,5)
            self.assertEqual(exposure(date(year,6,1),30),30)
            self.assertGreater(exposure(date(year,12,8),1),7)
            self.assertLess(exposure(date(year,12,24),1),2)

    def test_october_forecast_increases_before_reported_sales_rise(self):
        day=date(2026,10,19)
        row=recommendations(analyze({UK:seasonal_market(day,available=20)},as_of=day))[0]
        self.assertLess(row['sales30'],33)
        self.assertGreater(row['target'],150)
        self.assertGreater(row['send'],100)
        self.assertLess(row['supplyCoverDays'],14) # 20 ordinary days are no longer 20 upcoming days
        self.assertIn('seasonal receiving',row['sendTiming'])
        self.assertEqual((row['forecastStart'],row['forecastEnd']),('2026-11-02','2026-12-01'))
        self.assertTrue(build_drafts([row],UK))

    def test_november_sales_are_deseasonalized_not_multiplied_twice(self):
        day=date(2026,11,15);pace=2
        s7=pace*exposure(day-timedelta(days=7),7)
        s30=pace*exposure(day-timedelta(days=30),30)
        row=forecast([(s7,s30,day)],day)
        self.assertAlmostEqual(row['baselineRate'],pace)
        self.assertAlmostEqual(demand(row,30,14),pace*exposure(day+timedelta(days=14),30))
        self.assertLess(row['target'],s30*3)

    def test_unexpected_product_growth_still_adjusts_the_baseline(self):
        day=date(2026,6,15)
        self.assertAlmostEqual(baseline(70,93,day),(10+93/30)/2)
        self.assertEqual(baseline(0,0,day),0)

    def test_peak_sales_do_not_drive_large_shipments_after_the_peak(self):
        day=date(2026,12,5)
        row=recommendations(analyze({UK:seasonal_market(day)},as_of=day))[0]
        self.assertGreater(row['sales30'],160)
        self.assertLess(row['target'],45)
        self.assertLess(row['send'],50)
        self.assertEqual(row['forecastStart'],'2026-12-19')

    def test_removal_retains_immediate_demand_when_arrival_month_is_quieter(self):
        day=date(2026,12,5)
        needed=exposure(day,30)
        row=analyze({UK:seasonal_market(day,available=needed)},as_of=day)[0]
        self.assertLess(row['target'],needed)
        self.assertEqual(row['removal'],0)

    def test_report_window_ends_at_report_date_even_when_viewed_later(self):
        report_day=date(2026,11,15);view_day=report_day+timedelta(days=1)
        row=analyze({UK:seasonal_market(report_day)},as_of=view_day)[0]
        self.assertAlmostEqual(row['baselineRate'],1)
        self.assertEqual(row['forecastDate'],view_day.isoformat())

    def test_cover_consumes_the_calendar_forecast_and_respects_inbound(self):
        day=date(2026,10,19)
        source=seasonal_market(day,available=exposure(day,7))
        source['inventory']['items']['toy']['inbound']=exposure(day,30)-exposure(day,7)
        row=recommendations(analyze({UK:source},as_of=day))[0]
        self.assertAlmostEqual(row['coverDays'],7)
        self.assertAlmostEqual(row['supplyCoverDays'],30)
        self.assertEqual(row['send'],0)
        self.assertEqual(row['action'],'Hold')

    def test_zero_or_missing_demand_is_not_replaced_with_seasonal_sales(self):
        day=date(2026,10,19)
        source=seasonal_market(day,pace=0)
        row=analyze({UK:source},as_of=day)[0]
        self.assertEqual(row['target'],0);self.assertEqual(row['send'],0)
        source['health']['items']['toy']['sales30']=None
        row=analyze({UK:source},as_of=day)[0]
        self.assertIsNone(row['target']);self.assertIsNone(row['send'])

    def test_shared_stock_budget_and_pan_eu_demand_remain_separate(self):
        day=date(2026,10,19)
        markets={m:seasonal_market(day,fnsku='EU',warehouse=100) for m in EU}
        markets[UK]=seasonal_market(day,fnsku='UK',warehouse=100)
        rows=recommendations(analyze(markets,snapshot({'EU':{'enrolled':True}}),as_of=day))
        self.assertEqual(len(rows),2)
        eu=next(r for r in rows if r['pooled'])
        self.assertAlmostEqual(eu['baselineRate'],4)
        self.assertLessEqual(sum((r['send'] or 0)+r['fillerUnits'] for r in rows),100)

    def test_test_listing_inherits_forecast_but_keeps_its_own_stock(self):
        day=date(2026,10,19)
        source=seasonal_market(day,sku='best',fnsku='best')
        other=seasonal_market(day,pace=0,sku='test',fnsku='test')
        other['catalog']['items']['test']['asin']=source['catalog']['items']['best']['asin']
        for kind in ['health','inventory','catalog']:source[kind]['items'].update(other[kind]['items'])
        rows=analyze({UK:source},as_of=day)
        row=next(r for r in recommendations(rows,{product_key(rows[0]):'test'}) if r['sku']=='test')
        self.assertAlmostEqual(row['baselineRate'],1)
        self.assertGreater(row['send'],100)
        self.assertEqual(row['available'],0)

    def test_calendar_crosses_new_year_without_reusing_december_peak(self):
        day=date(2027,1,10)
        source=seasonal_market(day)
        row=analyze({UK:source},as_of=day)[0]
        self.assertAlmostEqual(row['baselineRate'],1)
        self.assertEqual(row['target'],30)
        self.assertAlmostEqual(cover_days(row,30),30)


if __name__=='__main__':unittest.main()
