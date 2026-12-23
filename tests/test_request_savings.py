import datetime
import importlib.util
import unittest
from types import SimpleNamespace
from unittest import mock

DIARY = """<div class="diary-item"><div class="diary-item__title">Сьогодні, 21 грудня</div>
<div class="diary-box"><span class="diary-item__label">Алгебра</span>
<div class="diary-lesson-row"><div class="diary-lesson-text"><p>Д/з: вправа 5</p></div></div></div></div>
<a class="pnl-next diary-link" href="/schedule/diary?next=1">next</a>"""
NEXT = """<div class="diary-item"><div class="diary-item__title">Понеділок, 22 грудня</div>
<div class="diary-box"><span class="diary-item__label">Хімія</span></div></div>"""


def grades_page(selected):
    marks = {"1": "7 8", "2": "11"}[selected]
    options = "".join(
        f'<option value="{i}" {"selected" if i == selected else ""}>2026-2027 [{i}]'
        f'{" (поточний)" if i == "2" else ""}</option>' for i in ("1", "2"))
    return (f'<form id="semester-select-form"><input name="_csrf" value="t"></form>'
            f'<select id="personalselectform-semester_id">{options}</select>'
            f'<table class="marks-report"><tbody><tr><td>1</td><td>Алгебра</td><td>{marks}</td></tr></tbody></table>')


class Site:
    """Фейковий nz.ua: рахує запити і пам'ятає обраний семестр."""
    def __init__(self):
        self.calls, self.semester = [], "2"
        self.cookies = SimpleNamespace(jar=[])

    def get(self, url, params=None, **k):
        self.calls.append(("GET", url, params))
        text = grades_page(self.semester) if "grades" in url else NEXT if "next=1" in url else DIARY
        return SimpleNamespace(status_code=200, headers={}, text=text)

    def post(self, url, data=None, **k):
        self.calls.append(("POST", url, data))
        self.semester = data["semester_id"]

    def close(self):
        pass


@unittest.skipIf(any(importlib.util.find_spec(m) is None for m in ("bs4", "curl_cffi", "requests", "pytz")),
                 "scraper deps not installed")
class RequestSavingsTests(unittest.TestCase):
    def setUp(self):
        from services import diarynz
        self.nz, self.site, self.active = diarynz, Site(), True
        self.real_cache_active = diarynz._diary_cache_active
        diarynz.clear_user_session_cache(1)
        self.addCleanup(diarynz.clear_user_session_cache, 1)
        for target, value in (
            ("_get_scraper", lambda uid: (self.site, True)),
            ("_login_nz", lambda *a: None),
            ("_diary_cache_active", lambda now=None: self.active),
        ):
            patcher = mock.patch.object(diarynz, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.nz._nz_blocked_at = 0.0

    def test_cache_hours(self):
        at = lambda h, m: datetime.datetime(2026, 12, 21, h, m)
        self.assertFalse(self.real_cache_active(at(14, 59)))
        self.assertTrue(self.real_cache_active(at(15, 0)))
        self.assertTrue(self.real_cache_active(at(23, 59)))
        self.assertFalse(self.real_cache_active(at(0, 1)))    # нова доба — «сьогодні» інше

    def test_buttons_share_one_page(self):
        first = self.nz.get_schedule_data("l", "p", user_id=1)
        self.assertEqual(len(self.site.calls), 2)      # цей тиждень + завтра з наступного
        self.assertEqual(first, self.nz.get_schedule_data("l", "p", user_id=1))
        self.assertIn("сьогодні", self.nz.get_homework_data("l", "p", user_id=1))
        self.assertEqual(len(self.site.calls), 2)
        self.assertIn("Завтра — 22 грудня", first)

    def test_other_password_does_not_hit_cache(self):
        self.nz.get_homework_data("l", "p", user_id=1)
        self.nz.get_homework_data("l", "wrong", user_id=1)
        self.assertEqual(len(self.site.calls), 2)

    def test_no_cache_during_school(self):
        self.active = False
        self.nz.get_homework_data("l", "p", user_id=1)
        self.nz.get_homework_data("l", "p", user_id=1)
        self.assertEqual(len(self.site.calls), 2)

    def test_digest_is_one_request(self):
        schedule, homework = self.nz.get_day_digest("l", "p", user_id=1)
        self.assertIn("Алгебра", schedule)
        self.assertIn("вправа 5", homework)
        self.assertEqual(len(self.site.calls), 1)

    def test_year_grades_reuse_current_page_and_past_semester(self):
        data = self.nz.get_grades_data("l", "p", user_id=1)
        self.assertEqual(data["subjects"]["Алгебра"]["all"], [7, 8, 11])
        self.assertEqual(len(self.site.calls), 4)      # сторінка, семестр 1 (POST+GET), повернення
        self.assertEqual(self.site.semester, "2")
        self.assertEqual(data, self.nz.get_grades_data("l", "p", user_id=1))
        self.assertEqual(len(self.site.calls), 5)

    def test_wrapped_is_one_request(self):
        data = self.nz.get_grades_data("l", "p", days_back=5, user_id=1)
        self.assertEqual(data["subjects"]["Алгебра"]["all"], [11])
        self.assertEqual(len(self.site.calls), 1)
        self.assertIn("date_from", self.site.calls[0][2])


if __name__ == "__main__":
    unittest.main()
