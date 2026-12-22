import datetime
import importlib.util
import unittest


@unittest.skipIf(importlib.util.find_spec("aiogram") is None, "bot deps not installed")
class GradesIntervalTests(unittest.TestCase):
    def test_frequent_on_weekday_daytime_rare_otherwise(self):
        from services.background import grades_check_interval, GRADES_ACTIVE_SEC, GRADES_IDLE_SEC, KYIV_TZ

        def at(y, m, d, h):
            return KYIV_TZ.localize(datetime.datetime(y, m, d, h))

        self.assertEqual(grades_check_interval(at(2026, 12, 21, 10)), GRADES_ACTIVE_SEC)  # понеділок вдень
        self.assertEqual(grades_check_interval(at(2026, 12, 21, 20)), GRADES_ACTIVE_SEC)  # вечір, ще ставлять
        self.assertEqual(grades_check_interval(at(2026, 12, 21, 23)), GRADES_IDLE_SEC)    # ніч
        self.assertEqual(grades_check_interval(at(2026, 12, 21, 6)), GRADES_IDLE_SEC)     # рано вранці
        self.assertEqual(grades_check_interval(at(2026, 12, 26, 12)), GRADES_IDLE_SEC)    # субота


    def test_reminder_fetches_at_most_twice(self):
        from services.background import reminder_fetch_due, KYIV_TZ

        lesson = KYIV_TZ.localize(datetime.datetime(2026, 12, 21, 9, 0))
        minus = lambda m: lesson - datetime.timedelta(minutes=m)
        self.assertTrue(reminder_fetch_due(0, minus(5), lesson))    # початок вікна
        self.assertFalse(reminder_fetch_due(1, minus(4), lesson))   # не щохвилини
        self.assertFalse(reminder_fetch_due(1, minus(3), lesson))
        self.assertTrue(reminder_fetch_due(1, minus(2), lesson))    # друга спроба
        self.assertFalse(reminder_fetch_due(2, minus(1), lesson))   # більше ні


if __name__ == "__main__":
    unittest.main()
