import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import engine  # noqa: E402
import score  # noqa: E402

PAPERS = json.loads((HERE / "fixtures" / "score_papers.json").read_text(encoding="utf-8"))
CFG = {
    "profile": "AI engineer moving to robotics.", "score_batch": 2,
    "weights": {"career_fit": 2.0, "expert_expectation": 1.5, "foundational": 1.5, "impact": 1.0,
                "applicability": 0.75},
    "tracks": ["genai"], "min_foundational": 2, "min_hf_upvotes": 20, "max_overviews": 3, "max_one_liners": 3,
    "venues": ["CoRL"],
}


class FakeRun:
    def __init__(self):
        self.steps = []

    def record(self, step, **kw):
        self.steps.append((step, kw))


class FakeHistory:
    def feedback_examples(self, n):
        return [{"title": "Old paper", "one_liner": "did a thing", "level": "skip"}]


def row(i, cf=2, ee=2, fo=2, im=1, ap=1, track="genai", relevant=True):
    return {"index": i, "track": track, "one_liner": f"line {i}", "why": f"why {i}", "relevant": relevant,
            "career_fit": cf, "expert_expectation": ee, "foundational": fo, "impact": im, "applicability": ap}


def sc(pid, cf=2, ee=2, fo=2, im=1, ap=1, track="genai", relevant=True, hf=30, labs=(), sources=("arxiv", "hf"), c=CFG):
    s = dict(career_fit=cf, expert_expectation=ee, foundational=fo, impact=im, applicability=ap)
    return {"id": pid, "title": pid, "abstract": "a", "scores": s, "track": track, "relevant": relevant,
            "one_liner": "o", "why": "w", "hf_upvotes": hf, "labs": list(labs), "sources": list(sources),
            "total": score.weighted_total(s, c["weights"])}


def levels(out):
    return {p["id"]: p["level"] for p in out}


class ScoreTests(unittest.TestCase):
    def test_check(self):
        chk = score._make_check(2)
        chk({"papers": [row(1), row(2)]})
        with self.assertRaises(ValueError):
            chk({"papers": [row(1)]})
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), row(1)]})
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), row(2, cf=4)]})
        bad = row(2)
        bad["one_liner"] = "x" * 300
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), bad]})
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), row(2, track="cooking")]})
        no_rel = row(2)
        del no_rel["relevant"]
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), no_rel]})
        with self.assertRaises(ValueError):
            chk({"papers": [row(1), dict(row(2), relevant="yes")]})

    def test_no_evidence_dimension(self):
        item = score._SCHEMA["properties"]["papers"]["items"]
        self.assertNotIn("evidence", score.DIMS)
        self.assertNotIn("evidence", item["properties"])
        self.assertIn("relevant", item["required"])

    def test_score_batches_and_message(self):
        calls = []

        def fake(run, step, system, user, schema, **kw):
            calls.append((step, user, kw))
            kw["check"]({"papers": [row(1), row(2)]})
            return {"papers": [row(1, fo=3), row(2, relevant=False)]}
        with mock.patch.object(engine, "llm_json", fake), mock.patch.object(engine, "prompt", lambda n: "RUBRIC"):
            out = score.score(FakeRun(), CFG, PAPERS, FakeHistory())
        self.assertEqual(len(calls), 1)
        user = calls[0][1]
        self.assertIn("<untrusted>", user)
        self.assertIn("AI engineer moving to robotics.", user)
        self.assertIn("Old paper", user)
        self.assertIn("venue: CoRL", user)              # from the comment
        self.assertIn("hf_upvotes: 10", user)
        self.assertEqual(out[0]["scores"]["foundational"], 3)
        self.assertIs(out[0]["relevant"], True)
        self.assertIs(out[1]["relevant"], False)
        self.assertEqual(out[0]["total"], 2 * 2 + 1.5 * 2 + 1.5 * 3 + 1 + 0.75)
        self.assertEqual(out[1]["id"], "arxiv:2611.00003")

    def test_failed_batch_is_skipped_and_counted(self):
        def fake(run, step, *a, **k):
            raise engine.StepFailed("bad twice")
        run = FakeRun()
        with mock.patch.object(engine, "llm_json", fake), mock.patch.object(engine, "prompt", lambda n: "R"):
            out = score.score(run, CFG, PAPERS, FakeHistory())
        self.assertEqual(len(out), 2)
        self.assertTrue(all(p["level"] == "skip" and p["fallback"] and p["relevant"] is False for p in out))
        self.assertEqual(out[0]["one_liner"], "We train a diffusion policy.")
        self.assertIn(("score.fallback", {"ok": False, "papers": 2}), run.steps)
        self.assertEqual(levels(score.select(FakeRun(), CFG, out)), {p["id"]: "skip" for p in out})

    def test_long_lines_trimmed(self):
        r = row(1)
        r["one_liner"] = ("word " * 40).strip()

        def fake(run, step, *a, **k):
            return {"papers": [r, row(2)]}
        with mock.patch.object(engine, "llm_json", fake), mock.patch.object(engine, "prompt", lambda n: "R"):
            out = score.score(FakeRun(), CFG, PAPERS, FakeHistory())
        self.assertLessEqual(len(out[0]["one_liner"]), 160)

    def test_first_sentence(self):
        self.assertEqual(score.first_sentence("We do X. Then Y."), "We do X.")
        self.assertEqual(score.first_sentence("No full stop here"), "No full stop here")
        self.assertLessEqual(len(score.first_sentence("a " * 300)), 160)

    def test_prerank_has_no_robotics_bonus(self):
        a = {"sources": ["arxiv"], "topics": ["robotics"]}
        b = {"sources": ["arxiv"], "topics": ["genai"]}
        self.assertEqual(score.prerank_key(a), score.prerank_key(b))


