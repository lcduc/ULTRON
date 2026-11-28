import sys
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from history import History  # noqa: E402


def scored(pid, level="brief", total=6.0, number=None, title=None):
    return {"id": pid, "title": title or f"Title {pid}", "one_liner": f"line {pid}", "level": level,
            "total": total, "number": number, "scores": {"career_fit": 1}, "track": "genai", "why": "w",
            "abstract": "abs", "sources": ["arxiv"]}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = History(Path(self.tmp.name) / "h.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_seen_get_digest_paper(self):
        self.assertFalse(self.h.seen("a"))
        self.h.add(scored("a", number=3), date(2026, 11, 24))
        self.assertTrue(self.h.seen("a"))
        self.assertEqual(self.h.get("a")["title"], "Title a")
        self.assertIsNone(self.h.get("zzz"))
        self.assertEqual(self.h.digest_paper(date(2026, 11, 24), 3), "a")
        self.assertEqual(self.h.digest_paper("2026-11-24", 3), "a")
        self.assertIsNone(self.h.digest_paper("2026-11-24", 4))

    def test_feedback_examples_latest_per_paper(self):
        self.h.add(scored("a"), "2026-11-24")
        self.h.add(scored("b"), "2026-11-24")
        self.h.feedback_add("a", "skip", "reply")
        self.h.feedback_add("b", "deep", "reply")
        self.h.feedback_add("a", "overview", "reply")
        ex = self.h.feedback_examples(10)
        self.assertEqual([(e["title"], e["level"]) for e in ex], [("Title a", "overview"), ("Title b", "deep")])
        self.assertEqual(len(self.h.feedback_examples(1)), 1)

    def test_concepts_unique(self):
        self.h.concepts_add(["Diffusion", " Action chunking ", ""], "a")
        self.h.concepts_add(["Diffusion"], "b")
        self.assertEqual(sorted(self.h.concepts()), ["Action chunking", "Diffusion"])

    def test_drive_and_reports(self):
        self.assertIsNone(self.h.drive_folder("a"))
        self.h.set_drive_folder("a", "F1", "http://x")
        self.assertEqual(self.h.drive_folder("a"), "F1")
        self.assertIsNone(self.h.report("a"))
        self.h.set_report("a", "# R", "chat1")
        self.h.set_report("a", "# R2", "chat1")
        self.assertEqual(self.h.report("a"), {"markdown": "# R2", "chat_id": "chat1"})

    def test_paper_numbers_per_month(self):
        self.assertEqual([self.h.next_paper_number(2026, 11) for _ in range(3)], [1, 2, 3])
        self.assertEqual(self.h.next_paper_number(2026, 12), 1)

    def test_queue(self):
        self.assertIsNone(self.h.queue_next())
        q1 = self.h.queue_add("https://arxiv.org/abs/2611.00001", "chat")
        self.h.queue_add("https://example.com/p.pdf", "http")
        n = self.h.queue_next()
        self.assertEqual((n["id"], n["url"]), (q1, "https://arxiv.org/abs/2611.00001"))
        self.assertEqual(self.h.queue_next()["url"], "https://example.com/p.pdf")
        self.assertIsNone(self.h.queue_next())
        self.h.queue_done(q1, False, "no full text")

    def test_waiting_since(self):
        self.h.add(scored("w1", level="waiting", total=10), "2026-11-24")
        self.h.add(scored("w2", level="waiting", total=12), "2026-11-24")
        self.h.add(scored("old", level="waiting", total=15), "2026-11-10")
        self.h.add(scored("shown", level="brief"), "2026-11-24")
        got = self.h.waiting_since("2026-11-20")
        self.assertEqual([p["id"] for p in got], ["w2", "w1"])
        self.assertEqual(got[0]["digest_date"], "2026-11-24")
        self.assertEqual(got[0]["scores"], {"career_fit": 1})
        self.assertEqual(self.h.waiting_since(date(2026, 11, 25)), [])

    def test_update_paper(self):
        self.h.add(scored("a", level="waiting"), "2026-11-20")
        self.h.update_paper("a", hf_upvotes=33)
        self.assertEqual(self.h.get("a")["hf_upvotes"], 33)
        self.h.update_paper("a", level="brief", digest_date="2026-11-25")
        rec = self.h.get("a")
        self.assertEqual((rec["level"], rec["digest_date"]), ("brief", "2026-11-25"))
        self.assertEqual(self.h.waiting_since("2026-11-01"), [])
        self.h.update_paper("missing", level="skip")      # no error

    def test_expire_waiting(self):
        self.h.add(scored("old", level="waiting"), "2026-11-10")
        self.h.add(scored("new", level="waiting"), "2026-11-24")
        self.assertEqual(self.h.expire_waiting("2026-11-22"), 1)
        self.assertEqual(self.h.get("old")["level"], "skip")
        self.assertEqual(self.h.get("new")["level"], "waiting")
        self.assertTrue(self.h.seen("old"))

    def test_threads(self):
        errs = []

        def work(k):
            try:
                for i in range(20):
                    self.h.add(scored(f"{k}-{i}"), "2026-11-24")
                    self.h.seen(f"{k}-{i}")
            except Exception as e:  # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        self.assertTrue(self.h.seen("3-19"))


if __name__ == "__main__":
    unittest.main()


class QueueRetryTests(unittest.TestCase):
    def test_retry_waits_then_returns(self):
        import tempfile
        from datetime import datetime, timedelta
        from unittest import mock
        import history as hmod
        with tempfile.TemporaryDirectory() as d:
            H = hmod.History(str(Path(d) / "h.db"))
            H.queue_add("https://arxiv.org/abs/2304.13705", "test")
            item = H.queue_next()
            self.assertEqual(item["tries"], 0)
            self.assertEqual(H.queue_retry(item["id"], "arXiv HTTP 429", 15), 1)
            self.assertIsNone(H.queue_next())          # not before 15 minutes
            later = datetime.now() + timedelta(minutes=16)
            with mock.patch.object(hmod, "_now", return_value=later.isoformat(timespec="seconds")):
                again = H.queue_next()
            self.assertEqual((again["id"], again["tries"]), (item["id"], 1))
