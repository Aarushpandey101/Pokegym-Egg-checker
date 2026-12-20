
"""
gym-watch — polls the Pokemon GO map GraphQL API for one specific gym and
pushes egg / hatch alerts to your phone.

Runs a background poller + a tiny HTTP surface so it can live on Render's
free web tier (a self-ping keeps the instance awake).
"""

from __future__ import annotations

import json
import logging
import math
import os
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from typing import Any

import requests
from flask import Flask, jsonify

# --------------------------------------------------------------------- config
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gym-watch")

GRAPHQL_URL = "https://niantic-social-api.nianticlabs.com/graphql"
REALITY_CHANNEL_ID = os.getenv("REALITY_CHANNEL_ID", "0d822c6f-81fc-4100-ac15-45537ca69454")

TARGET_LAT = float(os.getenv("TARGET_LAT", "13.043572"))
TARGET_LNG = float(os.getenv("TARGET_LNG", "77.6999"))
GYM_ID = os.getenv("GYM_ID", "e8b775fba8839f09231229769712768")
GYM_NAME = os.getenv("GYM_NAME", "").strip()

RADIUS_M = int(os.getenv("RADIUS_M", "300"))        # bbox half-width around the gym
MAX_MATCH_M = int(os.getenv("MAX_MATCH_M", "150"))  # how close a gym must be to count
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))

TZ_OFFSET_MIN = int(os.getenv("TZ_OFFSET_MIN", "330"))  # IST
ACTIVE_START_H = int(os.getenv("ACTIVE_START_HOUR", "5"))
ACTIVE_END_H = int(os.getenv("ACTIVE_END_HOUR", "23"))
MIN_TIER = int(os.getenv("MIN_TIER", "1"))          # ignore eggs below this tier

STATE_FILE = os.getenv("STATE_FILE", "state.json")

NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()
MAIL_TO = os.getenv("MAIL_TO", "").strip()

WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()

MAP_LINK = (
    "https://pokemongo.com/map"
    f"?lat={TARGET_LAT}&lng={TARGET_LNG}&z=18"
)

app = Flask(__name__)

# --------------------------------------------------------------------- queries
# Rich query first: fortId pins the exact gym, raidBoss gives the hatched species.
RICH_QUERY = """
query GymWatch($input: RealityChannelMapObjectsInLatLngBoundsInput!) {
  realityChannelMapObjectsInLatLngBounds(input: $input) {
    pgoGym {
      fortId
      name
      location { latitude longitude }
      raid { rating hatchTime eggImageUrl raidBoss { name } }
    }
  }
}
"""

# Fallback if any field above is renamed upstream.
SAFE_QUERY = """
query GymWatch($input: RealityChannelMapObjectsInLatLngBoundsInput!) {
  realityChannelMapObjectsInLatLngBounds(input: $input) {
    pgoGym {
      name
      location { latitude longitude }
      raid { rating hatchTime eggImageUrl }
    }
  }
}
"""

_query_mode = "rich"  # downgraded to "safe" permanently if the rich query 400s

# --------------------------------------------------------------------- state
_lock = threading.Lock()
_state: dict[str, Any] = {"seen": {}, "last": None, "last_error": None}


def load_state() -> None:
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            _state.update(data)
    except FileNotFoundError:
        pass
    except Exception as exc:  # corrupt file shouldn't kill the app
        log.warning("state load failed: %s", exc)


def save_state() -> None:
    try:
        with open(STATE_FILE, "w") as fh:
            json.dump(_state, fh)
    except Exception as exc:
        log.warning("state save failed: %s", exc)


# --------------------------------------------------------------------- helpers
def meters_between(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bounds_for(lat: float, lng: float, meters: int) -> dict:
    dlat = meters / 111_320
    dlng = meters / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    return {
        "sw": {"lat": lat - dlat, "lng": lng - dlng},
        "ne": {"lat": lat + dlat, "lng": lng + dlng},
    }


def local_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=TZ_OFFSET_MIN)


def within_active_hours() -> bool:
    hour = local_now().hour
    if ACTIVE_START_H <= ACTIVE_END_H:
        return ACTIVE_START_H <= hour < ACTIVE_END_H
    return hour >= ACTIVE_START_H or hour < ACTIVE_END_H


