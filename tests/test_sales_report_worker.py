import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
import sales_report_worker as worker
from sales_reports import make_windows, save_state


class WorkerTests(unittest.TestCase):
    def test_daily_jobs_refresh_seven_completed_days_and_deduplicate(self):
        config={'host':'localhost','port':3306,'database':'clone'}
        conn=Mock()
        conn.cursor.return_value.fetchall.return_value=[('A1PA6795UKMFR9',),('A33AVAJ2PDY3EV',)]
        with tempfile.TemporaryDirectory() as folder,patch.object(worker.mysql.connector,'connect',return_value=conn),\
             patch.object(worker,'make_windows',side_effect=lambda start,end:make_windows(start,end,today=date(2026,10,28))):
            worker.daily_jobs(folder,config,today=date(2026,10,28))
            worker.daily_jobs(folder,config,today=date(2026,10,28))
            jobs=[json.loads(p.read_text()) for p in Path(folder).glob('*.json')]
            self.assertEqual(len(jobs),2)
            self.assertEqual({j['marketplace'] for j in jobs},{'A1PA6795UKMFR9','A28R8C7NBKEWEA'})
            self.assertTrue(all(j['windows']==[{'start':'2026-10-21','end':'2026-10-27','status':'WAITING'}] for j in jobs))

    def test_daily_period_handles_year_boundary_and_uses_its_own_job_id(self):
        with patch.object(worker,'automatic_markets',return_value=['ATVPDKIKX0DER']),patch.object(worker,'enqueue') as queue:
            worker.daily_jobs('unused',{},today=date(2027,1,4))
            self.assertEqual(queue.call_args.args[2:4],(date(2026,12,28),date(2027,1,3)))
            daily_id=queue.call_args.args[5]
            worker.weekly_jobs('unused',{},today=date(2027,1,4))
            self.assertNotEqual(daily_id,queue.call_args.args[5])

    def test_weekly_jobs_cover_previous_calendar_week_exclude_turkey_and_deduplicate(self):
        config={'host':'localhost','port':3306,'database':'clone'}
        conn=Mock()
        conn.cursor.return_value.fetchall.return_value=[('ATVPDKIKX0DER',),('A1PA6795UKMFR9',),('A33AVAJ2PDY3EV',)]
        with tempfile.TemporaryDirectory() as folder,patch.object(worker.mysql.connector,'connect',return_value=conn),\
             patch.object(worker,'make_windows',side_effect=lambda start,end:make_windows(start,end,today=date(2026,10,19))):
            worker.weekly_jobs(folder,config,today=date(2026,10,19))
            worker.weekly_jobs(folder,config,today=date(2026,10,19))
            jobs=[json.loads(p.read_text()) for p in Path(folder).glob('*.json')]
            self.assertEqual(len(jobs),3)
            self.assertEqual({j['marketplace'] for j in jobs},{'ATVPDKIKX0DER','A1PA6795UKMFR9','A28R8C7NBKEWEA'})
            self.assertTrue(all(j['windows']==[{'start':'2026-10-12','end':'2026-10-18','status':'WAITING'}] for j in jobs))

    def test_weekly_period_handles_year_boundary(self):
        with patch.object(worker,'automatic_markets',return_value=['ATVPDKIKX0DER']),patch.object(worker,'enqueue') as queue:
            worker.weekly_jobs('unused',{},today=date(2027,1,4))
            self.assertEqual(queue.call_args.args[2:4],(date(2026,12,28),date(2027,1,3)))

    def test_duplicate_pending_jobs_share_state_and_credentials_are_not_stored(self):
        config={'host':'localhost','port':3306,'database':'clone','user':'private','password':'SECRET'}
        with tempfile.TemporaryDirectory() as folder:
            a=worker.enqueue(folder,'ATVPDKIKX0DER',date(2026,1,1),date(2026,1,30),config)
            b=worker.enqueue(folder,'ATVPDKIKX0DER',date(2026,1,1),date(2026,1,30),config)
            self.assertEqual(a,b)
            text=(Path(folder)/(a+'.json')).read_text()
            self.assertNotIn('SECRET',text)
            self.assertNotIn('password',text)

    def test_one_step_completes_job_and_completed_job_is_not_run_again(self):
        config={'host':'localhost','port':3306,'database':'clone'}
        with tempfile.TemporaryDirectory() as folder:
            job=worker.enqueue(folder,'ATVPDKIKX0DER',date(2026,1,1),date(2026,1,30),config)
            path=Path(folder)/(job+'.json')
            def step(api,state,importer):
                state['windows'][0]['status']='IMPORTED'
                state['status']='DONE'
                return state
            with patch.object(worker,'AmazonAPI'),patch.object(worker,'process_step',side_effect=step) as process:
                worker.run(folder,config,once=True)
                worker.run(folder,config,once=True)
                process.assert_called_once()
            self.assertEqual(json.loads(path.read_text())['status'],'DONE')

    def test_throttle_persists_across_worker_restarts(self):
        config={'host':'localhost','port':3306,'database':'clone'}
        with tempfile.TemporaryDirectory() as folder:
            worker.enqueue(folder,'ATVPDKIKX0DER',date(2026,1,1),date(2026,1,30),config)
            with patch.object(worker,'AmazonAPI'),patch.object(worker,'process_step') as process:
                worker.run(folder,config,once=True)
                worker.run(folder,config,once=True)
                process.assert_called_once()


if __name__=='__main__':unittest.main()
