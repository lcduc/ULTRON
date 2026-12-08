"""Spoken clips (the evening briefing, the noon Angelus), saved to the state volume and served to the phone
over the tailnet.

GET /voice/evening.mp3 with "Authorization: Bearer <VOICE_KEY>" returns the evening clip, but only if it covers
today or tomorrow (the evening clip covers the next day, so it stays valid after midnight). GET /voice/angelus.mp3
returns the Angelus clip for 22 hours after it was made. GET /voice/health returns "ok" without auth.
POST /bible/done?index=N with "Authorization: Bearer <BIBLE_KEY>" moves the Bible plan's bookmark past reading N
(the Done button of the 22:30 push; see bible.py). Everything else is 404.
"""

import hmac
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("briefing")

VOICE_DIR = Path(os.environ.get("VOICE_DIR", "/app/state/voice"))
PORT = 8090


CLIPS = {"evening": 1, "angelus": 0}  # clip name -> how many days past today it may cover
# The Angelus clip is served for this long after it was made (instead of "today only"), so the Shortcut can be
# tested at any time; 22 h keeps a clip sent late (up to 14:00) from playing at the next day's 12:05.
ANGELUS_MAX_AGE = 22 * 3600


def save(day, mp3, script_text, directory=None, name="evening"):
    """Atomically writes <name>.mp3 and <name>.json (day = the day the clip covers)."""
    d = Path(directory or VOICE_DIR)
    d.mkdir(parents=True, exist_ok=True)
    meta = {"date": day.isoformat(), "made": int(time.time()), "script": script_text}
    for fname, data in ((f"{name}.mp3", mp3), (f"{name}.json", json.dumps(meta, ensure_ascii=False).encode("utf-8"))):
        tmp = d / (fname + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, d / fname)


def todays_clip(tz, directory=None, name="evening"):
    """Path of the clip if it is current, else None: the evening clip covers today or tomorrow (in tz),
    the Angelus clip was made less than ANGELUS_MAX_AGE ago."""
    d = Path(directory or VOICE_DIR)
    try:
        meta = json.loads((d / f"{name}.json").read_text(encoding="utf-8"))
        if name == "angelus":
            if not 0 <= time.time() - float(meta["made"]) < ANGELUS_MAX_AGE:
                return None
        else:
            covers = date.fromisoformat(meta["date"])
            if not 0 <= (covers - datetime.now(tz).date()).days <= CLIPS[name]:
                return None
        p = d / f"{name}.mp3"
        return p if p.is_file() else None
    except Exception:
        return None


def make_handler(key, tz_name_fn, directory=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "voice"
        sys_version = ""

        def log_message(self, *args):  # no access log lines
            pass

        def _reply(self, code, body=b"", ctype="text/plain", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/voice/health":
                return self._reply(200, b"ok")
            name = path[len("/voice/"):-len(".mp3")] if path.startswith("/voice/") and path.endswith(".mp3") else ""
            if name not in CLIPS:
                return self._reply(404, b"not found")
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), ("Bearer " + key).encode()):
                return self._reply(401, b"unauthorized")
            clip = todays_clip(ZoneInfo(tz_name_fn()), directory, name)
            if clip is None:
                return self._reply(404, b"not ready")
            self._reply(200, clip.read_bytes(), "audio/mpeg")

        do_HEAD = do_GET

    return Handler


def make_post_handler(handler_cls, key, config_fn):
    """Adds do_POST for /bible/done to the handler class."""
    def do_POST(self):
        from urllib.parse import parse_qs, urlsplit

        u = urlsplit(self.path)
        if u.path != "/bible/done":
            return self._reply(404, b"not found")
        auth = self.headers.get("Authorization", "")
        if not key or not hmac.compare_digest(auth.encode(), ("Bearer " + key).encode()):
            return self._reply(401, b"unauthorized")
        try:
            index = int(parse_qs(u.query)["index"][0])
        except Exception:
            return self._reply(400, b"index required")
        import bible

        code, msg = bible.advance(config_fn(), index)
        self._reply(code, msg.encode())

    handler_cls.do_POST = do_POST
    return handler_cls


def start(tz_name_fn, config_fn=None):
    """Starts the server as a daemon thread; does nothing (with a warning) without VOICE_KEY."""
    key = os.environ.get("VOICE_KEY", "")
    if not key:
        log.warning("VOICE_KEY not set; voice server not started")
        return None
    handler = make_handler(key, tz_name_fn)
    if config_fn and os.environ.get("BIBLE_KEY"):
        make_post_handler(handler, os.environ["BIBLE_KEY"], config_fn)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="voice").start()
    log.info("voice server listening on :%d", PORT)
    return srv
