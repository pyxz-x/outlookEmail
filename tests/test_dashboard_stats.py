"""GET /api/dashboard/stats 的统计口径与语句数上限测试。"""

import importlib
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch


os.environ.setdefault('SECRET_KEY', 'test-secret-key')
if 'DATABASE_PATH' not in os.environ:
    _temp_dir = tempfile.mkdtemp(prefix='outlookEmail-dashboard-tests-')
    os.environ['DATABASE_PATH'] = os.path.join(_temp_dir, 'test.db')

import sys  # noqa: E402

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

web_outlook_app = importlib.import_module('web_outlook_app')


class DashboardStatsTests(unittest.TestCase):
    def setUp(self):
        self.app = web_outlook_app.app
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()

        with self.app.app_context():
            web_outlook_app.init_db()
            db = web_outlook_app.get_db()
            db.execute('DELETE FROM outlook_upload_accounts')
            db.execute('DELETE FROM accounts')
            db.execute("DELETE FROM groups WHERE name NOT IN ('默认分组', '临时邮箱')")
            db.execute(
                "DELETE FROM settings WHERE key IN "
                "('refresh_strategy_mode', 'enable_scheduled_refresh', 'refresh_token_expires_within_days')"
            )
            db.commit()

        with self.client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['login_session_version'] = web_outlook_app.DEFAULT_LOGIN_SESSION_VERSION

    # ---------- 数据构造辅助 ----------

    def _create_group(self, name):
        with self.app.app_context():
            db = web_outlook_app.get_db()
            cursor = db.execute(
                '''
                INSERT INTO groups (name, description, color, sort_order, is_system)
                VALUES (?, '', '#123456', 999, 0)
                ''',
                (name,),
            )
            db.commit()
            return int(cursor.lastrowid)

    def _insert_upload(self, email_addr, is_authorized=0, created_at=None):
        with self.app.app_context():
            db = web_outlook_app.get_db()
            if created_at is None:
                db.execute(
                    'INSERT INTO outlook_upload_accounts (email, password, is_authorized) VALUES (?, ?, ?)',
                    (email_addr, 'pwd', is_authorized),
                )
            else:
                db.execute(
                    '''
                    INSERT INTO outlook_upload_accounts (email, password, is_authorized, created_at)
                    VALUES (?, ?, ?, ?)
                    ''',
                    (email_addr, 'pwd', is_authorized, created_at),
                )
            db.commit()

    def _insert_account(self, email_addr, status='active', refresh_token='',
                        group_id=1, client_id='', account_type='outlook',
                        expires_at=None, refresh_status='never'):
        with self.app.app_context():
            db = web_outlook_app.get_db()
            cursor = db.execute(
                '''
                INSERT INTO accounts (
                    email, password, client_id, refresh_token, group_id, status,
                    account_type, refresh_token_expires_at, last_refresh_status
                )
                VALUES (?, '', ?, ?, ?, ?, ?, ?, ?)
                ''',
                (email_addr, client_id, refresh_token, group_id, status,
                 account_type, expires_at or '', refresh_status),
            )
            db.commit()
            return int(cursor.lastrowid)

    def _set_setting(self, key, value):
        with self.app.app_context():
            web_outlook_app.set_setting(key, value)

    def _stats(self):
        response = self.client.get('/api/dashboard/stats')
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    # ---------- 用例 ----------

    def test_empty_database_returns_zeros_and_empty_top_groups(self):
        payload = self._stats()

        self.assertTrue(payload['success'])
        stats = payload['stats']

        self.assertEqual(stats['upload'], {
            'total': 0, 'authorized': 0, 'unauthorized': 0, 'authorized_percent': 0.0,
            'added_today': 0, 'authorized_today': 0,
        })
        self.assertEqual(stats['accounts']['total'], 0)
        self.assertEqual(stats['accounts']['active'], 0)
        self.assertEqual(stats['accounts']['inactive'], 0)
        self.assertEqual(stats['accounts']['with_token'], 0)
        self.assertEqual(stats['accounts']['without_token'], 0)
        self.assertEqual(stats['accounts']['authorized_percent'], 0.0)
        self.assertEqual(stats['top_groups'], [])
        self.assertIsInstance(stats['generated_at'], str)

    def test_upload_accounts_counts_and_today_metrics(self):
        # 已授权口径绑定刷新成功：a/b 有刷新成功的正式账号，c 虽然标记为 1 但没有成功记录
        self._insert_account('a@outlook.com', refresh_token='rt-a', refresh_status='success')
        self._insert_account('b@outlook.com', refresh_token='rt-b', refresh_status='success')
        self._insert_upload('a@outlook.com', is_authorized=0)
        self._insert_upload('b@outlook.com', is_authorized=0)
        self._insert_upload('c@outlook.com', is_authorized=1, created_at='2000-01-01 00:00:00')
        self._insert_upload('d@outlook.com', is_authorized=0, created_at='2000-01-01 00:00:00')

        upload = self._stats()['stats']['upload']

        self.assertEqual(upload['total'], 4)
        self.assertEqual(upload['authorized'], 2)
        self.assertEqual(upload['unauthorized'], 2)
        self.assertEqual(upload['authorized_percent'], 50.0)
        # 只有默认 CURRENT_TIMESTAMP 写入的两条属于“今天”
        self.assertEqual(upload['added_today'], 2)
        self.assertEqual(upload['authorized_today'], 2)

    def test_accounts_counts_tokens_and_percent(self):
        self._insert_account('active-token@outlook.com', status='active', refresh_token='rt-1',
                             refresh_status='success')
        self._insert_account('active-token2@outlook.com', status='active', refresh_token='rt-2',
                             refresh_status='success')
        self._insert_account('active-empty@outlook.com', status='active', refresh_token='   ')
        self._insert_account('inactive@outlook.com', status='inactive', refresh_token='rt-3',
                             refresh_status='failed')

        stats = self._stats()['stats']
        accounts = stats['accounts']

        self.assertEqual(accounts['total'], 4)
        self.assertEqual(accounts['active'], 3)
        self.assertEqual(accounts['inactive'], 1)
        self.assertEqual(accounts['with_token'], 3)
        self.assertEqual(accounts['without_token'], 1)
        # 只有最近一次刷新成功的两个账号算已授权（刷新失败的不算）
        self.assertEqual(accounts['authorized'], 2)
        self.assertEqual(accounts['unauthorized'], 2)
        self.assertEqual(accounts['authorized_percent'], 50.0)
        self.assertEqual(stats['top_groups'], [
            {'id': 1, 'name': '默认分组', 'account_count': 4},
        ])

    def test_top_groups_sorted_desc_and_limited_to_eight(self):
        group_ids = {}
        for index in range(1, 11):
            group_id = self._create_group(f'分组{index}')
            group_ids[index] = group_id
            for account_index in range(index):
                self._insert_account(f'g{index}-{account_index}@outlook.com', group_id=group_id)

        # 无分组账号不进 top_groups
        self._insert_account('no-group@outlook.com', group_id=None)

        top_groups = self._stats()['stats']['top_groups']

        self.assertEqual(len(top_groups), 8)
        counts = [row['account_count'] for row in top_groups]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(counts, [10, 9, 8, 7, 6, 5, 4, 3])
        self.assertEqual(top_groups[0]['id'], group_ids[10])
        self.assertEqual(top_groups[0]['name'], '分组10')
        self.assertNotIn('no-group@outlook.com', [row['name'] for row in top_groups])

    def test_refresh_settings_and_expiry_metrics(self):
        self._set_setting('refresh_strategy_mode', 'expiry')
        self._set_setting('enable_scheduled_refresh', 'true')
        self._set_setting('refresh_token_expires_within_days', '10')

        now = datetime.now(web_outlook_app.OUTLOOK_REFRESH_TIMEZONE)
        soon = web_outlook_app.format_refresh_token_datetime(now + timedelta(days=5))
        far = web_outlook_app.format_refresh_token_datetime(now + timedelta(days=90))
        past = web_outlook_app.format_refresh_token_datetime(now - timedelta(days=1))

        self._insert_account('soon@outlook.com', client_id='cid-1', refresh_token='rt', expires_at=soon)
        self._insert_account('past@outlook.com', client_id='cid-2', refresh_token='rt', expires_at=past)
        self._insert_account('far@outlook.com', client_id='cid-3', refresh_token='rt', expires_at=far)
        self._insert_account('unknown@outlook.com', client_id='cid-4', refresh_token='rt', expires_at='')
        # 非 refreshable 账号不应计入到期口径
        self._insert_account('notoken@outlook.com', client_id='cid-5', refresh_token='', expires_at='')
        self._insert_account('nonoutlook@outlook.com', client_id='cid-6', refresh_token='rt',
                             account_type='imap', expires_at='')
        self._insert_account('inactive-expiry@outlook.com', client_id='cid-7', refresh_token='rt',
                             status='inactive', expires_at='')

        refresh = self._stats()['stats']['refresh']

        self.assertEqual(refresh['mode'], 'expiry')
        self.assertEqual(refresh['mode_label'], '按到期时间刷新')
        self.assertTrue(refresh['legacy_enabled'])
        self.assertEqual(refresh['expires_within_days'], 10)
        self.assertEqual(refresh['expiring_soon'], 2)   # 已过期 + 5 天后到期
        self.assertEqual(refresh['unknown_expiry'], 1)  # 仅 unknown@outlook.com

    def test_request_executes_at_most_six_sql_statements(self):
        self._insert_upload('a@outlook.com', is_authorized=1)
        self._insert_account('a@outlook.com', client_id='cid', refresh_token='rt')

        statements = []
        original_connect = web_outlook_app.db_compat.connect

        def tracing_connect(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(web_outlook_app.db_compat, 'connect', tracing_connect):
            response = self.client.get('/api/dashboard/stats')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['success'])
        self.assertLessEqual(len(statements), 6, f'SQL 条数超限: {statements}')

    def test_unknown_refresh_mode_falls_back_to_label(self):
        self._set_setting('refresh_strategy_mode', 'no-such-mode')

        refresh = self._stats()['stats']['refresh']

        self.assertEqual(refresh['mode'], 'no-such-mode')
        self.assertEqual(refresh['mode_label'], '未设置')
        self.assertFalse(refresh['legacy_enabled'])

    def test_unexpected_error_returns_json_500(self):
        with patch.object(
            web_outlook_app, 'format_refresh_token_datetime',
            side_effect=RuntimeError('boom'),
        ):
            response = self.client.get('/api/dashboard/stats')

        self.assertEqual(response.status_code, 500)
        payload = response.get_json()
        self.assertIsNotNone(payload)
        self.assertFalse(payload['success'])
        self.assertIn('boom', payload['error'])

    def test_endpoint_requires_login(self):
        anonymous = self.app.test_client()
        response = anonymous.get('/api/dashboard/stats')

        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.get_json()['success'])


if __name__ == '__main__':
    unittest.main()
