"""Run from repository root with python -m unittest discover -s tests.
Uses only a disposable localhost PostgreSQL cluster on 55491, user testuser.
"""
import json
import os
import subprocess
import threading
import unittest
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4
from pathlib import Path
from unittest.mock import patch

import psycopg2


class PoolTests(unittest.TestCase):
    def setUp(self):
        schema = 'test_' + uuid4().hex
        dsn = 'host=127.0.0.1 port=55491 user=testuser dbname=postgres'
        with psycopg2.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute('CREATE SCHEMA ' + schema)
        # Override the connection before import, including startup SQL.
        local = dsn + ' options=-csearch_path=' + schema
        with patch.dict(os.environ, DATABASE_URL=local):
            import financemain as main
        override = patch.object(main, 'DATABASE_URL', local)
        override.start()
        self.addCleanup(override.stop)
        self.main = main
        main.initialize_database()
        main.app.testing = True
        self.client = main.app.test_client()

    def post(self, route, status=200, **data):
        result = self.client.post('/api/' + route, json=data)
        self.assertEqual(result.status_code, status, result.data)
        return result.get_json()

    def get(self, route):
        result = self.client.get('/api/' + route)
        self.assertEqual(result.status_code, 200)
        return result.get_json()

    def sms(self, amount, verb):
        body = f'PKR {amount} {verb} Alex on {date.today():%d-%b-%Y} at 12:05'
        self.assertEqual(self.client.post('/sms', data={'sms': body}).status_code, 200)

    def start(self):
        self.post('pools', kind='snapshot', bank='450000', household='300000')

    def check(self, personal, household):
        values = self.get('pools')['available']
        self.assertEqual([Decimal(values[k]) for k in ('personal','household')],
                         [Decimal(str(personal)), Decimal(str(household))])

    def add(self, amount, bucket, direction='debit'):
        return self.post('add_transaction', amount=amount, category='Food' if bucket=='personal' else 'Fuel', bucket=bucket,
                         direction=direction, date=date.today().isoformat(), time='09:00')['id']

    def trash(self, tx):
        self.assertEqual(self.client.delete('/api/transaction/' + str(tx)).status_code, 200)
        return self.get('deleted')[0]['id']

    def test_existing_database(self):
        # Separate legacy schema. No real database URL or existing records.
        schema = 'legacy_' + uuid4().hex
        conn = psycopg2.connect('host=127.0.0.1 port=55491 user=testuser dbname=postgres')
        self.addCleanup(conn.close)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + schema)
            cur.execute('SET search_path TO ' + schema)
            for table in ('transactions','deleted_transactions'):
                cur.execute(f"CREATE TABLE {table} (amount REAL, category TEXT)")
                cur.execute(f"INSERT INTO {table} VALUES (12.34567,'Rent')")
            for script in ('001_direction_bucket.sql', '002_pools.sql','003_expense_details.sql'):
                for _ in range(2):
                    cur.execute((Path('migrations') / script).read_text())
            for table in ('transactions','deleted_transactions'):
                cur.execute(f"SELECT direction,bucket,exact_amount,after_snapshot,category,amount=12.34567::real FROM {table}")
                self.assertEqual(cur.fetchone(), ('debit','personal',None,False,'Rent',True))
                cur.execute(f"INSERT INTO {table} (amount) VALUES (1) RETURNING bucket")
                self.assertIsNone(cur.fetchone()[0])

    def test_credits(self):
        self.start()
        cases = [('19,999.99','personal'), ('20,000','personal'), ('20,000.01',None),
                 ('99,999.99',None), ('100,000','household')]
        for i, (amount, pool) in enumerate(cases,1):
            self.sms(amount,'received from')
            self.assertEqual(self.get(f'transaction/{i}')['bucket'], pool)
        self.check('189999.99',400000)
        self.assertEqual(len(self.get('pending')), 2)
        pending = self.trash(3)
        self.post('restore/'+str(pending))
        self.assertEqual(self.get('pending')[0]['direction'], 'credit')
        self.assertIsNone(self.get('pending')[0]['bucket'])
        self.post('bucket', transaction_id=1, bucket='household')
        self.post('bucket', transaction_id=5, bucket='personal')
        self.post('bucket', transaction_id=3, bucket='personal')
        self.check('290000.01','319999.99')
        self.post('update_category', status=400, transaction_id=2, category='Food')
        self.sms('0.01','credited to')
        self.check('290000.02','319999.99')
        for amount, pool in cases:
            tx = self.add(amount.replace(',',''), 'auto','credit')
            self.assertEqual(self.get(f'transaction/{tx}')['bucket'],pool)
        for amount,pool in [('15000','household'),('200000','personal')]:
            tx = self.add(amount,pool,'credit')
            self.assertEqual(self.get(f'transaction/{tx}')['bucket'],pool)
        for b in ('personal','household'):
            self.assertEqual(self.get('spending?bucket='+b)['total'],0)

    def test_snapshot_move_reverse(self):
        old = self.add('12.34','personal')
        trash = self.trash(old)
        self.start()
        self.post('restore/'+str(trash))
        self.post('bucket', transaction_id=self.get('transactions')[0]['id'], bucket='household')
        self.check(150000,300000)
        self.sms('120,000','debited from')
        tx = self.get('pending')[0]['id']
        self.check(150000,300000)
        self.post('bucket', transaction_id=tx, bucket='household')
        self.post('update_category', transaction_id=tx, category='School Fees')
        self.check(150000,180000)
        event = self.post('pools', kind='move', amount='8000')['history'][0]
        self.check(158000,172000)
        self.assertEqual(self.get('spending?bucket=household')['total'],120012.34)
        self.assertEqual(self.get('spending')['total'],0)
        self.assertEqual(self.get('transactions'),[])
        self.post('pools', kind='reversal', id=event['id'])
        self.post('pools', status=400, kind='reversal', id=event['id'])
        self.check(150000,180000)
        self.post('bucket', transaction_id=tx, bucket='personal')
        self.assertIsNone(self.get('transactions')[0]['category'])
        self.assertIn(tx, [r['id'] for r in self.get('pending')])
        self.check(30000,300000)
        trash = self.trash(tx)
        self.check(150000,300000)
        self.post('restore/'+str(trash))
        self.check(30000,300000)

    def test_notification_review(self):
        with self.main.get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO push_subscriptions (subscription) VALUES ('{}')")
        with patch.object(self.main,'webpush') as send:
            self.sms('20,000.01','received from')
        payload = json.loads(send.call_args.kwargs['data'])
        pending = self.get('pending')[0]
        self.assertEqual(payload['url'],f"/categorize?id={pending['id']}")
        page = self.client.get(payload['url'])
        self.assertIn(b'id="choices"',page.data)
        self.assertNotIn(b'__CATEGORIES__',page.data)
        self.post('bucket',transaction_id=pending['id'],bucket='household')
        self.assertEqual(self.get('pending'),[])
        self.assertEqual(self.get('transactions?bucket=household')[0]['direction'],'credit')

    @unittest.skipUnless(os.environ.get('KHARCH_MOBILE_TEST') == '1','optional Chrome preview')
    def test_mobile(self):
        from werkzeug.serving import make_server
        server = make_server('127.0.0.1',5117,self.main.app,threaded=True)
        worker = threading.Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            subprocess.run([os.environ.get('NODE','node'),'tests/mobile.cjs'],check=True,timeout=90)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_moves_and_funding(self):
        self.add('120','household','credit')
        self.start()
        self.add('120000','household')
        self.add('0.42','household','credit')
        self.post('pools', kind='correction', bucket='household', amount='180000.45')
        for source,amount in [('personal','150000.01'),('household','180000.46'),
                              ('personal','0'),('personal','-1'),('household','0.001')]:
            self.post('pools', status=400, kind='move', source=source, amount=amount)
        self.check(150000,'180000.45')
        for source,personal,house in [('personal',142000,'188000.45'),('household',158000,'172000.45')]:
            event = self.post('pools', kind='move', source=source, amount='8000')['history'][0]
            self.check(personal,house)
            self.assertEqual(Decimal(event['household']) + Decimal(event['personal']), 0)
            self.post('pools', kind='reversal', id=event['id'])
            self.post('pools', status=400, kind='reversal', id=event['id'])
            self.check(150000,'180000.45')
        detail = self.get('household')
        self.assertEqual(len(detail['transactions']),2)
        summary = {k: Decimal(v) for k,v in detail['summary'].items()}
        self.assertEqual(summary, dict(opening=300000,credits=Decimal('.42'),funding=Decimal('300000.42'),
                                       spent=120000,incoming=16000,outgoing=-16000,
                                       adjustments=Decimal('.03'),available=Decimal('180000.45')))
        self.assertEqual(self.get('spending?bucket=household')['total'],120000)

    def test_categories_and_others(self):
        self.assertEqual(self.main.pools.CATEGORIES, {
            'personal': ['Food','Entertainment','Shopping','Groceries','Mart','Bills / Subscriptions','Others'],
            'household': ['Fuel','Electricity','Rent / Maintenance','School Fees','Salaries','Transfer','Others']})
        self.start()
        data = dict(date=date.today().isoformat(), time='10:20', amount='13.15', bucket='personal')
        for category in ('Fuel','Other','Transfer','Others'):
            self.post('add_transaction',status=400,category=category,description='  ',**data)
        tx = self.post('add_transaction',category='Others',description='  Birthday gift  ',**data)['id']
        self.assertEqual(self.get('transactions')[0]['description'],'Birthday gift')
        self.post('add_transaction',category='Others',description='Parking',**data)
        self.post('update_category',status=400,transaction_id=tx,category='Fuel')
        self.post('update_category',status=400,transaction_id=tx,category='Others',description=' ')
        self.post('update_category',transaction_id=tx,category='Others',description='Gift')
        previous = self.get(f'transaction/{tx}')
        trash = self.trash(tx)
        self.assertEqual(self.get('deleted')[0]['description'],'Gift')
        self.post('restore/'+str(trash))
        self.assertEqual(previous,self.get(f'transaction/{tx}'))
        self.assertEqual(self.get('spending')['labels'],['Others'])
        self.assertEqual(self.get('spending')['total'],26.3)
        self.post('update_category', transaction_id=tx,category='Food')
        self.assertIsNone(self.get(f'transaction/{tx}')['description'])
        self.post('bucket', transaction_id=tx,bucket='household')
        self.assertIsNone(self.get('pending')[0]['category'])
        self.post('update_category',status=400,transaction_id=tx,category='Food')
        self.post('update_category',transaction_id=tx,category='Transfer')
        self.check('149986.85','299986.85')
        self.assertEqual(self.get('spending?bucket=household')['total'],13.15)

    def test_spending_intervals(self):
        self.start()
        today = date.fromisoformat(self.main.period_bounds(1)[1])

        def expense(age, amount, category='Food'):
            self.post('add_transaction', date=(today-timedelta(days=age)).isoformat(),
                      time='14:25', amount=amount, bucket='personal', category=category)

        empty = self.get('spending?days=7')
        self.assertEqual(empty['comparison']['status'], 'incomplete')
        self.assertEqual(len(empty['pattern']), 7)
        self.assertTrue(all(Decimal(b['amount']) == 0 for b in empty['pattern']))
        expense(95, '3.10')
        self.assertEqual(Decimal(self.get('spending?days=7')['comparison']['prior']), 0)
        expense(13, '8.22')
        expense(7, '12.15')
        expense(6, '19.02')
        expense(0, '1.34', 'Shopping')
        expense(27, '1.01')
        expense(28, '11.88')
        expense(89, '0.01')
        expense(90, '9.99')
        self.add('8400', 'personal', 'credit')
        self.add('40', 'household')
        self.add('12', None)
        self.post('pools', kind='move', amount='45.00')
        week = self.get('spending?days=7')
        self.assertEqual(week['comparison'],dict(status='complete',prior='20.37',difference='-0.01'))
        self.assertEqual(week['exact_total'],'20.36')
        self.assertEqual(week['pattern'][0]['amount'],'19.02')
        self.assertEqual(week['pattern'][-1]['amount'],'1.34')
        self.assertEqual(self.get('spending?days=7&bucket=household')['total'],40)
        for days, count in [(7,7),(14,14),(28,4),(90,13)]:
            report = self.get(f'spending?days={days}')
            intervals = report['pattern']
            self.assertEqual(len(intervals),count)
            cursor = today - timedelta(days=days-1)
            for bar in intervals:
                self.assertEqual(bar['start'],cursor.isoformat())
                cursor = date.fromisoformat(bar['end']) + timedelta(days=1)
            self.assertEqual(cursor,today + timedelta(days=1))
            self.assertEqual(sum(Decimal(b['amount']) for b in intervals),
                             sum(map(Decimal,report['exact_values'])))
            tx = self.get(f'transactions?days={days}')
            self.assertEqual(sum(Decimal(t['amount']) for t in tx if t['direction']=='debit'),
                             Decimal(report['exact_total']))
        expense(850,'1')
        all_time = self.get('spending?days=0')
        self.assertIsNone(all_time['comparison'])
        months = all_time['pattern']
        self.assertGreater(len(months),24)
        self.assertEqual(months[0]['start'],(today-timedelta(days=850)).replace(day=1).isoformat())
        self.assertEqual(months[-1]['end'],today.isoformat())
        self.assertTrue(any(not Decimal(m['amount']) for m in months))
        self.assertEqual(sum(Decimal(m['amount']) for m in months),Decimal(all_time['exact_total']))

    def test_periods_and_legacy(self):
        self.start()
        today = date.today()
        for days in (0,6,7,13,14,27,28,89,90):
            self.post('add_transaction',date=(today-timedelta(days=days)).isoformat(),
                      amount='1',time='01:00',category='Mart',bucket='personal')
        for period,count in [(7,2),(14,4),(28,6),(90,8),(0,9)]:
            self.assertEqual(self.get(f'spending?days={period}')['total'],count)
            self.assertEqual(len(self.get(f'transactions?days={period}')),count)
        with self.main.get_db_connection() as conn, conn.cursor() as cur:
            for category in ('Other','Others','Tuition'):
                cur.execute("""INSERT INTO transactions (amount, date, time, category, bucket)
                               VALUES (5,%s,'03:00',%s,'personal')""",(today.isoformat(),category))
        report = self.get('spending?days=7')
        self.assertEqual(dict(zip(report['labels'],report['values'])),{'Others':10,'Tuition':5,'Mart':2})
        self.assertIn('Other',[t['category'] for t in self.get('transactions')])
        self.check(149991,300000)

    def test_corrections(self):
        self.post('pools', status=400, kind='snapshot', bank='1', household='2')
        self.start()
        self.post('pools', status=400, kind='snapshot', bank='2', household='2')
        self.post('pools', status=400, kind='move', amount='300001')
        self.post('pools', status=400, kind='move', amount='0.001')
        self.sms('10.01','sent to')
        self.post('bucket', transaction_id=1, bucket='personal')
        self.add('20.02','household')
        self.add('0.03','personal','credit')
        self.check('149990.02','299979.98')
        self.post('pools', kind='correction', bucket='personal', amount='10.15')
        self.post('pools', kind='correction', bucket='household', amount='0')
        self.check('10.15',0)
        self.assertEqual(len(self.get('pools')['history']),3)
        self.assertEqual(self.get('spending')['total'],10.01)
        self.assertEqual(self.get('spending?bucket=household')['total'],20.02)


if __name__ == '__main__':
    unittest.main()