def local_clock(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    return dt.astimezone(timezone(timedelta(minutes=TZ_OFFSET_MIN))).strftime("%H:%M")


def tier_label(rating: str | None) -> tuple[int, str]:
    """Campfire encodes tiers oddly: 6 = Mega 4*, 7 = Mega 6*, >10 = Shadow."""
    try:
        value = int(rating or 0)
    except ValueError:
        return 0, "unknown tier"
    if value > 10:
        return value % 10, f"Shadow {value % 10}*"
    if value == 6:
        return 4, "Mega 4*"
    if value == 7:
        return 6, "Mega 6*"
    return value, f"{value}*"


# --------------------------------------------------------------------- push
def push(title: str, body: str, priority: str = "default", tags: str = "") -> None:
    delivered = []

    if NTFY_TOPIC:
        try:
            requests.post(
                f"{NTFY_SERVER}/{NTFY_TOPIC}",
                data=body.encode(),
                headers={
                    "Title": title,
                    "Priority": priority,
                    "Tags": tags,
                    "Click": MAP_LINK,
                },
                timeout=15,
            )
            delivered.append("ntfy")
        except Exception as exc:
            log.warning("ntfy push failed: %s", exc)

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": f"{title}\n{body}\n{MAP_LINK}",
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            delivered.append("telegram")
        except Exception as exc:
            log.warning("telegram push failed: %s", exc)

    if SMTP_HOST and MAIL_TO and SMTP_USER:
        try:
            msg = MIMEText(f"{body}\n\n{MAP_LINK}")
            msg["Subject"] = title
            msg["From"] = SMTP_USER
            msg["To"] = MAIL_TO
            if SMTP_PORT == 465:
                server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
            else:
                server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
                server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, [MAIL_TO], msg.as_string())
            server.quit()
            delivered.append("email")
        except Exception as exc:
            log.warning("email push failed: %s", exc)

    if WEBHOOK_URL:
        try:
            requests.post(
                WEBHOOK_URL,
                json={"title": title, "body": body, "url": MAP_LINK},
                timeout=15,
            )
            delivered.append("webhook")
        except Exception as exc:
            log.warning("webhook push failed: %s", exc)

    if delivered:
        log.info("pushed via %s: %s", ",".join(delivered), title)
    else:
        log.warning("no push channel configured — alert dropped: %s", title)


# --------------------------------------------------------------------- fetch
def fetch_gyms() -> list[dict]:
    global _query_mode

    payload = {
        "input": {
            "sources": [{"name": "PGO", "dropTypes": ["PGO_GYM"]}],
            "realityChannelId": REALITY_CHANNEL_ID,
            "bounds": bounds_for(TARGET_LAT, TARGET_LNG, RADIUS_M),
        }
    }

    order = ["rich", "safe"] if _query_mode == "rich" else ["safe"]
    last_error = None

    for mode in order:
        query = RICH_QUERY if mode == "rich" else SAFE_QUERY
        try:
            resp = requests.post(
                GRAPHQL_URL,
                json={"query": query, "variables": {"input": payload["input"]}},
                headers={
                    "content-type": "application/json",
                    "user-agent": "gym-watch/1.0",
                    "origin": "https://pokemongo.com",
                    "referer": "https://pokemongo.com/",
                },
                timeout=25,
            )
            body = resp.json()
            if "errors" in body and not body.get("data"):
                raise RuntimeError(str(body["errors"])[:300])
            rows = (body.get("data") or {}).get("realityChannelMapObjectsInLatLngBounds") or []
            if mode == "safe" and _query_mode == "rich":
                log.info("rich query unavailable, using safe query")
                _query_mode = "safe"
            out = []
            for row in rows:
                gym = row.get("pgoGym") or {}
                loc = gym.get("location") or {}
                if not loc:
                    continue
                out.append(
                    {
                        "id": gym.get("fortId") or "",
                        "name": gym.get("name") or "(unnamed gym)",
                        "lat": loc["latitude"],
                        "lng": loc["longitude"],
                        "raid": gym.get("raid"),
                    }
                )
            return out
        except Exception as exc:
            last_error = exc
            continue

    raise RuntimeError(f"graphql failed: {last_error}")


