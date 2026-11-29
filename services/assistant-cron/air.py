"""Air quality (US AQI) for the city: the morning briefing's air line and an alert push.
Used by briefing.py (section "air" and the scheduler).

Every air_alerts.check_minutes the scheduler calls check(). Code decides everything, no model: the
current AQI is at or above air_alerts.threshold, it is not quiet hours, nothing was sent in the last
cooldown_hours and today's morning briefing did not already warn about bad air. The alert time is
saved before sending; if the state file cannot be read or written nothing is sent (fail closed).

The current AQI comes from the nearest real monitoring station (WAQI, needs the WAQI_TOKEN env var)
when it is fresh and close enough, otherwise from Open-Meteo's model. The forecast is always Open-Meteo.

The helpers of briefing.py (push, state) are passed in as `B` to avoid a circular import.
"""

import json
import logging
import math
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

import reminders

log = logging.getLogger("air")

STATE_PATH = Path(os.environ.get("AIR_STATE", "/app/state/air.json"))
DEFAULTS = {
    "enabled": False, "check_minutes": 30, "threshold": 151, "cooldown_hours": 6,
    "quiet_start": "22:00", "quiet_end": "06:00", "max_station_age_hours": 4, "max_station_km": 15,
}
# US AQI bands: (highest value in the band, name). Above the last one is hazardous.
BANDS = [(50, "good"), (100, "moderate"), (150, "unhealthy for sensitive groups"),
         (200, "unhealthy"), (300, "very unhealthy")]
DAY_START, DAY_END = "06:00", "21:00"  # hours the morning line looks at, inclusive


def settings(cfg) -> dict:
    return {**DEFAULTS, **(cfg.get("air_alerts") or {})}


def home(cfg) -> dict:
    """Where the air is measured: air_alerts.home, else the city."""
    h = (cfg.get("air_alerts") or {}).get("home") or {}
    c = cfg["city"]
    return {"latitude": h.get("latitude", c["latitude"]), "longitude": h.get("longitude", c["longitude"])}


