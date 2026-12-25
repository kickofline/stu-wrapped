"""Two semesters of invented students: nobody is ever compared across the switch."""
import html
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

import analytics
import app
import state

FALL, SPRING = "2026-07-01", "2027-01-01"
JAN_12, JAN_14 = date(2027, 1, 12), date(2027, 1, 14)


def buy(day, item="Waffle Fries", price=3.0, left=200.0):
    return {"date": f"{day} 12:10PM", "location": "CFA 1", "amount": -price, "grand_total": price,
            "balance_after": left, "items": [{"name": item, "qty": 1, "unit_price": price, "subtotal": price}],
            "clean_items": [{"item": item, "detail": "", "qty": 1, "total": price}]}


def swipe(day):
    return {"date": f"{day} 11:30AM", "location": "Commons PAX 1"}


class SemesterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in [
            (app, "RESULTS_DIR", "results"), (app, "OG_DIR", "og"), (app, "STATS_FILE", "stats.json"),
            (app, "RAW_ITEMS_FILE", "raw_items.json"), (state, "DB_FILE", "state.db"),
            (analytics, "DB_FILE", "analytics.db"), (analytics, "SALT_FILE", "salt")]:
            self._patch(target, name, os.path.join(tmp.name, value))
        self._patch(analytics, "_salt", None)
        self._patch(app, "_stats_cache", {"mtime": object(), "stats": {}})
        self._patch(app, "_today", lambda: JAN_14)
        self.client = app.app.test_client()

    def _patch(self, target, name, value):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def _run(self, student, semester, purchases, swipes, name="Pat Doe"):
        meta = {"startdate": semester, "enddate": "2026-12-17" if semester == FALL else "2027-01-14", "name": name,
                "student_id": student, "balances": {"Resident Flex": 200.0}}
        app._record_run(purchases, swipes, student, meta)
        return app._save_result(purchases, swipes, meta, None)

    def _fall(self, count=4):
        """Heavy users: at least 40 purchases and 20 swipes each."""
        return [self._run(f"1000{n}", FALL, [buy(f"Oct {1 + d % 28}, 2026", "Matcha Latte", 6.0) for d in range(40 + n)],
                          [swipe(f"Nov {1 + d}, 2026") for d in range(20)]) for n in range(count)]

    def _spring(self, count):
        return [self._run(f"2000{n}", SPRING, [buy("Jan 12, 2027")] * (n + 1), [swipe("Jan 13, 2027")])
                for n in range(count)]

    def test_campus_page_only_counts_this_semesters_students(self):
        self._fall()
        self._spring(3)
        with app.app.app_context(), mock.patch.object(app, "render_template", side_effect=lambda *_a, **k: k) as page:
            self.client.get("/campus")
        shown = page.call_args.kwargs
        self.assertEqual(shown["semester_label"], "Spring 2027")
        self.assertEqual((shown["campus"]["visits"], shown["campus"]["caf_swipes"]), (6, 3))
        self.assertEqual([i["name"] for i in shown["campus"]["top_items"]], ["Waffle Fries"])

    def test_percentiles_and_medals_only_rank_against_the_same_semester(self):
        self._fall()
        first = self._spring(1)[0]
        ctx = app._wrapped_context(first)
        self.assertEqual((ctx["campus"], ctx["medals"], ctx["flex_campus"]), ([], [], None))
        third = self._spring(3)[2]
        self.assertEqual(app._wrapped_context(third)["campus"][0]["top"], 33)  # 1 of 3, not 1 of 7

    def test_a_new_semesters_run_does_not_take_the_student_out_of_the_old_rankings(self):
        shares = self._fall(3)
        before = app._wrapped_context(shares[2])["campus"]
        self.assertTrue(before)
        self._run("10000", SPRING, [buy("Jan 12, 2027")], [])
        self.assertEqual(app._wrapped_context(shares[2])["campus"], before)
        self.assertEqual(list(app._semester_students(SPRING)), ["10000"])

    def test_entries_saved_without_a_semester_go_by_when_they_were_saved(self):
        entries = {"10001": {"updated": "2026-12-23T09:00:00"}, "10002": {"updated": "2027-01-12T18:00:00"},
                   "10003": {}, "10004": {"updated": "recently"}, "10005": {"updated": "2027-01-05T09:00:00"},
                   # On a UTC server this is still 11 PM on Jan 11 in Arkansas, before classes begin.
                   "10006": {"updated": "2027-01-12T05:00:00+00:00"}}
        app._save_stats({"students": entries})
        self.assertEqual(sorted(app._semester_students(FALL)), ["10001", "10005", "10006"])
        self.assertEqual(list(app._semester_students(SPRING)), ["10002"])
        self._run("10003", SPRING, [], [swipe("Jan 13, 2027")])
        self.assertEqual({k: v for k, v in app._read_stats()["students"].items() if k != "10003"},
                         {k: v for k, v in entries.items() if k != "10003"})  # the rest are left as they were

    def _page(self, url, **cookies):
        client = app.app.test_client()
        for name, value in cookies.items():
            client.set_cookie(name, value)
        return html.unescape(client.get(url, follow_redirects=True).get_data(as_text=True))

    def test_campus_page_keeps_the_last_semester_up_until_three_students_wrap_the_new_one(self):
        self.assertIn("Unlocks once 3 more students wrap Spring 2027.", self._page("/campus"))
        self._fall()
        self._spring(2)
        page = self._page("/campus")
        self.assertIn('<p class="eyebrow">Fall 2026</p>', page)
        self.assertIn("Spring 2027 takes over once 1 more student wraps it.", page)
        self.assertNotIn("before finals", page)
        self._spring(3)
        page = self._page("/campus")
        self.assertIn('<p class="eyebrow">Spring 2027</p>', page)
        self.assertNotIn("takes over", page)

    def test_friends_are_only_compared_within_a_semester(self):
        fall = self._run("10001", FALL, [buy("Oct 1, 2026")], [], "Jordan Ellis")
        mine = self._run("20001", SPRING, [buy("Jan 12, 2027")], [], "Lily Chen")
        friend = self._run("20002", SPRING, [buy("Jan 12, 2027")], [], "Tessa Ruiz")
        page = self._page(f"/compare/{mine}/{fall}")
        self.assertIn("Lily's is Spring 2027 and Jordan's is Fall 2026.", page)
        self.assertIn("menu match", self._page(f"/compare/{mine}/{friend}"))
        # Neither side's Wrapped offers the comparison, and an old one doesn't promise it.
        self.assertNotIn("/compare/", self._page(f"/wrapped/{fall}", mine=mine))
        self.assertNotIn("compare with Jordan", self._page(f"/wrapped/{fall}"))
        self.assertIn("compare with Tessa", self._page(f"/wrapped/{friend}", mine=fall))
        self.assertIn(f"/compare/{mine}/{friend}", self._page(f"/wrapped/{friend}", mine=mine))
        self.assertNotIn("Jordan shared theirs", self._page(f"/?vs={fall}"))
        self.assertIn("Tessa shared theirs", self._page(f"/?vs={friend}"))
        with mock.patch.object(app, "_is_owner", lambda meta: True):
            self.assertNotIn("See you vs", self._page(f"/wrapped/{mine}", vs=fall))
            self.assertIn("See you vs Tessa", self._page(f"/wrapped/{mine}", vs=friend))

    def test_flex_pace_waits_for_a_week_of_buying(self):
        meta = {"startdate": SPRING, "enddate": "2027-01-12", "balances": {"Resident Flex": 200.0}}
        lunch = [buy("Jan 12, 2027", price=14.0)]
        plan = app._flex_plan(lunch, meta)
        self.assertEqual((plan["pace_per_week"], plan["runs_out"], plan["days_left"]), (None, None, 115))
        self.assertIsNone(app._flex_short(lunch, meta, []))
        week = {**meta, "enddate": "2027-01-18"}
        self.assertEqual(app._flex_plan(lunch, week)["pace_per_week"], 14.0)
        self.assertTrue(app._flex_short(lunch, week, []))

    def test_a_single_visit_reads_as_one(self):
        share = self._run("20001", SPRING, [buy("Jan 12, 2027")], [swipe("Jan 12, 2027")])
        page = self._page(f"/wrapped/{share}")
        self.assertIn("across <b>1</b> visit.", page)
        self.assertIn("time, for lunch.", page)
        self.assertIn("2 campus food visits logged.", page)
        for wrong in ("1 visits", "1 items", "1 orders", "See you next semester"):
            self.assertNotIn(wrong, page)

    def test_a_returning_student_is_offered_the_new_semester(self):
        fall = self._run("10001", FALL, [buy("Oct 1, 2026")], [])
        with mock.patch.object(app, "load_credentials", lambda tag: {"student_id": "10001", "name": "Pat Doe"}):
            page = self._page("/", inbox="abc123", mine=fall)
            self.assertIn("Wrap Spring 2027", page)
            self.assertIn("View my Fall 2026 Wrapped", page)
            spring = self._run("10001", SPRING, [buy("Jan 12, 2027")], [])
            page = self._page("/", inbox="abc123", mine=spring)
            self.assertIn("Update my Wrapped", page)
            self.assertIn("View my Wrapped", page)


if __name__ == "__main__":
    unittest.main()