def pick_target(gyms: list[dict]) -> dict | None:
    if GYM_ID:
        for gym in gyms:
            if gym["id"] == GYM_ID:
                return gym

    if GYM_NAME:
        for gym in gyms:
            if GYM_NAME.lower() in gym["name"].lower():
                return gym

    best, best_d = None, MAX_MATCH_M
    for gym in gyms:
        d = meters_between(TARGET_LAT, TARGET_LNG, gym["lat"], gym["lng"])
        if d < best_d:
            best, best_d = gym, d
    return best


# --------------------------------------------------------------------- poll
def poll_once() -> dict:
    gyms = fetch_gyms()
    gym = pick_target(gyms)
    result: dict[str, Any] = {"gyms_in_box": len(gyms), "gym": None, "events": []}

    if not gym:
        result["note"] = "target gym not in box"
        _state["last"] = result
        return result

    result["gym"] = {"id": gym["id"], "name": gym["name"]}
    raid = gym.get("raid")

    with _lock:
        seen = _state["seen"]

        if not raid:
            seen.pop(gym["id"], None)
            _state["last"] = result
            save_state()
            return result

        hatch_iso = raid.get("hatchTime") or ""
        try:
            hatch = datetime.fromisoformat(hatch_iso.replace("Z", "+00:00"))
        except ValueError:
            result["note"] = "unparseable hatchTime"
            _state["last"] = result
            return result

        now = datetime.now(timezone.utc)
        tier, tier_text = tier_label(raid.get("rating"))
        boss = ((raid.get("raidBoss") or {}).get("name") or "").strip()

        key = f"{gym['id']}:{hatch_iso}"
        record = seen.setdefault(key, {"egg": False, "hatch": False})

        if hatch > now and not record["egg"]:
            record["egg"] = True
            if tier >= MIN_TIER and within_active_hours():
                push(
                    f"Egg at {gym['name']}",
                    f"{tier_text} egg, hatches {local_clock(hatch_iso)} ({gym['name']}).",
                    priority="high" if tier >= 5 else "default",
                    tags="egg",
                )
                result["events"].append("egg")

        if hatch <= now and not record["hatch"]:
            record["hatch"] = True
            if within_active_hours():
                who = boss or "boss unknown"
                push(
                    f"Hatched at {gym['name']}",
                    f"{tier_text} raid up: {who}. Ends ~{local_clock(hatch_iso)} +30m.",
                    priority="high" if tier >= 5 else "default",
                    tags="hatched",
                )
                result["events"].append("hatch")

        # drop stale keys so the file doesn't grow forever
        cutoff = now - timedelta(hours=3)
        for k in list(seen):
            try:
                if datetime.fromisoformat(k.split(":", 1)[1].replace("Z", "+00:00")) < cutoff:
                    del seen[k]
            except Exception:
                pass

        _state["last"] = result
        save_state()

    return result


def poller() -> None:
    log.info("poller started — gym %s @ %.6f,%.6f", GYM_ID or "(by proximity)", TARGET_LAT, TARGET_LNG)
    while True:
        try:
            outcome = poll_once()
            if outcome.get("events"):
                log.info("events: %s", outcome["events"])
        except Exception as exc:
            _state["last_error"] = str(exc)[:300]
            log.warning("poll failed: %s", exc)
        time.sleep(POLL_SECONDS)


def keepalive() -> None:
    base = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not base:
        log.info("RENDER_EXTERNAL_URL unset — keepalive disabled")
        return
    while True:
        time.sleep(600)
        try:
            requests.get(f"{base}/healthz", timeout=20)
        except Exception as exc:
            log.warning("keepalive failed: %s", exc)


# --------------------------------------------------------------------- routes
@app.get("/")
@app.get("/healthz")
def healthz():
    return jsonify(
        ok=True,
        gym=GYM_ID,
        target=[TARGET_LAT, TARGET_LNG],
        channels={
            "ntfy": bool(NTFY_TOPIC),
            "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID),
            "email": bool(SMTP_HOST and MAIL_TO),
            "webhook": bool(WEBHOOK_URL),
        },
        last=_state.get("last"),
        last_error=_state.get("last_error"),
    )


@app.get("/check")
def check():
    try:
        return jsonify(poll_once())
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.get("/test")
def test_push():
    push("Test alert", "gym-watch is wired up and can reach your phone.", tags="white_check_mark")
    return jsonify(ok=True)


load_state()
threading.Thread(target=poller, daemon=True).start()
threading.Thread(target=keepalive, daemon=True).start()