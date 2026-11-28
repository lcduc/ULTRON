"""W2 score and select. The model scores papers in batches (JSON); code applies the gates, the nightly caps and
the levels. One final model round ranks the pool when it is bigger than the Overview cap."""

import logging
import re

import engine

log = logging.getLogger("paper-digest")

DIMS = ("career_fit", "expert_expectation", "foundational", "impact", "applicability")
TRACKS = ("genai", "robotics", "other_ai", "mechatronics")
ABSTRACT_CHARS = 1200
ONE_LINER_MAX = 160
SLACK = 40                 # the check allows this much over before it asks again; code then trims
MAX_FEEDBACK = 10

_FINAL_SCHEMA = {
    "type": "object",
    "properties": {"ranking": {"type": "array", "items": {"type": "integer"}}},
    "required": ["ranking"], "additionalProperties": False,
}

_SCHEMA = {
    "type": "object",
    "properties": {"papers": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "index": {"type": "integer"},
            "track": {"type": "string", "enum": list(TRACKS)},
            "one_liner": {"type": "string"},
            "why": {"type": "string"},
            "relevant": {"type": "boolean"},
            **{d: {"type": "integer", "enum": [0, 1, 2, 3]} for d in DIMS},
        },
        "required": ["index", "track", "one_liner", "why", "relevant", *DIMS],
        "additionalProperties": False}}},
    "required": ["papers"], "additionalProperties": False,
}


# ---------------------------------------------------------------- helpers

