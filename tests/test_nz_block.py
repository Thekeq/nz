import importlib.util
import unittest
from types import SimpleNamespace


def _missing(name):
    return importlib.util.find_spec(name) is None


@unittest.skipIf(any(_missing(m) for m in ("bs4", "cloudscraper", "requests")), "scraper deps not installed")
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

    def test_plain_403_and_200_do_not_trip(self):
        self.nz._raise_if_blocked(self.resp(200))
        self.nz._raise_if_blocked(self.resp(403))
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


if __name__ == "__main__":
    unittest.main()
