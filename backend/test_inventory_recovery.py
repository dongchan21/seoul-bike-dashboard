import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import Mock
from backend.backfill_inventory_hourly import connect, download_hour, requested_hours, parse_page
from backend.collect import CollectionError
from backend.evaluate_inventory_comparison import feasible_shift, fifty_percent
from backend.recover_inventory import audit_gaps

def row(sid='ST-1'):
    return dict(stationId=sid,stationName='Test',rackTotCnt='20',parkingBikeTotCnt='3',
        shared='15',stationLatitude='37.5',stationLongitude='127',stationDt='2026112508')

class RecoveryTests(unittest.TestCase):
    def test_retention_bounds(self):
        hours=requested_hours(datetime(2026,11,26,1,10,tzinfo=timezone.utc))
        self.assertEqual(hours[0],'2026112609')
        self.assertEqual(len(hours),167)
        with self.assertRaises(ValueError): requested_hours(datetime.now(timezone.utc),8)

    def test_actual_root_and_hour_validation(self):
        payload={'getStationListHist':{'RESULT':{'CODE':'INFO-000'},'list_total_count':1,'row':[row()]}}
        self.assertEqual(len(parse_page(payload,'2026112508')[0]),1)
        with self.assertRaises(CollectionError): parse_page(payload,'2026112509')

    def test_failed_pagination_is_atomic_and_retryable(self):
        with tempfile.TemporaryDirectory() as directory:
            db=connect(Path(directory)/'hourly.sqlite3')
            try:
                fetch=Mock(side_effect=[([row(f'ST-{i}') for i in range(1000)],1000),CollectionError('test_failure')])
                self.assertEqual(download_hour(db,'2026112508',fetch)['status'],'failed')
                self.assertEqual(db.execute('SELECT count(*) FROM hourly_inventory').fetchone()[0],0)
                fetch=Mock(return_value=([row()],1))
                self.assertEqual(download_hour(db,'2026112508',fetch)['status'],'success')
                self.assertEqual(download_hour(db,'2026112508',fetch)['status'],'skipped')
                self.assertEqual(fetch.call_count,1)
                self.assertEqual(db.execute('SELECT resolution_minutes FROM hourly_inventory').fetchone()[0],60)
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn('slots',tables)
            finally: db.close()

    def test_page_count_is_not_total(self):
        with tempfile.TemporaryDirectory() as directory:
            db=connect(Path(directory)/'hourly.sqlite3')
            try:
                fetch=Mock(side_effect=[([row(f'ST-{i}') for i in range(1000)],1000),([row('last')],1)])
                result=download_hour(db,'2026112508',fetch)
                self.assertEqual(result['rows'],1001)
            finally: db.close()

    def test_movement_respects_available_stock(self):
        self.assertEqual(feasible_shift(3,20,-10),-3)
        self.assertEqual(feasible_shift(19,20,10),1)
        self.assertEqual(feasible_shift(25,20,10),0)
        self.assertEqual(fifty_percent(5,20,3),7)

    def test_audit_interior_and_trailing_gaps(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'inventory.sqlite3'
            db=sqlite3.connect(path)
            db.execute('CREATE TABLE slots(slot TEXT)')
            db.executemany('INSERT INTO slots VALUES(?)',[
                ('2026-11-25T00:00:00+00:00',),('2026-11-25T00:15:00+00:00',)])
            db.commit(); db.close()
            report=audit_gaps(path,datetime(2026,11,25,0,25,tzinfo=timezone.utc))
            self.assertEqual(report['missingFiveMinuteSlots'],4)
            self.assertEqual(len(report['missingRanges']),2)

if __name__=='__main__': unittest.main()
