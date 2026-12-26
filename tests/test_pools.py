"""Run from repository root with python -m unittest discover -s tests.
Uses only a disposable localhost PostgreSQL cluster on 55491, user testuser.
"""
import os
import unittest
from datetime import date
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
        return self.post('add_transaction', amount=amount, category='Food', bucket=bucket,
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
            for script in ('001_direction_bucket.sql', '002_pools.sql'):
                for _ in range(2):
                    cur.execute((Path('migrations') / script).read_text())
            for table in ('transactions','deleted_transactions'):
                cur.execute(f"SELECT direction,bucket,exact_amount,after_snapshot,category,amount=12.34567::real FROM {table}")
                self.assertEqual(cur.fetchone(), ('debit','personal',None,False,'Rent',True))
                cur.execute(f"INSERT INTO {table} (amount) VALUES (1) RETURNING bucket")
                self.assertIsNone(cur.fetchone()[0])

    def test_credits(self):
        self.start()
        for n in ('19,999.99','20,000','159,999.99','160,000'):
            self.sms(n, 'received from')
        self.assertEqual([self.get('transaction/'+str(i))['bucket'] for i in range(1,5)],
                         ['personal',None,None,'household'])
        self.assertEqual(len(self.get('pending')), 2)
        pending = self.trash(3)
        self.post('restore/'+str(pending))
        self.assertEqual(self.get('pending')[0]['direction'], 'credit')
        self.assertIsNone(self.get('pending')[0]['bucket'])
        self.check('169999.99',460000)
        self.post('bucket', transaction_id=1, bucket='household')
        self.post('bucket', transaction_id=4, bucket='personal')
        self.post('bucket', transaction_id=2, bucket='personal')
        self.check(330000,'319999.99')
        self.post('update_category', status=400, transaction_id=2, category='Food')
        self.sms('0.01','credited to')
        self.check('330000.01','319999.99')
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
        self.post('update_category', transaction_id=tx, category='Tuition')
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
        self.assertEqual(self.get('transactions')[0]['category'],'Tuition')
        self.check(30000,300000)
        trash = self.trash(tx)
        self.check(150000,300000)
        self.post('restore/'+str(trash))
        self.check(30000,300000)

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
