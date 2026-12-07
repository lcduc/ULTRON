"""New Testament reading plan: one push a day (22:30) with the next unread reading.

Order: Mark, Matthew, Luke, John, Acts, then Romans to Revelation. Each reading is up to
bible.chapters_per_day consecutive chapters of ONE book (a book's last single chapter is added to the
reading before it, so a reading can have one more). The plan is a bookmark, not a calendar: the push
always shows the next unread reading, so a missed day repeats it. The bookmark moves only when you tap
"Done" on the push: the button POSTs to the voice server's /bible/done (see voice.py), with the reading's
index so a second tap cannot skip a reading. After the last reading one "finished" push goes out and the
plan stops (bible.restart: true starts again from Mark).

State file (fail closed: if it cannot be read or written nothing is sent and nothing moves):
{"index": n, "pushed": "YYYY-MM-DD", "finished_sent": bool}.
The text of the chapters comes from bible-api.com, one chapter per request (it refuses more).
The helpers of briefing.py (push, chat) are passed in as `B` to avoid a circular import.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import requests

import catholic

log = logging.getLogger("bible")

STATE_PATH = Path(os.environ.get("BIBLE_STATE", "/app/state/bible.json"))
API = "https://bible-api.com/{}"
DEFAULTS = {
    "enabled": False, "time": "22:30", "until": "23:59", "chapters_per_day": 3, "translation": "dra",
    "snooze_minutes": 60, "restart": False, "minutes_per_chapter": 4, "retry_minutes": 10,
}
# (book, chapters), in reading order.
BOOKS = [
    ("Mark", 16), ("Matthew", 28), ("Luke", 24), ("John", 21), ("Acts", 28), ("Romans", 16),
    ("1 Corinthians", 16), ("2 Corinthians", 13), ("Galatians", 6), ("Ephesians", 6), ("Philippians", 4),
    ("Colossians", 4), ("1 Thessalonians", 5), ("2 Thessalonians", 3), ("1 Timothy", 6), ("2 Timothy", 4),
    ("Titus", 3), ("Philemon", 1), ("Hebrews", 13), ("James", 5), ("1 Peter", 5), ("2 Peter", 3),
    ("1 John", 5), ("2 John", 1), ("3 John", 1), ("Jude", 1), ("Revelation", 22),
]
LOCK = threading.Lock()  # the scheduler and the voice server's thread both touch the state file


def settings(cfg) -> dict:
    return {**DEFAULTS, **(cfg.get("bible") or {})}


def build_plan(per_day) -> list:
    """[(book, first chapter, last chapter)]. Never crosses a book; a lone last chapter joins the previous reading."""
    per_day = max(1, int(per_day))
    plan = []
    for book, n in BOOKS:
        chunks = [[c, min(c + per_day - 1, n)] for c in range(1, n + 1, per_day)]
        if len(chunks) > 1 and chunks[-1][0] == chunks[-1][1]:
            chunks[-2][1] = chunks[-1][1]
            chunks.pop()
        plan += [(book, a, b) for a, b in chunks]
    return plan


def label(item) -> str:
    book, a, b = item
    return f"{book} {a}" if a == b else f"{book} {a}–{b}"


def minutes(cfg, item) -> int:
    return (item[2] - item[1] + 1) * int(settings(cfg)["minutes_per_chapter"])


# ---------------------------------------------------------------------------- state (fail closed)

def load_state(path: Path) -> dict:
    """A missing file is a new plan; any other problem raises."""
    if not path.exists():
        return {"index": 0, "pushed": None, "finished_sent": False}
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict) or not isinstance(d.get("index"), int) or d["index"] < 0:
        raise ValueError("bad state file")
    return {"index": d["index"], "pushed": d.get("pushed"), "finished_sent": bool(d.get("finished_sent"))}


def advance(cfg, index, state_path=STATE_PATH):
    """The Done button. Moves the bookmark from reading `index` to the next, once. Returns (code, message):
    200 moved, 200 already done (a repeated tap), 409 the index is ahead of the bookmark, 500 state problem."""
    plan = build_plan(settings(cfg)["chapters_per_day"])
    with LOCK:
        try:
            st = load_state(state_path)
            if index < st["index"]:
                return 200, f"already done; next is {st['index']}"
            if index > st["index"] or index >= len(plan):
                return 409, f"bookmark is at {st['index']}"
            st["index"] = index + 1
            catholic.save_state(state_path, st)
        except Exception as e:
            log.warning("bible: done failed (%s)", catholic.cut(e, 100))
            return 500, "state problem"
    log.info("bible: done %s; next is %d of %d", label(plan[index]), index + 1, len(plan))
    return 200, f"done; next is {index + 1}"


# ---------------------------------------------------------------------------- text

def fetch_chapter(book, ch, translation):
    r = None
    for _ in range(2):
        try:
            r = requests.get(API.format(quote(f"{book} {ch}")), params={"translation": translation}, timeout=20)
            r.raise_for_status()
            text = (r.json().get("text") or "").strip()
            if text:
                return text
        except Exception as e:
            log.warning("bible text %s %s unavailable (%s)", book, ch, catholic.cut(e, 80))
        time.sleep(1)
    return None


def fetch_text(cfg, item):
    """{chapter number: text} for the reading; a chapter that cannot be fetched is missing."""
    tr = settings(cfg)["translation"]
    out = {}
    for ch in range(item[1], item[2] + 1):
        t = fetch_chapter(item[0], ch, tr)
        if t:
            out[ch] = t
    return out


def chat_text(item, texts, translation) -> str:
    out = [f"## {label(item)}", f"*Translation: {translation}*", ""]
    for ch in range(item[1], item[2] + 1):
        out += [f"### {item[0]} {ch}", catholic.md_lines(texts[ch]) if ch in texts else "*(text unavailable)*", ""]
    return "\n".join(out).strip()


# ---------------------------------------------------------------------------- buttons

def done_base() -> str:
    """Address of the voice server as the PHONE reaches it: BIBLE_PUBLIC_URL, else the chat's host on port 8445."""
    explicit = os.environ.get("BIBLE_PUBLIC_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    pub = os.environ.get("ULTRON_PUBLIC_URL", "").strip()
    if not pub:
        return ""
    u = urlsplit(pub)
    return urlunsplit((u.scheme, f"{u.hostname}:8445", "", "", ""))


def actions_for(cfg, index, title, body, click, *, redact=False) -> list:
    """ntfy buttons. Done: POST /bible/done?index=N on the voice server (needs BIBLE_KEY), clears the notification.
    Snooze: republishes the same push, delayed, to the topic (needs NTFY_BASE_URL and NTFY_SNOOZE_TOKEN, a token of a
    write-only ntfy user); the delayed copy carries only Done. Missing settings drop the button."""
    hide = lambda v: "<hidden>" if redact else v
    done, out = None, []
    base, key = done_base(), os.environ.get("BIBLE_KEY", "").strip()
    if base and key:
        done = {"action": "http", "label": "Done", "url": f"{base}/bible/done?index={index}", "method": "POST",
                "headers": {"Authorization": "Bearer " + hide(key)}, "clear": True}
        out.append(done)
    ntfy, token = os.environ.get("NTFY_BASE_URL", "").strip().rstrip("/"), os.environ.get("NTFY_SNOOZE_TOKEN", "").strip()
    if ntfy and token:
        mins = int(settings(cfg)["snooze_minutes"])
        again = {"topic": os.environ.get("NTFY_TOPIC", "topic"), "title": title, "message": body, "delay": f"{mins}m"}
        if click:
            again["click"] = click
        if done:
            again["actions"] = [done]  # Done inside the copy needs the real key
        out.append({"action": "http", "label": f"Snooze {mins // 60}h" if mins % 60 == 0 else f"Snooze {mins}m",
                    "url": ntfy + "/", "method": "POST", "clear": True,
                    "headers": {"Authorization": "Bearer " + hide(token), "Content-Type": "application/json"},
                    "body": json.dumps(again if not redact else {**again, "actions": "(Done, as above)"}, ensure_ascii=False)})
    return out


# ---------------------------------------------------------------------------- the push

def load_fixture(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def push(B, cfg, now, *, state_path=STATE_PATH, dry_run=False, fixture=None, chat=False, show_chat=False):
    """Sends (or prints) the day's reading, or the one-off 'finished' message. Returns "sent", "done" or None."""
    s = settings(cfg)
    plan = build_plan(s["chapters_per_day"])
    fx = load_fixture(fixture) if fixture else None

    def skip(reason):
        log.info("bible: %s", reason)
        if dry_run:
            print(f"REASON: {reason}")

    try:
        st = load_state(state_path)
    except Exception as e:
        log.warning("bible: state file unreadable (%s); sending nothing", catholic.cut(e, 100))
        skip("state file unreadable")
        return None
    if fx and "index" in fx:
        st["index"] = int(fx["index"])
    today = now.date().isoformat()
    if st["pushed"] == today and not fx:
        skip("already sent today")
        return "done"
    finished = st["index"] >= len(plan)
    restarted = False
    if finished and s["restart"]:
        st.update(index=0, finished_sent=False)
        restarted, finished = True, False
    if finished and st["finished_sent"]:
        skip("plan finished, finished message already sent")
        return "done"
    if finished:
        title, body, item, texts, cid, acts = "Bible · New Testament", "You've finished the New Testament, sir.", None, {}, "", []
    else:
        item = plan[st["index"]]
        title = f"Bible · {label(item)}"
        body = f"Today's reading: {label(item)} (about {minutes(cfg, item)} min)"
        texts = fx.get("text", {}) if fx else fetch_text(cfg, item)
        texts = {int(k): v for k, v in texts.items()}
        cid = ""
        if texts and (not dry_run or chat) and os.environ.get("ULTRON_API_KEY"):
            cid = B.make_chat(cfg, "bible", now.date(), chat_text(item, texts, s["translation"]),
                              test=dry_run or bool(fx), title=title + (" · test" if dry_run or fx else ""), user_line=label(item))
        acts = None
    click = catholic.chat_url(cid)
    if acts is None:
        acts = actions_for(cfg, st["index"], title, body, click, redact=dry_run)
    if dry_run:
        print(f"TITLE: {title}\nCLICK: {click or '(the chat link; none in a dry run without --chat, or no text)'}\nCHAT_ID: {cid}")
        if item:
            print(f"READING {st['index'] + 1} of {len(plan)}; chapters with text: {sorted(texts) or 'none (push goes out with the reference only)'}")
        print("ACTIONS: " + (json.dumps(acts, ensure_ascii=False, indent=1) if acts else "(none: BIBLE_KEY / NTFY_BASE_URL unset)"))
        print(f"---\n{body}\n---\n({len(body)} chars)")
        if show_chat and item:
            print("=== CHAT ===\n" + chat_text(item, texts, s["translation"]))
        return None
    try:  # remember first; fail closed
        with LOCK:
            fresh = load_state(state_path)
            fresh["pushed"] = today
            if finished:
                fresh["finished_sent"] = True
            if restarted:
                fresh.update(index=0, finished_sent=False)
            catholic.save_state(state_path, fresh)
    except Exception as e:
        log.warning("bible: state file not writable (%s); sending nothing", catholic.cut(e, 100))
        return None
    try:
        B.send(cfg, title, body, click=click, actions=acts)
    except Exception:
        log.exception("bible push failed (not retried)")
    log.info("bible push sent: %s", title)
    return "sent"


# ---------------------------------------------------------------------------- scheduler

def due(cfg, now) -> bool:
    s = settings(cfg)
    if not s["time"]:
        return False

    def at(hhmm):
        h, m = map(int, hhmm.split(":"))
        return now.replace(hour=h, minute=m, second=0, microsecond=0)
    return at(s["time"]) <= now <= at(s["until"]).replace(second=59)


def tick(B, cfg, now, memo):
    """Called every scheduler loop. Never raises. After a send (or 'already sent') it is quiet for the day;
    otherwise it tries again after retry_minutes."""
    s = settings(cfg)
    if not s["enabled"] or not due(cfg, now):
        return
    try:
        day, nxt = memo.get("bible", (None, 0))
        if day == now.date() and time.monotonic() < nxt:
            return
        res = push(B, cfg, now)
        memo["bible"] = (now.date(), float("inf") if res in ("sent", "done") else time.monotonic() + float(s["retry_minutes"]) * 60)
    except Exception:
        log.exception("bible failed")
        memo["bible"] = (now.date(), time.monotonic() + float(s["retry_minutes"]) * 60)