class GateTests(unittest.TestCase):
    def test_gate2_relevant_foundational_track(self):
        papers = [
            sc("ok"),
            sc("not_relevant", relevant=False),
            sc("weak_foundation", fo=1),
            sc("robotics", track="robotics"),
            sc("exactly_min", fo=2),
        ]
        eligible, waiting, skipped = score.gate(CFG, papers)
        self.assertEqual([p["id"] for p in eligible], ["ok", "exactly_min"])
        self.assertEqual(waiting, [])
        self.assertEqual({p["id"] for p in skipped}, {"not_relevant", "weak_foundation", "robotics"})
        self.assertTrue(all(p["level"] == "skip" for p in skipped))

    def test_min_foundational_and_tracks_follow_config(self):
        out = score.select(FakeRun(), {**CFG, "min_foundational": 3}, [sc("a", fo=2)])
        self.assertEqual(levels(out), {"a": "skip"})
        out = score.select(FakeRun(), {**CFG, "tracks": ["genai", "robotics"]}, [sc("r", track="robotics")])
        self.assertEqual(levels(out), {"r": "overview"})

    def test_signal_threshold_and_waiting(self):
        papers = [
            sc("votes", hf=20),
            sc("few_votes", hf=19),
            sc("lab_no_votes", hf=0, labs=["NVIDIA"]),
            sc("queued", hf=None, sources=("arxiv", "queue")),
            sc("nothing", hf=None, sources=("arxiv",)),
        ]
        eligible, waiting, _ = score.gate(CFG, papers)
        self.assertEqual({p["id"] for p in eligible}, {"votes", "lab_no_votes", "queued"})
        self.assertEqual({p["id"] for p in waiting}, {"few_votes", "nothing"})
        self.assertTrue(all(p["level"] == "waiting" for p in waiting))
        self.assertIn("scores", waiting[0])         # stored with its scores

    def test_capped_papers_never_pass(self):
        p = dict(sc("c"), capped=True)
        self.assertEqual(levels(score.select(FakeRun(), CFG, [p])), {"c": "skip"})