def _trim(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= n:
        return text
    cut = text[:n - 1].rsplit(" ", 1)[0].rstrip(" ,;:.-")
    return cut + "…"


def first_sentence(text: str, n: int = ONE_LINER_MAX) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    m = re.search(r"(?<=[A-Za-z0-9\)\]])[.!?](?=\s+[A-Z])", text)
    return _trim(text[:m.end()] if m else text, n)


def venue_of(paper: dict, c: dict) -> str | None:
    """Venue from Semantic Scholar, else a configured venue named in the arXiv comment."""
    v = (paper.get("s2") or {}).get("venue")
    if v:
        return v
    for name in c.get("venues") or []:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", paper.get("comment", "")):
            return name
    return None


def _describe(i: int, p: dict, c: dict) -> str:
    s2 = p.get("s2") or {}
    lines = [
        f"[{i}] {p.get('title', '')}",
        f"categories: {', '.join(p.get('categories') or []) or 'unknown'}",
        f"labs: {', '.join(p.get('labs') or []) or 'none'}",
        f"venue: {venue_of(p, c) or 'none'}",
        f"hf_upvotes: {p['hf_upvotes'] if p.get('hf_upvotes') is not None else 'not on Hugging Face'}",
        f"citations: {s2.get('citations', 'unknown')}",
        f"abstract: {_trim(p.get('abstract', ''), ABSTRACT_CHARS) or '(none)'}",
    ]
    return "\n".join(lines)


def _user_message(batch: list[dict], c: dict, examples: list[dict]) -> str:
    parts = [f"Reader profile:\n{(c.get('profile') or '').strip()}"]
    if examples:
        ex = "\n".join(f"- \"{e['title']}\" ({e['one_liner']}) -> reader wanted: {e['level']}" for e in examples)
        parts.append(f"Earlier corrections by the reader:\n{ex}")
    parts.append(f"Score these {len(batch)} papers. Answer with one entry per number 1 to {len(batch)}.")
    parts.append(engine.untrusted("\n\n".join(_describe(i, p, c) for i, p in enumerate(batch, 1))))
    return "\n\n".join(parts)


def _make_check(n: int):
    def check(obj):
        rows = obj.get("papers") if isinstance(obj, dict) else None
        if not isinstance(rows, list):
            raise ValueError("answer must be an object with a 'papers' array")
        seen = [r.get("index") for r in rows]
        if sorted(seen) != list(range(1, n + 1)):
            missing = sorted(set(range(1, n + 1)) - set(seen))
            raise ValueError(f"need exactly one entry for each index 1..{n}; got {seen}; missing {missing}")
        for r in rows:
            for d in DIMS:
                v = r.get(d)
                if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 3:
                    raise ValueError(f"paper {r['index']}: {d} must be an integer 0-3, got {v!r}")
            if not isinstance(r.get("relevant"), bool):
                raise ValueError(f"paper {r['index']}: relevant must be true or false")
            if r.get("track") not in TRACKS:
                raise ValueError(f"paper {r['index']}: track must be one of {', '.join(TRACKS)}")
            for k in ("one_liner", "why"):
                t = (r.get(k) or "").strip()
                if not t:
                    raise ValueError(f"paper {r['index']}: {k} is empty")
                if len(t) > ONE_LINER_MAX + SLACK:
                    raise ValueError(f"paper {r['index']}: {k} is {len(t)} characters; keep it under {ONE_LINER_MAX}")
    return check


def weighted_total(scores: dict, weights: dict) -> float:
    return round(sum(float(weights.get(d, 1.0)) * scores[d] for d in DIMS), 2)


def _fallback(p: dict, c: dict) -> dict:
    out = dict(p)
    topics = p.get("topics") or []
    track = next((t for t in ("robotics", "genai", "mechatronics") if t in topics), "other_ai")
    out.update(scores={d: 0 for d in DIMS}, track=track, relevant=False,
               one_liner=first_sentence(p.get("abstract", "")) or p.get("title", "")[:ONE_LINER_MAX],
               why="Not scored: the model gave no valid answer.", total=0.0, level="skip", fallback=True)
    return out


# ---------------------------------------------------------------- score

def prerank_key(p: dict) -> float:
    """Cheap code-only priority used when more papers pass the prefilter than max_scored allows.
    Favours community votes and watched labs."""
    upvotes = p.get("hf_upvotes") or 0
    topics = p.get("topics") or []
    return (3.0 * ("hf" in (p.get("sources") or [])) + min(upvotes, 50) / 10 + 2.0 * bool(p.get("labs"))
            + 0.5 * len(topics))


def cap(cfg: dict, papers: list[dict]) -> tuple[list[dict], list[dict]]:
    """Splits papers into (to score, left out) by prerank_key, keeping at most max_scored."""
    limit = int(cfg.get("max_scored", 0) or 0)
    if not limit or len(papers) <= limit:
        return papers, []
    ranked = sorted(papers, key=prerank_key, reverse=True)
    return ranked[:limit], ranked[limit:]


def score(run, cfg: dict | None, papers: list[dict], history) -> list[dict]:
    """Score papers in batches. A batch that fails twice gives its papers level 'skip' (counted in the run).
    Papers beyond max_scored (lowest prerank_key) are returned unscored with level 'skip'."""
    c = cfg or engine.cfg()
    papers, left_out = cap(c, papers)
    if left_out:
        run.record("prerank_cap", ok=True, kept=len(papers), left_out=len(left_out))
        log.info("scoring %d papers; %d left out by max_scored", len(papers), len(left_out))
    zero = {k: 0 for k in DIMS}
    capped = [dict(p, scores=dict(zero), track="other_ai", relevant=False, one_liner=(p.get("abstract") or "")[:160],
                   why="", total=0.0, level="skip", capped=True) for p in left_out]
    return _score(run, c, papers, history) + capped


def _score(run, c: dict, papers: list[dict], history) -> list[dict]:
    size = max(1, int(c.get("score_batch", 10)))
    weights = c.get("weights") or {}
    system = engine.prompt("score")
    examples = history.feedback_examples(MAX_FEEDBACK) if history else []
    out: list[dict] = []
    for b, start in enumerate(range(0, len(papers), size), 1):
        batch = papers[start:start + size]
        try:
            obj = engine.llm_json(run, f"score.batch{b}", system, _user_message(batch, c, examples), _SCHEMA,
                                  max_tokens=300 * len(batch) + 500, temperature=0.2, check=_make_check(len(batch)))
        except engine.StepFailed as e:
            log.warning("score batch %d failed (%s); its papers are skipped", b, e)
            out += [_fallback(p, c) for p in batch]
            continue
        by_index = {r["index"]: r for r in obj["papers"]}
        for i, p in enumerate(batch, 1):
            r = by_index[i]
            s = dict(p)
            s["scores"] = {d: int(r[d]) for d in DIMS}
            s["track"] = r["track"]
            s["relevant"] = r["relevant"]
            s["one_liner"] = _trim(r["one_liner"], ONE_LINER_MAX)
            s["why"] = _trim(r["why"], ONE_LINER_MAX)
            s["total"] = weighted_total(s["scores"], weights)
            out.append(s)
    fell_back = sum(1 for p in out if p.get("fallback"))
    if fell_back:
        run.record("score.fallback", ok=False, papers=fell_back)
    return out


# ---------------------------------------------------------------- select

def _eligible_tonight(p: dict, c: dict) -> bool:
    """Signal threshold: enough Hugging Face votes, a watched lab, or a pasted link."""
    return ((p.get("hf_upvotes") or 0) >= int(c.get("min_hf_upvotes", 20)) or bool(p.get("labs"))
            or "queue" in (p.get("sources") or []))


def gate(cfg: dict | None, scored: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Gate 2 and the signal threshold, pure code. Returns (eligible, waiting, skipped); levels 'waiting' and 'skip'
    are set on copies. A paper passes gate 2 when the model says `relevant`, foundational >= min_foundational and
    its track is in `tracks`. Scoring fallbacks and papers cut by max_scored never pass."""
    c = cfg or engine.cfg()
    tracks = set(c.get("tracks") or ["genai"])
    min_found = int(c.get("min_foundational", 2))
    eligible, waiting, skipped = [], [], []
    for p in (dict(x) for x in scored):
        passes = (not p.get("fallback") and not p.get("capped") and p.get("relevant") is True
                  and p["scores"]["foundational"] >= min_found and p["track"] in tracks)
        if not passes:
            p["level"] = "skip"
            skipped.append(p)
        elif _eligible_tonight(p, c):
            eligible.append(p)
        else:
            p["level"] = "waiting"
            waiting.append(p)
    return eligible, waiting, skipped


def _by_total(papers: list[dict]) -> list[dict]:
    return sorted(papers, key=lambda p: (-p["total"], -(p.get("hf_upvotes") or 0)))


def _describe_final(i: int, p: dict) -> str:
    s = p["scores"]
    return "\n".join([
        f"[{i}] {p.get('title', '')}",
        f"one_liner: {p.get('one_liner', '')}",
        f"why: {p.get('why', '')}",
        f"hf_upvotes: {p['hf_upvotes'] if p.get('hf_upvotes') is not None else 'not on Hugging Face'}",
        f"labs: {', '.join(p.get('labs') or []) or 'none'}",
        f"scores: fit {s['career_fit']}, expert {s['expert_expectation']}, foundational {s['foundational']}, "
        f"impact {s['impact']}, apply {s['applicability']} (weighted total {p['total']})",
    ])


def _final_check(n: int, limit: int):
    def check(obj):
        r = obj.get("ranking") if isinstance(obj, dict) else None
        if not isinstance(r, list) or any(not isinstance(i, int) or isinstance(i, bool) for i in r):
            raise ValueError("answer must be an object with a 'ranking' array of paper numbers")
        if len(set(r)) != len(r):
            raise ValueError("a paper number appears twice in the ranking")
        if any(not 1 <= i <= n for i in r):
            raise ValueError(f"paper numbers must be between 1 and {n}; got {r}")
        if len(r) > limit:
            raise ValueError(f"include at most {limit} papers; you gave {len(r)}")
    return check


def final_round(run, c: dict, pool: list[dict]) -> list[dict]:
    """One model call: rank the papers worth reading today, best first, at most max_overviews + max_one_liners.
    Papers the model leaves out are not shown. If the call fails: the best by weighted total (ties: votes)."""
    limit = int(c.get("max_overviews", 3)) + int(c.get("max_one_liners", 3))
    n = len(pool)
    ask = (f"This reader reads a few papers a day. Rank the papers worth reading today, best first; include at most "
           f"{limit}; including fewer is fine; a paper not worth the reader's time must be left out. "
           f"Answer with the paper numbers (1 to {n}) in `ranking`.")
    user = "\n\n".join([f"Reader profile:\n{(c.get('profile') or '').strip()}", ask,
                         engine.untrusted("\n\n".join(_describe_final(i, p) for i, p in enumerate(pool, 1)))])
    try:
        obj = engine.llm_json(run, "final", engine.prompt("final"), user, _FINAL_SCHEMA, max_tokens=300,
                              temperature=0.2, check=_final_check(n, limit))
        return [pool[i - 1] for i in obj["ranking"]]
    except engine.StepFailed as e:
        log.warning("final round failed (%s); ordering by weighted total", e)
        run.record("final.fallback", ok=False, error=str(e)[:200])
        return _by_total(pool)[:limit]


def select(run, cfg: dict | None, scored: list[dict], promoted: list[dict] = ()) -> list[dict]:
    """Levels and numbers. `promoted` = waiting papers that now have enough votes (already scored).
    Gate 2 and the threshold (see gate), then at most max_overviews Overviews and max_one_liners Briefs: the whole
    pool when it is small, else the final round decides. Returns shown papers first in number order (overview,
    brief), then 'waiting', then 'skip'."""
    c = cfg or engine.cfg()
    n_over, n_brief = int(c.get("max_overviews", 3)), int(c.get("max_one_liners", 3))
    eligible, waiting, skipped = gate(c, scored)
    pool = eligible + [dict(p) for p in promoted]
    ranked = _by_total(pool) if len(pool) <= n_over else final_round(run, c, pool)
    over, brief = ranked[:n_over], ranked[n_over:n_over + n_brief]
    for p in over:
        p["level"] = "overview"
    for p in brief:
        p["level"] = "brief"
    left = [p for p in pool if not any(p is q for q in over + brief)]
    for p in left:
        p["level"] = "skip"
    shown = over + brief
    for n, p in enumerate(shown, 1):
        p["number"] = n
    return shown + waiting + skipped + left
