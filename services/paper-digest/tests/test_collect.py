import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import collect  # noqa: E402
from history import History  # noqa: E402

FX = HERE / "fixtures"
ARXIV_XML = (FX / "collect_arxiv.xml").read_text(encoding="utf-8")
HF = json.loads((FX / "collect_hf.json").read_text(encoding="utf-8"))
S2 = json.loads((FX / "collect_s2.json").read_text(encoding="utf-8"))
EMPTY_FEED = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'

CFG = {
    "arxiv_categories": ["cs.RO", "cs.LG"], "arxiv_max_results": 400, "hf_daily_papers": True,
    "semantic_scholar": True, "labs": ["Physical Intelligence", "NVIDIA", "Meta"], "venues": ["CoRL", "ICRA"],
    "topics": {"genai": {"keywords": ["language model", "RAG", "rerank", "tool use"]},
               "robotics": {"keywords": ["robot", "diffusion policy", "manipulation"]}},
}


class Resp:
    def __init__(self, text="", js=None, status=200):
        self.text, self._js, self.status_code = text, js, status

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise collect.requests.HTTPError(f"HTTP {self.status_code}")


class FakeRun:
    def __init__(self):
        self.steps = []

    def record(self, step, **kw):
        self.steps.append((step, kw))


def fake_get(arxiv_text=ARXIV_XML, hf=HF, arxiv_status=200, hf_status=200):
    def get(url, params=None, **kw):
        if url == collect.ARXIV_API:
            return Resp(text=arxiv_text, status=arxiv_status)
        if url == collect.HF_API:
            return Resp(js=hf, status=hf_status)
        raise AssertionError(url)
    return get


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = History(Path(self.tmp.name) / "h.db")
        for p in (mock.patch.object(collect, "ARXIV_GAP", 0), mock.patch.object(collect.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_collect(self, get=None, post=None, cfg=None):
        get = get or fake_get()
        post = post or (lambda *a, **k: Resp(js=S2))
        self.run = FakeRun()
        with mock.patch.object(collect.requests, "get", get), mock.patch.object(collect.requests, "post", post):
            return collect.collect(self.run, cfg or CFG, self.hist, date(2026, 11, 24))

    def test_parse_feed(self):
        p = collect.parse_arxiv_feed(ARXIV_XML)[0]
        self.assertEqual(p["id"], "arxiv:2611.00001")
        self.assertEqual(p["title"], "Diffusion Policy for Humanoid Manipulation")
        self.assertEqual(p["categories"], ["cs.RO", "cs.LG"])
        self.assertEqual(p["authors"], ["Ada Lovelace", "Alan Turing"])
        self.assertEqual(p["published"], "2026-11-23")
        self.assertEqual(p["pdf_url"], "https://arxiv.org/pdf/2611.00001v2")
        self.assertEqual(p["html_url"], "https://arxiv.org/html/2611.00001")
        self.assertEqual(p["comment"], "Accepted to CoRL 2026")
        self.assertEqual(p["affiliations"], ["Physical Intelligence"])
        self.assertEqual(collect.parse_arxiv_feed(ARXIV_XML)[1]["affiliations"], [])

    def test_window_merge_prefilter_and_labs(self):
        papers, notes = self.run_collect()
        ids = {p["id"]: p for p in papers}
        self.assertEqual(notes, [])
        self.assertNotIn("arxiv:2611.00004", ids)            # outside the window
        self.assertNotIn("arxiv:2611.00002", ids)            # meta-learning on graphs: no keyword
        self.assertIn("arxiv:2611.00005", ids)               # HF papers always pass
        self.assertEqual(ids["arxiv:2611.00003"]["sources"], ["arxiv", "hf"])
        self.assertEqual(ids["arxiv:2611.00003"]["hf_upvotes"], 41)
        self.assertEqual(ids["arxiv:2611.00003"]["labs"], ["NVIDIA"])   # via the HF organisation
        self.assertEqual(ids["arxiv:2611.00001"]["labs"], ["Physical Intelligence"])
        self.assertEqual(ids["arxiv:2611.00001"]["topics"], ["robotics"])
        self.assertEqual(ids["arxiv:2611.00003"]["topics"], ["genai"])
        self.assertEqual(ids["arxiv:2611.00001"]["s2"]["max_author_hindex"], 55)
        self.assertEqual([r["title"] for r in ids["arxiv:2611.00001"]["s2"]["references"]], ["Diffusion Policy", "ACT"])
        self.assertNotIn("_org", ids["arxiv:2611.00003"])

    def test_seen_dropped(self):
        self.hist.add({"id": "arxiv:2611.00001", "title": "x", "level": "skip"}, "2026-11-23")
        papers, _ = self.run_collect()
        self.assertNotIn("arxiv:2611.00001", {p["id"] for p in papers})

    def test_arxiv_failure_is_a_note(self):
        papers, notes = self.run_collect(get=fake_get(arxiv_status=500))
        self.assertIn("arXiv unavailable", notes)
        self.assertEqual({p["id"] for p in papers}, {"arxiv:2611.00003", "arxiv:2611.00005"})

    def test_hf_failure_is_a_note(self):
        papers, notes = self.run_collect(get=fake_get(hf_status=503))
        self.assertIn("Hugging Face Daily Papers unavailable", notes)
        self.assertEqual({p["id"] for p in papers}, {"arxiv:2611.00001"})   # 00003 has no outside signal now

    def test_gate1_drops_papers_without_outside_signal(self):
        papers, _ = self.run_collect(get=fake_get(hf=[]))
        ids = {p["id"] for p in papers}
        self.assertEqual(ids, {"arxiv:2611.00001"})          # lab from the affiliation; 00003 has nothing
        gate = [kw for step, kw in self.run.steps if step == "collect.gate1"][0]
        self.assertEqual((gate["before"], gate["after"]), (2, 1))
        self.assertFalse(self.hist.seen("arxiv:2611.00003"))   # not recorded: it can come back via Hugging Face later

    def test_gate1_keeps_hf_lab_and_queue(self):
        has = collect.has_outside_signal
        self.assertTrue(has({"sources": ["arxiv", "hf"], "labs": []}))
        self.assertTrue(has({"sources": ["arxiv"], "labs": ["NVIDIA"]}))
        self.assertTrue(has({"sources": ["arxiv", "queue"], "labs": []}))
        self.assertFalse(has({"sources": ["arxiv"], "labs": []}))

    def test_gate1_paper_returns_when_hf_lists_it(self):
        papers, _ = self.run_collect(get=fake_get(hf=[]))
        self.assertNotIn("arxiv:2611.00003", {p["id"] for p in papers})
        papers, _ = self.run_collect()
        self.assertIn("arxiv:2611.00003", {p["id"] for p in papers})

    def test_s2_429_skipped(self):
        papers, notes = self.run_collect(post=lambda *a, **k: Resp(status=429))
        self.assertTrue(papers)
        self.assertTrue(all(p["s2"] is None for p in papers))
        self.assertTrue(any("Semantic Scholar" in n for n in notes))

    def test_s2_all_unknown_is_not_an_error(self):
        papers, notes = self.run_collect(
            post=lambda *a, **k: Resp(text='{"error":"No valid paper ids given"}', status=400))
        self.assertTrue(papers)
        self.assertEqual(notes, [])

    def test_s2_exception_skipped(self):
        def boom(*a, **k):
            raise collect.requests.ConnectionError("down")
        papers, notes = self.run_collect(post=boom)
        self.assertTrue(papers)
        self.assertTrue(any("Semantic Scholar" in n for n in notes))

    def test_no_listing_gives_only_hf_papers(self):
        papers, notes = self.run_collect(get=fake_get(arxiv_text=EMPTY_FEED))
        self.assertEqual({p["id"] for p in papers}, {"arxiv:2611.00003", "arxiv:2611.00005"})
        self.assertFalse(any("runner-up" in n for n in notes))

    def test_disabled_topic_is_not_matched(self):
        cfg = {**CFG, "topics": {"genai": CFG["topics"]["genai"],
                                 "robotics": {**CFG["topics"]["robotics"], "enabled": False}}}
        self.assertEqual(list(collect.topic_matchers(cfg)), ["genai"])
        self.assertEqual(list(collect.topic_matchers(CFG)), ["genai", "robotics"])
        papers, _ = self.run_collect(cfg=cfg)
        by_id = {p["id"]: p for p in papers}
        self.assertNotIn("arxiv:2611.00001", by_id)    # robotics keywords are off: the prefilter drops it
        self.assertEqual(by_id["arxiv:2611.00003"]["topics"], ["genai"])

    def test_keyword_matching_is_wordish(self):
        m = collect.topic_matchers(CFG)

        def hit(t):
            return collect.topic_hits({"title": t, "abstract": ""}, m)
        self.assertEqual(hit("ROBOTS that learn"), ["robotics"])
        self.assertEqual(hit("Tool-use agents"), ["genai"])
        self.assertEqual(hit("tool   use"), ["genai"])
        self.assertEqual(hit("A language-model approach"), ["genai"])
        self.assertEqual(hit("Robotics survey"), [])          # 'robot' must not match inside a longer word
        self.assertEqual(hit("pottery"), [])

    def test_labs_case_sensitive_and_model_names(self):
        labs = ["Meta", "Qwen", "Stanford"]

        def f(text):
            return collect.match_labs({"abstract": "", "comment": text, "authors": []}, labs)
        self.assertEqual(f("meta-learning is neat"), [])
        self.assertEqual(f("We fine-tune Qwen3-VL"), [])
        self.assertEqual(f("From Stanford and Meta AI"), ["Meta", "Stanford"])

    def test_labs_need_affiliation_evidence(self):
        labs = ["Meta", "Qwen", "OpenAI", "NVIDIA"]

        def f(**kw):
            return collect.match_labs({"abstract": "", "comment": "", "authors": [], "affiliations": [], **kw}, labs)
        self.assertEqual(f(abstract="We fine-tune Qwen on our data."), [])
        self.assertEqual(f(abstract="Unlike OpenAI's o1, our model is open. Meta and NVIDIA did X."), [])
        self.assertEqual(f(authors=["Jane Meta", "OpenAI Fan"]), [])
        self.assertEqual(f(affiliations=["NVIDIA Research", "University of Oslo"]), ["NVIDIA"])
        self.assertEqual(f(comment="Work done at Meta"), ["Meta"])
        self.assertEqual(f(_org="Qwen Alibaba"), ["Qwen"])
        self.assertEqual(f(affiliations=["Qwen3 team"]), [])

    def test_mentioning_a_lab_in_the_abstract_is_not_a_lab(self):
        feed = ARXIV_XML.replace("Work done at Physical Intelligence.", "We fine-tune Qwen and beat OpenAI.")
        feed = feed.replace("<arxiv:affiliation>Physical Intelligence</arxiv:affiliation>", "")
        papers, _ = self.run_collect(get=fake_get(arxiv_text=feed))
        self.assertNotIn("arxiv:2611.00001", {p["id"] for p in papers})   # no lab, not on HF: dropped by gate 1

    def test_hf_only_paper_gets_affiliations_from_arxiv(self):
        one = ARXIV_XML.replace("2611.00002", "2611.00005").replace(
            "<name>Grace Hopper</name>", "<name>Grace Hopper</name><arxiv:affiliation>NVIDIA</arxiv:affiliation>")
        papers, _ = self.run_collect(get=fake_get(arxiv_text=one))
        ids = {p["id"]: p for p in papers}
        self.assertEqual(ids["arxiv:2611.00005"]["labs"], ["NVIDIA"])

    def test_paper_from_url_arxiv(self):
        one = ARXIV_XML.replace("2611.00002", "2611.00001")
        with mock.patch.object(collect.requests, "get", fake_get(arxiv_text=one)), \
                mock.patch.object(collect.requests, "post", lambda *a, **k: Resp(js=S2[:1])):
            p = collect.paper_from_url("https://arxiv.org/pdf/2611.00001v3.pdf", CFG)
        self.assertEqual(p["id"], "arxiv:2611.00001")
        self.assertEqual(p["sources"], ["arxiv", "queue"])
        self.assertEqual(p["s2"]["citations"], 12)

    def test_paper_from_url_not_on_arxiv(self):
        with mock.patch.object(collect.requests, "get", fake_get(arxiv_text=EMPTY_FEED)):
            with self.assertRaises(ValueError):
                collect.paper_from_url("https://arxiv.org/abs/2611.77777", CFG)

    def test_paper_from_url_other(self):
        p = collect.paper_from_url("https://example.com/papers/My-Great_Paper.pdf", CFG)
        self.assertTrue(p["id"].startswith("url:") and len(p["id"]) == 4 + 12)
        self.assertEqual(p["pdf_url"], "https://example.com/papers/My-Great_Paper.pdf")
        self.assertEqual(p["sources"], ["queue"])
        self.assertEqual(p["title"], "My Great Paper")
        self.assertIsNone(p["arxiv_id"])

    def test_arxiv_url_regex(self):
        for u, want in [("https://arxiv.org/abs/2611.12345v2", "2611.12345"), ("http://arxiv.org/html/2611.1234", "2611.1234"),
                        ("https://arxiv.org/pdf/cs/0112017", "cs/0112017")]:
            self.assertEqual(collect.ARXIV_URL_RE.search(u).group(1), want)


class WaitingTests(unittest.TestCase):
    TODAY = date(2026, 11, 25)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = History(Path(self.tmp.name) / "h.db")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"min_hf_upvotes": 20, "wait_nights": 3}

    def add(self, pid, night, votes=5, level="waiting"):
        aid = pid.split(":")[1]
        self.hist.add({"id": pid, "arxiv_id": aid, "title": f"T {pid}", "level": level, "total": 10.0,
                       "hf_upvotes": votes, "scores": {"foundational": 2}, "track": "genai", "relevant": True,
                       "one_liner": "o", "why": "w", "number": None}, night)

    def hf(self, votes_by_id, fail=()):
        def get(url, **kw):
            aid = url.rsplit("/", 1)[1]
            if aid in fail:
                raise collect.requests.ConnectionError("down")
            return Resp(js={"title": "T", "summary": "s", "upvotes": votes_by_id[aid]})
        return mock.patch.object(collect.requests, "get", get)

    def recheck(self, votes, fail=(), write=True):
        run = FakeRun()
        with self.hf(votes, fail):
            out = collect.recheck_waiting(run, self.cfg, self.hist, self.TODAY, write=write)
        return out, run

    def test_promotion_keeps_stored_scores(self):
        self.add("arxiv:2611.00001", "2026-11-24", votes=5)
        (promoted, waiting), run = self.recheck({"2611.00001": 25})
        self.assertEqual([p["id"] for p in promoted], ["arxiv:2611.00001"])
        self.assertEqual(waiting, [])
        p = promoted[0]
        self.assertEqual(p["scores"], {"foundational": 2})
        self.assertEqual(p["hf_upvotes"], 25)
        for k in ("level", "number", "digest_date"):
            self.assertNotIn(k, p)
        step = [kw for s, kw in run.steps if s == "collect.waiting"][0]
        self.assertEqual((step["checked"], step["promoted"], step["expired"]), (1, 1, 0))

    def test_still_waiting_updates_votes(self):
        self.add("arxiv:2611.00001", "2026-11-24", votes=5)
        (promoted, waiting), _ = self.recheck({"2611.00001": 12})
        self.assertEqual(promoted, [])
        self.assertEqual(len(waiting), 1)
        self.assertEqual(self.hist.get("arxiv:2611.00001")["hf_upvotes"], 12)
        self.assertEqual(self.hist.waiting_since("2026-11-22")[0]["id"], "arxiv:2611.00001")

    def test_expiry_after_wait_nights(self):
        self.add("arxiv:2611.00001", "2026-11-22")      # exactly 3 nights ago: still inside the window
        self.add("arxiv:2611.00002", "2026-11-21")      # 4 nights ago: past it
        (promoted, waiting), run = self.recheck({"2611.00001": 3, "2611.00002": 99})
        self.assertEqual(promoted, [])                  # the expired one is not even considered
        self.assertEqual([p["id"] for p in waiting], ["arxiv:2611.00001"])
        self.assertEqual(self.hist.get("arxiv:2611.00002")["level"], "skip")
        self.assertEqual(self.hist.get("arxiv:2611.00001")["level"], "waiting")
        self.assertEqual([kw for s, kw in run.steps if s == "collect.waiting"][0]["expired"], 1)
        self.assertTrue(self.hist.seen("arxiv:2611.00002"))   # never re-collected as new

    def test_network_failure_keeps_waiting(self):
        self.add("arxiv:2611.00001", "2026-11-24")
        (promoted, waiting), _ = self.recheck({}, fail={"2611.00001"})
        self.assertEqual(promoted, [])
        self.assertEqual(len(waiting), 1)
        self.assertEqual(self.hist.get("arxiv:2611.00001")["level"], "waiting")
        with mock.patch.object(collect.requests, "get", lambda *a, **k: Resp(status=503)):
            promoted, waiting = collect.recheck_waiting(FakeRun(), self.cfg, self.hist, self.TODAY)
        self.assertEqual((promoted, len(waiting)), ([], 1))

    def test_dry_run_writes_nothing(self):
        self.add("arxiv:2611.00002", "2026-11-21")
        self.recheck({}, write=False)
        self.assertEqual(self.hist.get("arxiv:2611.00002")["level"], "waiting")

    def test_other_levels_ignored(self):
        self.add("arxiv:2611.00001", "2026-11-24", level="skip")
        (promoted, waiting), _ = self.recheck({"2611.00001": 99})
        self.assertEqual((promoted, waiting), ([], []))


if __name__ == "__main__":
    unittest.main()
