"""浏览器自动授权（Outlook邮箱授权 -> 自动授权）相关测试。

覆盖：
- engine 参数归一化与代理配置转换；
- 授权码换取 token；
- 授权任务登记 / SSE 分发到浏览器引擎；
- 前端入口（行内「自动授权」按钮、engine 参数）存在；
- 用本地 Mock 登录页真实驱动一次 Playwright 自动填写（缺少浏览器时跳过）。
"""
import importlib
import json
import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


os.environ.setdefault('SECRET_KEY', 'test-secret-key')
_test_root = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.test_tmp')
os.makedirs(_test_root, exist_ok=True)
_temp_dir = os.path.join(_test_root, 'browser_oauth')
os.makedirs(_temp_dir, exist_ok=True)
os.environ['DATABASE_PATH'] = os.path.join(_temp_dir, 'test.db')

web_outlook_app = importlib.import_module('web_outlook_app')

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeTokenResponse:
    def __init__(self, payload=None, status_code=200, text=''):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError('no json')
        return self._payload


class FakeTokenSession:
    def __init__(self, response):
        self.response = response
        self.post_calls = []

    def post(self, url, data=None, **kwargs):
        self.post_calls.append((url, data or {}, kwargs))
        return self.response


class EngineAndProxyTests(unittest.TestCase):
    def test_normalize_engine(self):
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine('browser'), 'browser')
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine('BROWSER'), 'browser')
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine('http'), 'http')
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine(''), 'http')
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine(None), 'http')
        self.assertEqual(web_outlook_app.normalize_graph_oauth_engine('unknown'), 'http')

    def test_proxy_settings(self):
        self.assertIsNone(web_outlook_app._playwright_proxy_settings(''))
        proxy = web_outlook_app._playwright_proxy_settings('http://user:p%40ss@127.0.0.1:8080')
        self.assertEqual(proxy['server'], 'http://127.0.0.1:8080')
        self.assertEqual(proxy['username'], 'user')
        self.assertEqual(proxy['password'], 'p@ss')
        socks = web_outlook_app._playwright_proxy_settings('socks5://127.0.0.1:1080')
        self.assertEqual(socks['server'], 'socks5://127.0.0.1:1080')
        scoped = web_outlook_app._playwright_proxy_settings('127.0.0.1:7890')
        self.assertEqual(scoped['server'], 'http://127.0.0.1:7890')


class ExchangeCodeTests(unittest.TestCase):
    def test_exchange_returns_refresh_token(self):
        session = FakeTokenSession(FakeTokenResponse({
            'access_token': 'at',
            'refresh_token': 'rt-browser',
            'refresh_token_expires_in': 3600,
        }))
        result = web_outlook_app.exchange_graph_authorization_code(
            'the-code',
            client_id='client-1',
            redirect_uri='http://localhost:8080',
            scope='offline_access',
            authority='consumers',
            session=session,
        )
        self.assertTrue(result['success'])
        self.assertEqual(result['refresh_token'], 'rt-browser')
        self.assertEqual(result['client_id'], 'client-1')
        url, data, _ = session.post_calls[0]
        self.assertIn('/consumers/oauth2/v2.0/token', url)
        self.assertEqual(data['grant_type'], 'authorization_code')
        self.assertEqual(data['code'], 'the-code')

    def test_exchange_missing_refresh_token(self):
        session = FakeTokenSession(FakeTokenResponse({'access_token': 'at'}))
        result = web_outlook_app.exchange_graph_authorization_code(
            'the-code',
            client_id='client-1',
            redirect_uri='http://localhost:8080',
            scope='offline_access',
            authority='consumers',
            session=session,
        )
        self.assertFalse(result['success'])
        self.assertIn('refresh_token', result['error'])

    def test_exchange_error_payload(self):
        session = FakeTokenSession(FakeTokenResponse({
            'error': 'invalid_grant',
            'error_description': 'AADSTS70000: bad code',
        }))
        result = web_outlook_app.exchange_graph_authorization_code(
            'the-code',
            client_id='client-1',
            redirect_uri='http://localhost:8080',
            scope='offline_access',
            authority='consumers',
            session=session,
        )
        self.assertFalse(result['success'])
        self.assertIn('AADSTS70000', result['details'])


class BrowserEngineRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = web_outlook_app.app
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['logged_in'] = True

        with self.app.app_context():
            web_outlook_app.init_db()
            db = web_outlook_app.get_db()
            db.execute('DELETE FROM accounts')
            db.execute('DELETE FROM outlook_upload_accounts')
            db.commit()
            self.account_id = web_outlook_app.add_upload_account(
                'browser-auto@example.com', 'mail-password', 'browser note'
            )['id']
            web_outlook_app.get_db().commit()

    def test_endpoint_registers_browser_engine(self):
        response = self.client.post('/api/oauth/graph-extract-token', json={
            'account_id': self.account_id,
            'mode': 'graph',
            'engine': 'browser',
        })
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['engine'], 'browser')
        with self.app.app_context():
            task_ids = list(web_outlook_app.GRAPH_OAUTH_TASKS.keys())
            self.assertEqual(len(task_ids), 1)
            self.assertEqual(web_outlook_app.GRAPH_OAUTH_TASKS[task_ids[0]]['engine'], 'browser')
            web_outlook_app.GRAPH_OAUTH_TASKS.clear()

    def test_stream_dispatches_to_browser_worker(self):
        response = self.client.post('/api/oauth/graph-extract-token', json={
            'account_id': self.account_id,
            'mode': 'imap',
            'engine': 'browser',
        })
        stream_url = response.get_json()['stream_url']

        calls = []

        def fake_browser_task(account_id, output_queue, mode):
            calls.append((account_id, mode))
            output_queue.put({'type': 'complete', 'success': True})
            output_queue.put(web_outlook_app.GRAPH_OAUTH_DONE)

        with patch.object(web_outlook_app, 'run_browser_oauth_task', fake_browser_task), \
                patch.object(web_outlook_app, 'run_graph_oauth_task',
                             side_effect=AssertionError('http worker should not run')):
            stream_response = self.client.get(stream_url)
            body = stream_response.get_data(as_text=True)

        self.assertIn('"success": true', body)
        self.assertEqual(calls, [(self.account_id, 'imap')])


class BrowserWorkerTests(unittest.TestCase):
    def setUp(self):
        self.app = web_outlook_app.app
        self.app.config['TESTING'] = True
        with self.app.app_context():
            web_outlook_app.init_db()
            db = web_outlook_app.get_db()
            db.execute('DELETE FROM accounts')
            db.execute('DELETE FROM outlook_upload_accounts')
            db.commit()
            self.account_id = web_outlook_app.add_upload_account(
                'worker-browser@example.com', 'mail-password', 'worker note'
            )['id']
            web_outlook_app.get_db().commit()

    def _drain(self, output_queue):
        events = []
        while True:
            payload = output_queue.get(timeout=5)
            if payload is web_outlook_app.GRAPH_OAUTH_DONE:
                break
            events.append(payload)
        return events

    def test_worker_uses_browser_code_then_saves_account(self):
        import queue as queue_module

        output_queue = queue_module.Queue()
        with patch.object(web_outlook_app, 'browser_authorize_outlook', return_value={
            'success': True,
            'code': 'browser-code',
            'redirect_uri': 'http://localhost:8080',
            'client_id': 'client-browser',
            'scope': 'offline_access',
            'authority': 'consumers',
        }), patch.object(web_outlook_app, 'exchange_graph_authorization_code', return_value={
            'success': True,
            'refresh_token': 'rt-browser-worker',
            'client_id': 'client-browser',
        }), patch.object(web_outlook_app, 'test_refresh_token',
                         return_value=(True, '', None, 'graph')):
            web_outlook_app.run_browser_oauth_task(self.account_id, output_queue, 'graph')

        events = self._drain(output_queue)
        self.assertTrue(any(event.get('type') == 'success' for event in events), events)
        self.assertTrue(events[-1].get('success'))

        with self.app.app_context():
            row = web_outlook_app.get_db().execute(
                'SELECT is_authorized FROM outlook_upload_accounts WHERE id = ?',
                (self.account_id,),
            ).fetchone()
            self.assertEqual(row['is_authorized'], 1)
            account = web_outlook_app.get_db().execute(
                "SELECT refresh_token, authorization_type FROM accounts WHERE email = 'worker-browser@example.com'"
            ).fetchone()
            self.assertIsNotNone(account)
            self.assertTrue(str(account['refresh_token']).startswith('enc:'))
            self.assertEqual(account['authorization_type'], 'graph')

    def test_worker_reports_browser_failure(self):
        import queue as queue_module

        output_queue = queue_module.Queue()
        with patch.object(web_outlook_app, 'browser_authorize_outlook', return_value={
            'success': False,
            'error': '微软风控拦截',
            'details': 'Abuse',
        }):
            web_outlook_app.run_browser_oauth_task(self.account_id, output_queue, 'imap')

        events = self._drain(output_queue)
        self.assertTrue(any(event.get('type') == 'error' for event in events), events)
        self.assertEqual(events[-1].get('success'), False)


    def test_worker_forces_graph_scope_even_when_imap_requested(self):
        """自动授权固定使用 GraphAPI：即使请求 imap，也必须用 Graph scope + common 权威。"""
        import queue as queue_module

        output_queue = queue_module.Queue()
        captured = {}

        def fake_browser_authorize(email, password, **kwargs):
            captured.update(kwargs)
            return {
                'success': True,
                'code': 'browser-code',
                'redirect_uri': kwargs.get('redirect_uri'),
                'client_id': kwargs.get('client_id'),
                'scope': kwargs.get('scope'),
                'authority': kwargs.get('authority'),
            }

        with patch.object(web_outlook_app, 'browser_authorize_outlook', fake_browser_authorize), \
                patch.object(web_outlook_app, 'exchange_graph_authorization_code', return_value={
                    'success': True,
                    'refresh_token': 'rt-graph-forced',
                }), patch.object(web_outlook_app, 'test_refresh_token',
                                 return_value=(True, '', None, 'graph')):
            web_outlook_app.run_browser_oauth_task(self.account_id, output_queue, 'imap')

        events = self._drain(output_queue)
        self.assertEqual(captured.get('scope'), web_outlook_app.GRAPH_EXTRACT_GRAPH_SCOPE)
        self.assertEqual(captured.get('authority'), web_outlook_app.AUTO_AUTH_AUTHORITY)
        self.assertEqual(web_outlook_app.AUTO_AUTH_AUTHORITY, 'common')
        messages = ' '.join(str(event.get('message') or '') for event in events)
        self.assertIn('自动授权固定使用 GraphAPI', messages)
        self.assertIn('已忽略弹窗中选择的 IMAP 授权模式', messages)
        self.assertTrue(any(event.get('type') == 'success' for event in events), events)

    def test_worker_passes_configured_browser_path(self):
        """设置里的浏览器驱动路径会透传给浏览器启动逻辑。"""
        import queue as queue_module

        output_queue = queue_module.Queue()
        captured = {}
        configured_path = r'C:\Program Files\Google\Chrome\Application\chrome.exe'

        def fake_browser_authorize(email, password, **kwargs):
            captured.update(kwargs)
            return {'success': False, 'error': '测试中止', 'details': ''}

        with self.app.app_context():
            web_outlook_app.set_setting('outlook_auto_auth_browser_path', configured_path)
            web_outlook_app.get_db().commit()

        with patch.object(web_outlook_app, 'browser_authorize_outlook', fake_browser_authorize):
            web_outlook_app.run_browser_oauth_task(self.account_id, output_queue, 'graph')

        events = self._drain(output_queue)
        self.assertEqual(captured.get('browser_path'), configured_path)
        messages = ' '.join(str(event.get('message') or '') for event in events)
        self.assertIn(configured_path, messages)


