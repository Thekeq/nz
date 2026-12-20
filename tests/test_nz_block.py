import importlib.util
import unittest
from types import SimpleNamespace


def _missing(name):
    return importlib.util.find_spec(name) is None


@unittest.skipIf(any(_missing(m) for m in ("bs4", "curl_cffi", "requests")), "scraper deps not installed")
class NZBlockBreakerTests(unittest.TestCase):
    def setUp(self):
        from services import diarynz
        self.nz = diarynz
        diarynz._nz_blocked_at = 0.0

    def tearDown(self):
        self.nz._nz_blocked_at = 0.0

    @staticmethod
    def resp(status, headers=None):
        return SimpleNamespace(status_code=status, headers=headers or {}, text="")

    def test_cloudflare_challenge_trips_breaker(self):
        with self.assertRaises(self.nz.NZBlocked):
            self.nz._raise_if_blocked(self.resp(403, {"cf-mitigated": "challenge"}))
        self.assertTrue(self.nz.nz_blocked())
        with self.assertRaises(self.nz.NZBlocked):
            self.nz._raise_if_blocked()   # під час паузи — без жодного запиту

    def test_rate_limit_429_trips_breaker(self):
        with self.assertRaises(self.nz.NZBlocked):
            self.nz._raise_if_blocked(self.resp(429))
        self.assertTrue(self.nz.nz_blocked())

    def test_cloudflare_ip_ban_page_trips_breaker(self):
        # бан IP: 403 без cf-mitigated, впізнаємо за сторінкою Cloudflare
        page = self.resp(403)
        page.text = "<html><head><title>Access denied | nz.ua used Cloudflare to restrict access</title>"
        with self.assertRaises(self.nz.NZBlocked):
            self.nz._raise_if_blocked(page)
        self.assertTrue(self.nz.nz_blocked())

    def test_plain_403_and_200_do_not_trip(self):
        self.nz._raise_if_blocked(self.resp(200))
        self.nz._raise_if_blocked(self.resp(403))
        site_403 = self.resp(403)
        site_403.text = "<title>Доступ заборонено | Нові Знання</title>"
        self.nz._raise_if_blocked(site_403)
        self.assertFalse(self.nz.nz_blocked())

    def test_breaker_expires(self):
        self.nz._nz_blocked_at = 1.0   # давно
        self.assertFalse(self.nz.nz_blocked())

    def test_block_keeps_stored_session_and_skips_network_while_paused(self):
        calls = []

        class Scraper:
            cookies = None

            def get(self, *a, **k):
                calls.append(a)
                return NZBlockBreakerTests.resp(403, {"cf-mitigated": "challenge"})

        class DB:
            deleted = False

            def get_session_cookies(self, uid):
                return "enc"

            def delete_session_cookies(self, uid):
                DB.deleted = True

        fernet = SimpleNamespace(decrypt=lambda b: b'{"PHPSESSID": "x"}')
        scraper = Scraper()
        scraper.cookies = SimpleNamespace(update=lambda d: None)

        with self.assertRaises(self.nz.NZBlocked):
            self.nz._open_authorized_page(scraper, 1, "l", "p", db=DB(), fernet=fernet)
        self.assertFalse(DB.deleted)
        self.assertEqual(len(calls), 1)

        with self.assertRaises(self.nz.NZBlocked):
            self.nz._open_authorized_page(scraper, 1, "l", "p", db=DB(), fernet=fernet)
        self.assertEqual(len(calls), 1)   # другий виклик на сайт не пішов

    def _reuse_session(self, get):
        """_open_authorized_page зі збереженою сесією; get — відповідь/виняток сайту.
        Повертає (виняток або None, чи стерли сесію, чи пробували логінитись)."""
        state = {"deleted": False, "logged_in": False}

        class DB:
            def get_session_cookies(self, uid):
                return "enc"

            def delete_session_cookies(self, uid):
                state["deleted"] = True

            def record_nz_session_event(self, event):
                pass

        scraper = SimpleNamespace(get=get, cookies=SimpleNamespace(update=lambda d: None))
        fernet = SimpleNamespace(decrypt=lambda b: b'{"PHPSESSID": "x"}')
        original_login = self.nz._login_nz

        def fake_login(*a):
            state["logged_in"] = True
            raise RuntimeError("stop after login attempt")

        self.nz._login_nz = fake_login
        try:
            self.nz._open_authorized_page(scraper, 1, "l", "p", db=DB(), fernet=fernet)
            error = None
        except Exception as e:
            error = e
        finally:
            self.nz._login_nz = original_login
        return error, state["deleted"], state["logged_in"]

    def test_network_error_keeps_session(self):
        def get(*a, **k):
            raise ConnectionError("proxy down")
        error, deleted, logged_in = self._reuse_session(get)
        self.assertIsInstance(error, ConnectionError)
        self.assertFalse(deleted)
        self.assertFalse(logged_in)

    def test_site_error_page_keeps_session(self):
        error, deleted, logged_in = self._reuse_session(lambda *a, **k: self.resp(502))
        self.assertIsInstance(error, RuntimeError)
        self.assertFalse(deleted)
        self.assertFalse(logged_in)

    def test_login_page_means_expired_session(self):
        page = self.resp(200)
        page.text = '<form id="login-form"><input name="_csrf" value="x"><input name="LoginForm[login]"></form>'
        error, deleted, logged_in = self._reuse_session(lambda *a, **k: page)
        self.assertTrue(deleted)
        self.assertTrue(logged_in)

    def test_login_error_shows_real_site_message(self):
        def login(payload):
            class Scraper:
                def get(self, *a, **k):
                    return SimpleNamespace(status_code=200, headers={}, text='<input name="_csrf" value="x">')

                def post(self, *a, **k):
                    return SimpleNamespace(status_code=200, headers={}, json=lambda: payload, text=str(payload))
            try:
                self.nz._login_nz(Scraper(), "l", "p")
                return None
            except self.nz.InvalidCredentials as e:
                return str(e)

        self.assertEqual(login({"loginform-password": ["Невірний пароль"]}), "Невірний пароль")
        with self.assertLogs("services.diarynz", "WARNING"):
            self.assertEqual(login({"loginform-verifycode": ["Код неправильний"]}), "Код неправильний")
        self.assertIsNone(login({}))

