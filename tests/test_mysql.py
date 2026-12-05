"""Integracao opcional: aceita exclusivamente um banco descartavel de testes."""
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault('TOKEN', '123456789:OFFLINE_TEST_TOKEN')
os.environ.setdefault('CANAL_ID', '-1000000000000')

import bot
import vip_store


@unittest.skipUnless(os.getenv('EXNESS_TEST_MYSQL') == '1', 'Requer banco MySQL descartável e EXNESS_TEST_MYSQL=1.')
class MySQLIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name = os.environ.get('MYSQL_DATABASE', '')
        if not re.fullmatch(r'botexness_test_[a-z0-9_]+', name):
            raise RuntimeError('Integração recusada: use um banco exclusivo botexness_test_*.')
        bot.init_db()
        vip_store.init_schema()

    def setUp(self):
        conn = vip_store.db()
        try:
            cur = conn.cursor()
            for table in ('vip_states', 'vip_events', 'vip_invites', 'usuarios_aprovados', 'leads_iniciados'):
                cur.execute('DELETE FROM ' + table)
            conn.commit()
        finally:
            conn.close()

    def user(self, tid=9001):
        return SimpleNamespace(id=tid, username='test', first_name='Teste', last_name=None)

    def test_state_survives_restart_and_manual_approval_without_lead(self):
        vip_store.approve(9001, 'a@example.invalid', '12345678')
        vip_store.set_mode(9001, 'support')
        result = vip_store.state(9001)
        self.assertTrue(result['approved'])
        self.assertEqual(result['mode'], 'support')

    def test_validation_does_not_end_customer_support(self):
        vip_store.set_mode(9001, 'support')
        vip_store.validation(9001, 'erro')
        result = vip_store.state(9001)
        self.assertEqual(result['mode'], 'support')
        self.assertEqual(result['validation_status'], 'erro')

    def test_duplicate_email_and_uid_prefix_are_rejected(self):
        uid = '12345678-1234-4234-8234-123456789012'
        vip_store.approve(9001, 'a@example.invalid', uid)
        with self.assertRaises(vip_store.AccountAlreadyLinked):
            vip_store.approve(9002, 'A@example.invalid', 'other')
        with self.assertRaises(vip_store.AccountAlreadyLinked):
            vip_store.approve(9002, 'b@example.invalid', '12345678')
        self.assertFalse(vip_store.state(9002)['approved'])

    def test_concurrent_approvals_only_admit_one_telegram(self):
        def attempt(tid):
            try:
                vip_store.approve(tid, 'same@example.invalid', '12345678')
                return 'approved'
            except vip_store.AccountAlreadyLinked:
                return 'duplicate'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [9001, 9002]))
        self.assertCountEqual(results, ['approved', 'duplicate'])

    def test_approval_is_idempotent_and_preserves_uid_when_missing(self):
        vip_store.approve(9001, 'a@example.invalid', '12345678')
        vip_store.approve(9001, 'a@example.invalid')
        conn = vip_store.db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT client_uid FROM usuarios_aprovados WHERE telegram_id=9001')
            self.assertEqual(cur.fetchone()[0], '12345678')
        finally:
            conn.close()

    def test_invites_are_reused_until_consumed(self):
        vip_store.save_invite('https://t.me/+first', 9001, datetime.now(timezone.utc) + timedelta(hours=1))
        self.assertEqual(vip_store.active_invite(9001), 'https://t.me/+first')
        self.assertEqual(vip_store.invite('https://t.me/+first')['telegram_id'], 9001)
        vip_store.consume_invite('https://t.me/+first')
        self.assertIsNone(vip_store.active_invite(9001))

    def test_events_capture_source_and_deduplicate_same_update(self):
        bot.registrar_lead_inicio(self.user(), 'instagram')
        vip_store.event(9001, 'email_enviado', 'update-1')
        vip_store.event(9001, 'email_enviado', 'update-1')
        result = vip_store.funnel()
        self.assertEqual(result['counts']['started'], 1)
        self.assertEqual(result['events'], [{'source': 'instagram', 'kind': 'email_enviado', 'people': 1}])
        conn = vip_store.db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM vip_events')
            self.assertEqual(cur.fetchone()[0], 1)
        finally:
            conn.close()

    def test_legacy_duplicate_rows_are_preserved(self):
        conn = vip_store.db()
        try:
            cur = conn.cursor()
            cur.executemany('INSERT INTO usuarios_aprovados(telegram_id,email,client_uid) VALUES (%s,%s,%s)',
                            [(9001, 'legacy@example.invalid', '12345678'), (9002, 'legacy@example.invalid', '12345678')])
            conn.commit()
        finally:
            conn.close()
        vip_store.init_schema()
        self.assertTrue(vip_store.state(9001)['approved'])
        self.assertTrue(vip_store.state(9002)['approved'])
        with self.assertRaises(vip_store.AccountAlreadyLinked):
            vip_store.approve(9003, 'legacy@example.invalid', '12345678')


if __name__ == '__main__':
    unittest.main()