class AutoAuthGraphSettingsTests(unittest.TestCase):
    """自动授权固定 GraphAPI 的链接与设置项。"""

    def setUp(self):
        self.app = web_outlook_app.app
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['logged_in'] = True
        with self.app.app_context():
            web_outlook_app.init_db()

    def test_authorize_url_matches_fixed_graph_link(self):
        url = web_outlook_app.build_graph_authorize_url(
            web_outlook_app.OAUTH_CLIENT_ID,
            web_outlook_app.OAUTH_REDIRECT_URI,
            web_outlook_app.GRAPH_EXTRACT_GRAPH_SCOPE,
            web_outlook_app.AUTO_AUTH_AUTHORITY,
        )
        expected = (
            'https://login.microsoftonline.com/common/oauth2/v2.0/authorize'
            '?client_id=9e5f94bc-e8a4-4e73-b8be-63364c29d753'
            '&response_type=code'
            '&redirect_uri=http%3A%2F%2Flocalhost%3A8080'
            '&response_mode=query'
            '&scope=offline_access+https%3A%2F%2Fgraph.microsoft.com%2FMail.Read'
            '+https%3A%2F%2Fgraph.microsoft.com%2FMail.ReadWrite'
            '+https%3A%2F%2Fgraph.microsoft.com%2FMail.Send'
            '+https%3A%2F%2Fgraph.microsoft.com%2FUser.Read'
            '&state=12345'
        )
        self.assertEqual(url, expected)

    def test_settings_expose_and_persist_browser_path(self):
        payload = self.client.get('/api/settings').get_json()
        self.assertIn('outlook_auto_auth_browser_path', payload['settings'])

        response = self.client.put('/api/settings', json={
            'outlook_auto_auth_browser_path': '  C:\\Chrome\\chrome.exe  ',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['success'])
        with self.app.app_context():
            self.assertEqual(
                web_outlook_app.get_setting('outlook_auto_auth_browser_path'),
                'C:\\Chrome\\chrome.exe',
            )

        # 超过 500 字符的路径应被拒绝，且不覆盖已保存值
        response = self.client.put('/api/settings', json={
            'outlook_auto_auth_browser_path': 'x' * 501,
        })
        self.assertFalse(response.get_json()['success'])
        with self.app.app_context():
            self.assertEqual(
                web_outlook_app.get_setting('outlook_auto_auth_browser_path'),
                'C:\\Chrome\\chrome.exe',
            )

    def test_frontend_marks_browser_engine_as_graph_and_exposes_setting(self):
        template_path = os.path.join(
            PROJECT_ROOT, 'templates', 'partials', 'index', 'dialogs-management.html'
        )
        with open(template_path, encoding='utf-8') as handle:
            template = handle.read()
        self.assertIn('data-target="settingsAutoAuthSection"', template)
        self.assertIn('id="settingsAutoAuthBrowserPath"', template)
        self.assertIn('id="settingsAutoAuthBrowserStatus"', template)

        with open(os.path.join(PROJECT_ROOT, 'static', 'js', 'index', '07-settings.js'),
                  encoding='utf-8') as handle:
            settings_js = handle.read()
        self.assertIn('function updateAutoAuthBrowserStatus', settings_js)
        self.assertIn('settingsAutoAuthBrowserPath', settings_js)
        self.assertIn("settings.outlook_auto_auth_browser_path", settings_js)

        with open(os.path.join(PROJECT_ROOT, 'static', 'js', 'index',
                               '12-outlook-upload-accounts.js'), encoding='utf-8') as handle:
            upload_js = handle.read()
        self.assertIn("engine === 'browser' ? 'graph' : requestedAuthMode", upload_js)


class FrontendEntryTests(unittest.TestCase):
    def test_row_renders_browser_auto_auth_button(self):
        js_path = os.path.join(PROJECT_ROOT, 'static', 'js', 'index', '12-outlook-upload-accounts.js')
        with open(js_path, encoding='utf-8') as handle:
            source = handle.read()
        self.assertIn('data-browser-auth-account-id', source)
        self.assertIn('自动授权', source)
        self.assertIn("{ engine: 'browser' }", source)
        self.assertIn('engine: engine', source)

    def test_template_has_room_for_browser_button(self):
        template_path = os.path.join(
            PROJECT_ROOT, 'templates', 'partials', 'index', 'dialogs-management.html'
        )
        with open(template_path, encoding='utf-8') as handle:
            source = handle.read()
        self.assertIn('width: 300px; min-width: 300px;">操作', source)
        self.assertIn('min-width: 1182px', source)


# ---------------------------------------------------------------------------
# 真实浏览器自动填写：对本地 Mock 登录页跑一遍 Playwright
# ---------------------------------------------------------------------------

_MOCK_LOGIN_PAGE = """<!doctype html><meta charset="utf-8"><title>Mock Login</title>
<form action="/password" method="get">
  <input id="usernameEntry" name="username" type="text">
  <button id="idSIButton9" type="submit">Next</button>
</form>"""

_MOCK_PASSWORD_PAGE = """<!doctype html><meta charset="utf-8"><title>Mock Password</title>
<form action="/finish" method="get">
  <input id="passwordEntry" name="password" type="password">
  <button id="idSIButton9" type="submit">Next</button>
</form>"""


def _start_mock_login_server(redirect_uri):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401 - silence test server logs
            return

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == '/login':
                body = _MOCK_LOGIN_PAGE.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == '/password':
                body = _MOCK_PASSWORD_PAGE.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == '/finish':
                location = redirect_uri + '?code=MOCK_CODE_123&state=mock'
                self.send_response(302)
                self.send_header('Location', location)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class BrowserAutoFillIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import playwright.sync_api  # noqa: F401
        except Exception:
            raise unittest.SkipTest('未安装 playwright，跳过浏览器自动填写测试')

    def _headless_launch(self, playwright, proxy_url='', browser_path=''):
        errors = []
        for channel in ('chrome', 'msedge'):
            try:
                return playwright.chromium.launch(channel=channel, headless=True)
            except Exception as exc:  # pragma: no cover - depends on host
                errors.append(f'{channel}: {exc}')
        raise unittest.SkipTest('本机没有可用的 Chrome/Edge：' + '；'.join(errors))

    def test_mock_login_page_autofill_and_code_capture(self):
        redirect_uri = 'http://127.0.0.1:1/callback'
        server, thread = _start_mock_login_server(redirect_uri)
        try:
            port = server.server_address[1]
            authorize_url = f'http://127.0.0.1:{port}/login'
            logs = []
            with patch.object(web_outlook_app, '_launch_browser_for_oauth', self._headless_launch):
                result = web_outlook_app.browser_authorize_outlook(
                    'user@example.com',
                    'secret-password',
                    client_id='mock-client',
                    redirect_uri=redirect_uri,
                    scope='offline_access',
                    authority='consumers',
                    authorize_url=authorize_url,
                    timeout_seconds=40,
                    log=logs.append,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(result['success'], result)
        self.assertEqual(result['code'], 'MOCK_CODE_123')
        self.assertIn('已自动填写邮箱', ' '.join(logs))
        self.assertIn('已自动填写密码', ' '.join(logs))


if __name__ == '__main__':
    unittest.main()