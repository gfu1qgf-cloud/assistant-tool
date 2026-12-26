from datetime import date, datetime
from types import SimpleNamespace
import unittest

from model.SpokenDateCheck import review_task_dates


NOW = datetime(2026, 11, 25, 20, 30)


def review(text, language="", **fields):
    return review_task_dates(SimpleNamespace(task_audio_text=text, **fields), language, now=NOW)


class SpokenDateCheckTests(unittest.TestCase):
    def test_common_opening_styles_and_languages(self):
        for code, old, expected in (
            ("zh-cn", "今天是十一月二十四日，愿你平安。", "今天是十一月二十五日，愿你平安。"),
            ("zh-tw", "今日是二〇二六年十一月二十四號。", "今日是二〇二六年十一月二十五號。"),
            ("zh", "今天是１１月２４日。", "今天是１１月２５日。"),
            ("sk", "Dnes je 24. novembra. Pokoj s vami.", "Dnes je 25. novembra. Pokoj s vami."),
            ("cs", "Dnes je 24. listopadu 2026.", "Dnes je 25. listopadu 2026."),
            ("pl", "Dziś jest 24 listopada.", "Dziś jest 25 listopada."),
            ("en", "Today is Nov. 24th, 2026.", "Today is Nov. 25th, 2026."),
            ("de", "Heute ist der 24. November.", "Heute ist der 25. November."),
            ("fr", "Aujourd’hui, c’est le 24 novembre.", "Aujourd’hui, c’est le 25 novembre."),
            ("es", "Hoy es 24 de noviembre.", "Hoy es 25 de noviembre."),
            ("it", "Oggi è il 24 novembre.", "Oggi è il 25 novembre."),
            ("pt", "Hoje é 24 de novembro.", "Hoje é 25 de novembro."),
            ("ru", "Сегодня 24 ноября.", "Сегодня 25 ноября."),
        ):
            with self.subTest(code=code, old=old):
                result = review(old, code)
                self.assertEqual(result.corrected_text, expected, result.issues)

    def test_scheduled_release_not_task_date_and_conflicts_prevent_autofix(self):
        task_fields = {"task_date": "2026-11-24", "raw": {"计划发布日期": "2026-11-26"}}
        result = review("今天是11月26日。", "zh", **task_fields)
        self.assertEqual(result.reference, date(2026, 11, 26))
        self.assertFalse(result.issues)
        self.assertFalse(review("今天是11月25日。", task_date="2026-11-26").issues)
        result = review("今天是11月24日。", raw={"计划发布日期": "2026-11-26", "发布日期": "2026-11-27"})
        self.assertTrue(result.issues)
        self.assertIsNone(result.corrected_text)

    def test_chinese_and_foreign_pair_rewrites_together_or_not_at_all(self):
        result = review("Dnes je 24. novembra.", "sk", raw={"中文台词": "今天是11月24日。"})
        self.assertEqual(result.corrected_text, "Dnes je 25. novembra.")
        self.assertEqual(result.corrected_chinese, "今天是11月25日。")
        for counterpart in ("今天是11月25日。", "今天是 10/11。", "今天为你祷告。"):
            with self.subTest(counterpart=counterpart):
                result = review("Dnes je 24. novembra.", "sk", raw={"中文台词": counterpart})
                self.assertTrue(result.issues)
                self.assertIsNone(result.corrected_text)
        result = review("The deadline is November 27.", "en", raw={"中文台词": "截止日期是十一月二十八日。"})
        self.assertIn("不一致", result.issues[-1].message)

    def test_skips_history_bible_references_unanchored_and_non_dates(self):
        for text in ("今天为你祷告。", "去年11月24日发生了许多事。", "读马太福音 11:24。",
                     "在2026-11-24之后，他有了新的机会。", "见任务 11/24。",
                     "活动可能是本周五。", "Yesterday was November 24. Today we pray."):
            with self.subTest(text=text):
                self.assertFalse(review(text).issues)

    def test_expired_deadline_never_rewritten_including_same_day_times(self):
        for code, text in (
            ("zh", "报名截止日期是十一月二十四日。"),
            ("zh", "提交截至今晚八点。"),
            ("zh", "截止日期：11月25日晚上八点。"),
            ("en", "The deadline is November 25 at 8:00 pm."),
            ("cs", "Uzávěrka je 24. listopadu."),
        ):
            with self.subTest(code=code, text=text):
                result = review(text, code)
                self.assertTrue(result.issues, text)
                self.assertIn("截止时间", result.issues[0].message)
                self.assertIsNone(result.corrected_text)
        self.assertFalse(review("The deadline is November 25 at 9:00 pm.", "en").issues)
        result = review("截止日期：11月26日下午八点。", "zh", task_publish_date="2026-11-26 21:15")
        self.assertIn("20:00", result.issues[0].message)

    def test_weekday_ambiguous_dates_and_combined_dates(self):
        self.assertEqual(review("今天是周五。").corrected_text, "今天是周三。")
        self.assertEqual(review("Today is Thursday.", "en").corrected_text, "Today is Wednesday.")
        for text in ("Today is 10/11.", "Today is February 30.", "Today is Wednesday, November 24.",
                     "今天是11月24日，是我们的节日。", "今天是11月25日星期五。"):
            with self.subTest(text=text):
                result = review(text)
                self.assertTrue(result.issues)
                self.assertIsNone(result.corrected_text)

    def test_year_boundary_and_explicit_year_not_ignored(self):
        task = SimpleNamespace(task_audio_text="今天是十二月三十一日。")
        result = review_task_dates(task, now=datetime(2027, 1, 1, 10))
        self.assertEqual(result.corrected_text, "今天是一月一日。")
        self.assertEqual(review("Today is 2025-11-25.", "en").corrected_text, "Today is 2026-11-25.")