def km_between(lat1, lon1, lat2, lon2) -> float:
    """Haversine distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def level(aqi) -> str:
    for top, name in BANDS:
        if aqi <= top:
            return name
    return "hazardous"


# ---------------------------------------------------------------------------- state (fail closed)

def load_state(path: Path) -> dict:
    """{"last_alert": unix_time or None}. A missing file is an empty state; any other problem raises."""
    if not path.exists():
        return {"last_alert": None}
    data = json.loads(path.read_text(encoding="utf-8"))
    last = data.get("last_alert")
    return {"last_alert": None if last is None else float(last)}


def save_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".air-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------- data

def fetch_air(cfg):
    """(current, hourly) from the Open-Meteo Air Quality API (no key). US AQI."""
    import requests

    c = home(cfg)
    r = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", timeout=20, params={
        "latitude": c["latitude"], "longitude": c["longitude"], "timezone": cfg["timezone"],
        "current": "us_aqi,pm2_5", "hourly": "us_aqi,pm2_5", "forecast_days": 2})
    r.raise_for_status()
    d = r.json()
    h = d["hourly"]
    hourly = [{"time": t, "us_aqi": a, "pm2_5": p} for t, a, p in zip(h["time"], h["us_aqi"], h["pm2_5"])]
    cur = d.get("current") or {}
    return {"us_aqi": cur.get("us_aqi"), "pm2_5": cur.get("pm2_5")}, hourly


def fetch_station(cfg):
    """(reading, why): the WAQI station nearest home as {aqi, pm25, name, geo, age_hours}, or (None, why).
    The token is never logged or put in `why`; only the exception type is."""
    import requests

    token = os.environ.get("WAQI_TOKEN", "")
    if not token:
        return None, "no WAQI_TOKEN"
    h = home(cfg)
    try:
        r = requests.get(f"https://api.waqi.info/feed/geo:{round(h['latitude'], 2)};{round(h['longitude'], 2)}/",
                         params={"token": token}, timeout=20)
        r.raise_for_status()
        d = r.json()
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        return None, f"station request failed ({type(e).__name__}{f' {status}' if status else ''})"
    if d.get("status") != "ok" or not isinstance(d.get("data"), dict):
        return None, f"station status {d.get('status')}"
    data = d["data"]
    city, tm = data.get("city") or {}, data.get("time") or {}
    pm = ((data.get("iaqi") or {}).get("pm25") or {}).get("v")
    # time.iso carries the station's UTC offset; time.v is local time counted as if it were UTC, so not used.
    try:
        age = abs(time.time() - datetime.fromisoformat(tm["iso"]).timestamp()) / 3600
    except Exception:
        age = None
    return {"aqi": data.get("aqi"), "pm25": pm, "name": city.get("name"), "geo": city.get("geo"),
            "age_hours": age}, None


def usable_station(cfg, st):
    """(reading, why): `st` if it is a number, fresh and near home, else (None, why)."""
    if not st:
        return None, "no station reading"
    s = settings(cfg)
    if isinstance(st.get("aqi"), bool) or not isinstance(st.get("aqi"), (int, float)):
        return None, "station has no AQI number"
    age = st.get("age_hours")
    if age is None:
        return None, "station reading has no time"
    if age > float(s["max_station_age_hours"]):
        return None, f"station reading {age:.0f} h old"
    geo, h = st.get("geo"), home(cfg)
    try:
        km = km_between(h["latitude"], h["longitude"], float(geo[0]), float(geo[1]))
    except Exception:
        return None, "station has no location"
    if km > float(s["max_station_km"]):
        return None, f"station {km:.0f} km away"
    return st, None


def pick_current(cfg, model, st, why=None):
    """Current reading with its source: the station if usable, else the model. `why` is the reason
    no station was offered at all (no token, request failed); None for a fixture without a station."""
    if st is not None:
        st, why = usable_station(cfg, st)
    if st is not None:
        return {"us_aqi": st["aqi"], "pm2_5": st.get("pm25"), "source": "station",
                "station": st.get("name") or "station", "why": None}
    if why:
        log.info("air: using the model reading (%s)", why)
    return {**model, "source": "model", "station": None, "why": why}


def get_air(cfg):
    """(current, hourly) live: the model forecast plus the best current reading."""
    model, hourly = fetch_air(cfg)
    st, why = fetch_station(cfg)
    return pick_current(cfg, model, st, why), hourly


def load_fixture(cfg, path):
    """{"current": {us_aqi, pm2_5}, "hourly": [{time, us_aqi, pm2_5}], "morning_air": {date, max} (optional),
    "station": {aqi, pm25, name, geo: [lat, lon], age_hours} (optional)}. Times are local, like
    "2026-11-29T07:00". Returns (current with source, hourly, morning_air)."""
    fx = json.loads(Path(path).read_text(encoding="utf-8"))
    model, st = fx.get("current") or {}, fx.get("station")
    return pick_current(cfg, model, st, "no station reading" if st else None), fx.get("hourly", []), fx.get("morning_air")


def day_summary(cfg, day, current=None, hourly=None):
    """For the morning briefing: {"now", "pm25", "max", "worst", "level"} for `day`. Raises ValueError
    if there is no data for the day. Pass current and hourly to skip the fetch (tests)."""
    if hourly is None:
        current, hourly = get_air(cfg)
    thr = int(settings(cfg)["threshold"])
    hours = [(h["time"][11:16], h["us_aqi"]) for h in hourly
             if h["time"].startswith(day.isoformat()) and h.get("us_aqi") is not None
             and DAY_START <= h["time"][11:16] <= DAY_END]
    if not hours:
        raise ValueError("no air data for the day")
    now_aqi, pm = (current or {}).get("us_aqi"), (current or {}).get("pm2_5")
    from_station = (current or {}).get("source") == "station"
    peak = round(max([a for _, a in hours] + ([now_aqi] if from_station else [])))
    worst = None
    for i, (t, a) in enumerate(hours):
        if a >= thr:
            j = i
            while j + 1 < len(hours) and hours[j + 1][1] >= thr:
                j += 1
            worst = [t, hours[j][0]]
            break
    return {"now": None if now_aqi is None else round(now_aqi), "pm25": None if pm is None else round(pm),
            "max": peak, "worst": worst, "level": level(peak),
            "source": (current or {}).get("source", "model"), "station": (current or {}).get("station")}


# ---------------------------------------------------------------------------- text

def air_line(a, threshold) -> str:
    """The briefing's one-line air summary, written by code."""
    m, lv = a["max"], a["level"]
    if a.get("source") == "station" and a.get("station") and a.get("now") is not None:
        name = a["station"] if len(a["station"]) <= 30 else a["station"][:29].rstrip() + "…"
        head = f"now {a['now']} at {name}, up to {m} today ({lv})"
    else:
        head = f"AQI {m}, {lv}" if m <= 100 else f"AQI up to {m} ({lv})"
    if m <= 100:
        return head + "."
    if m < threshold:
        return head + ". A mask outdoors if you're sensitive, sir."
    span = f", worst {a['worst'][0]}-{a['worst'][1]}" if a.get("worst") else ""
    return f"{head}{span}. Wear a mask outside and keep the windows closed, sir."