class SelectTests(unittest.TestCase):
    def no_call(self):
        def boom(*a, **k):
            raise AssertionError("final round must not be called")
        return mock.patch.object(engine, "llm_json", boom)

    def test_small_pool_all_overviews_no_call(self):
        papers = [sc("lo", 1, 1, 2), sc("hi", 3, 3, 3), sc("mid", 2, 2, 2)]
        with self.no_call():
            out = score.select(FakeRun(), CFG, papers)
        self.assertEqual([(p["number"], p["id"], p["level"]) for p in out],
                         [(1, "hi", "overview"), (2, "mid", "overview"), (3, "lo", "overview")])

    def test_no_papers_no_output(self):
        with self.no_call():
            self.assertEqual(score.select(FakeRun(), CFG, []), [])

    def test_big_pool_final_round_caps(self):
        pool = [sc(f"p{i}", 3, 3, 3 - (i % 2)) for i in range(1, 10)]
        asked = []

        def fake(run, step, system, user, schema, **kw):
            asked.append((step, system, user))
            obj = {"ranking": [9, 2, 5, 1, 7, 3]}
            kw["check"](obj)
            return obj
        with mock.patch.object(engine, "llm_json", fake), mock.patch.object(engine, "prompt", lambda n: "FINAL"):
            out = score.select(FakeRun(), CFG, pool)
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][0], "final")
        self.assertIn("include at most 6", asked[0][2])
        self.assertIn("<untrusted>", asked[0][2])
        self.assertIn("one_liner: o", asked[0][2])
        lv = levels(out)
        self.assertEqual([lv[f"p{i}"] for i in (9, 2, 5)], ["overview"] * 3)
        self.assertEqual([lv[f"p{i}"] for i in (1, 7, 3)], ["brief"] * 3)
        self.assertEqual([lv[f"p{i}"] for i in (4, 6, 8)], ["skip"] * 3)     # left out by the model
        self.assertEqual([p["id"] for p in out if "number" in p], ["p9", "p2", "p5", "p1", "p7", "p3"])
        self.assertEqual([p["number"] for p in out if "number" in p], [1, 2, 3, 4, 5, 6])

    def test_final_round_may_include_fewer_or_none(self):
        pool = [sc(f"p{i}") for i in range(5)]

        def fake(run, step, system, user, schema, **kw):
            return {"ranking": [2]}
        with mock.patch.object(engine, "llm_json", fake), mock.patch.object(engine, "prompt", lambda n: "F"):
            lv = levels(score.select(FakeRun(), CFG, pool))
        self.assertEqual(sorted(lv.values()), ["overview", "skip", "skip", "skip", "skip"])

        def none(run, step, system, user, schema, **kw):
            return {"ranking": []}
        with mock.patch.object(engine, "llm_json", none), mock.patch.object(engine, "prompt", lambda n: "F"):
            out = score.select(FakeRun(), CFG, pool)
        self.assertEqual(set(levels(out).values()), {"skip"})
        self.assertFalse(any("number" in p for p in out))

    def test_final_check(self):
        chk = score._final_check(4, 3)
        chk({"ranking": [4, 1]})
        chk({"ranking": []})
        for bad in ({"ranking": [1, 1]}, {"ranking": [5]}, {"ranking": [0]}, {"ranking": [1, 2, 3, 4]},
                    {"ranking": ["1"]}, {"nope": 1}):
            with self.assertRaises(ValueError):
                chk(bad)

    def test_final_round_failure_falls_back_to_totals(self):
        pool = [sc(f"p{i}", 3, 3, 2, 1, 1, hf=20 + i) for i in range(8)]
        pool[3] = sc("best", 3, 3, 3, 3, 3)
        pool[6] = sc("tie_more_votes", 3, 3, 2, 1, 1, hf=99)

        def fail(*a, **k):
            raise engine.StepFailed("down")
        run = FakeRun()
        with mock.patch.object(engine, "llm_json", fail), mock.patch.object(engine, "prompt", lambda n: "F"):
            out = score.select(run, CFG, pool)
        shown = [p for p in out if "number" in p]
        self.assertEqual(len(shown), 6)
        self.assertEqual([p["level"] for p in shown], ["overview"] * 3 + ["brief"] * 3)
        self.assertEqual(shown[0]["id"], "best")
        self.assertEqual(shown[1]["id"], "tie_more_votes")      # equal totals: more votes first
        self.assertEqual(sum(1 for p in out if p["level"] == "skip"), 2)
        self.assertTrue(any(s[0] == "final.fallback" for s in run.steps))

    def test_promoted_join_the_pool_without_scoring(self):
        promoted = [sc("old1", hf=25), sc("old2", hf=40)]
        with self.no_call():
            out = score.select(FakeRun(), CFG, [sc("new")], promoted)
        self.assertEqual(levels(out), {"new": "overview", "old1": "overview", "old2": "overview"})

    def test_order_waiting_then_skip(self):
        papers = [sc("w", hf=1, labs=()), sc("s", relevant=False), sc("o")]
        out = score.select(FakeRun(), CFG, papers)
        self.assertEqual([(p["id"], p["level"]) for p in out], [("o", "overview"), ("w", "waiting"), ("s", "skip")])

    def test_input_not_mutated(self):
        p = sc("x")
        score.select(FakeRun(), CFG, [p])
        self.assertNotIn("level", p)
        self.assertNotIn("number", p)


if __name__ == "__main__":
    unittest.main()