@unittest.skipIf(any(_missing(m) for m in ("bs4", "curl_cffi", "requests")), "scraper deps not installed")
class NZProxyTests(unittest.TestCase):
    def test_requests_go_through_nz_proxy(self):
        import os
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest import mock
        from services import diarynz

        seen = []

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.path)   # через HTTP-проксі curl шле повний URL
                self.send_response(200)
                self.end_headers()

        server = HTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        with mock.patch.dict(os.environ, {"NZ_PROXY": f"http://127.0.0.1:{server.server_port}"}):
            scraper = diarynz._new_scraper()
        self.addCleanup(scraper.close)

        scraper.get("http://nz.example/schedule/diary", timeout=5)
        self.assertEqual(seen, ["http://nz.example/schedule/diary"])



@unittest.skipIf(any(_missing(m) for m in ("bs4", "curl_cffi", "requests")), "scraper deps not installed")
class NZBackgroundRateTests(unittest.TestCase):
    def test_only_background_requests_are_paced(self):
        import asyncio
        import os
        import time
        from unittest import mock
        from services import diarynz

        def three_slots():
            start = time.monotonic()
            for _ in range(3):
                diarynz._wait_background_slot()
            return time.monotonic() - start

        async def background_task():
            diarynz.nz_background.set(True)          # як у main.supervised
            return await asyncio.to_thread(three_slots)

        async def run():
            user = await asyncio.to_thread(three_slots)
            background = await asyncio.create_task(background_task())
            return user, background

        diarynz._bg_next_slot = 0.0
        with mock.patch.dict(os.environ, {"NZ_BG_RPS": "10"}):
            user, background = asyncio.run(run())
        self.assertLess(user, 0.05)                 # кнопки юзерів не чекають
        self.assertGreaterEqual(background, 0.18)   # 3 запити при 10/с: паузи 0.1 + 0.1

if __name__ == "__main__":
    unittest.main()