def alert_text(aqi) -> str:
    return (f"Air quality is {level(aqi)} now (AQI {round(aqi)}), sir. "
            "Close the windows and wear a mask if you go out.")


# ---------------------------------------------------------------------------- check

def check(B, cfg, now, *, state_path=STATE_PATH, briefing_state_path=None, dry_run=False, fixture=None):
    """Sends (or, in a dry run, prints) an air alert if one is due. Returns the text or None.
    Today's morning warning comes from the briefing state (briefing_state_path, default the real one);
    a dry run never reads it, a fixture supplies "morning_air" instead."""
    s = settings(cfg)
    thr = int(s["threshold"])

    def skip(reason):
        log.info("air: %s", reason)
        if dry_run:
            print(f"REASON: {reason}")
        return None

    if reminders.in_quiet(now, s):
        return skip("quiet hours")
    try:
        state = load_state(state_path)
    except Exception as e:
        log.warning("air: state file unreadable (%s); sending nothing", B.cut(e, 100))
        return skip("state file unreadable")
    last = state["last_alert"]
    if last is not None and 0 <= now.timestamp() - last < float(s["cooldown_hours"]) * 3600:
        return skip(f"cooldown (last alert {datetime.fromtimestamp(last, now.tzinfo):%H:%M})")
    morning = None
    try:
        if fixture:
            current, _hourly, morning = load_fixture(cfg, fixture)
        else:
            current, _hourly = get_air(cfg)
    except Exception as e:
        log.warning("air: data unavailable (%s)", B.cut(e, 100))
        return skip("air data unavailable")
    aqi = current.get("us_aqi")
    if aqi is None:
        return skip("air data unavailable")
    if current["source"] == "station":
        src = f"AQI {round(aqi)} at {current['station']}"
    else:
        src = f"AQI {round(aqi)}" + (f" (model, station: {current['why']})" if current.get("why") else "")
    if aqi < thr:
        return skip(f"{src} is below {thr}")
    if not fixture and not dry_run:
        morning = B.load_state(briefing_state_path or B.STATE_PATH).get("air")
    if morning and morning.get("date") == now.date().isoformat() and (morning.get("max") or 0) >= thr:
        return skip("today's morning briefing already warned about the air")
    text = alert_text(aqi)
    # Remember it first and fail closed: if this cannot be saved, nothing is sent.
    state["last_alert"] = now.timestamp()
    try:
        save_state(state_path, state)
    except Exception as e:
        log.warning("air: state file not writable (%s); sending nothing", B.cut(e, 100))
        return skip("state file not writable")
    if dry_run:
        print(f"PUSH: {text}\nREASON: {src} is at or above {thr}")
    else:
        try:
            B.send(cfg, "Ultron — air", text)
        except Exception:
            log.exception("air push failed (not retried)")
    log.info("air alert %s: AQI %s (%s)", "previewed" if dry_run else "sent", round(aqi), current["source"])
    return text
