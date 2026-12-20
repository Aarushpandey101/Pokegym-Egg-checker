"""
gym-watch — watches one Pokemon GO gym and pushes egg / hatch alerts.

Pushes via ntfy, Telegram, email or a generic webhook. Runs a background
poller plus a tiny HTTP surface so it survives on Render's free web tier.
"""

from __future__ import annotations

import json
import hmac
import logging
import math
import os
import re
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from typing import Any

import requests
from flask import Flask, jsonify, request

# --------------------------------------------------------------------- config
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gym-watch")

GRAPHQL_URL = "https://niantic-social-api.nianticlabs.com/graphql"
REALITY_CHANNEL_ID = os.getenv("REALITY_CHANNEL_ID", "0d822c6f-81fc-4100-ac15-45537ca69454")

TARGET_LAT = float(os.getenv("TARGET_LAT", "13.043572"))
TARGET_LNG = float(os.getenv("TARGET_LNG", "77.6999"))
GYM_ID = os.getenv("GYM_ID", "e8b775fba8839f09231229769712768")
GYM_NAME = os.getenv("GYM_NAME", "").strip()

RADIUS_M = int(os.getenv("RADIUS_M", "300"))
MAX_MATCH_M = int(os.getenv("MAX_MATCH_M", "150"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
RAID_LENGTH_MIN = int(os.getenv("RAID_LENGTH_MIN", "30"))

TZ_OFFSET_MIN = int(os.getenv("TZ_OFFSET_MIN", "330"))
ACTIVE_START_H = int(os.getenv("ACTIVE_START_HOUR", "5"))
ACTIVE_END_H = int(os.getenv("ACTIVE_END_HOUR", "23"))
MIN_TIER = int(os.getenv("MIN_TIER", "1"))
DRY_RUN = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")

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
TEST_NOTIFICATION_TOKEN = os.getenv("TEST_NOTIFICATION_TOKEN", "").strip()

MAP_LINK = f"https://pokemongo.com/map?lat={TARGET_LAT}&lng={TARGET_LNG}&z=18"

PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}

app = Flask(__name__)

# --------------------------------------------------------------------- schema probing
# The boss field name is not documented and has changed before. Try candidates
# in order at boot, keep the first the API accepts, and extract generically.
CANDIDATES: list[list[str]] = [
    ["fortId", "raidBoss { name }"],
    ["fortId", "raidBoss { pokemonName }"],
    ["fortId", "pokemon { name }"],
    ["fortId", "boss { name }"],
    ["fortId", "raidPokemon { name }"],
    ["fortId", "raidBossName"],
    ["fortId", "pokemonName"],
    ["fortId", "bossName"],
    ["raidBoss { name }"],
    ["pokemon { name }"],
    ["raidBossName"],
    ["fortId"],
    [],
]

BOSS_PATHS = [
    ("raidBoss", "name"),
    ("pokemon", "name"),
    ("boss", "name"),
    ("raidPokemon", "name"),
    ("raidBossName", None),
    ("pokemonName", None),
    ("bossName", None),
]

_active_extra: list[str] | None = None
_probe_lock = threading.Lock()

# --------------------------------------------------------------------- state
_lock = threading.Lock()
_state: dict[str, Any] = {"seen": {}, "last": None, "last_error": None, "last_raw": None}


def load_state() -> None:
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            _state.update({k: v for k, v in data.items() if k in ("seen",)})
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("state load failed: %s", exc)


def save_state() -> None:
    try:
        with open(STATE_FILE, "w") as fh:
            json.dump({"seen": _state["seen"]}, fh)
    except Exception as exc:
        log.warning("state save failed: %s", exc)


# --------------------------------------------------------------------- helpers
def meters_between(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    )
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


def parse_ts(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except Exception:
        return None


def hhmm(dt: datetime) -> str:
    return dt.astimezone(timezone(timedelta(minutes=TZ_OFFSET_MIN))).strftime("%H:%M")


def human_gap(delta: timedelta) -> str:
    total = int(delta.total_seconds() // 60)
    if total <= 1:
        return "under a minute"
    if total < 60:
        return f"{total} min"
    return f"{total // 60} h {total % 60} min"


def ascii_safe(value: str) -> str:
    """HTTP headers are latin-1; fold anything the wire can't carry."""
    folded = (
        value.replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return folded.encode("latin-1", "replace").decode("latin-1")


def tier_label(rating: str | None) -> tuple[int, str, str]:
    """Campfire encodes tiers oddly: 6 = Mega 4*, 7 = Mega 6*, >10 = Shadow."""
    try:
        value = int(rating or 0)
    except ValueError:
        return 0, "Unknown-tier", "unknown-tier"
    if value > 10:
        return value % 10, f"Shadow {value % 10}-star", f"shadow-{value % 10}-star"
    if value == 6:
        return 4, "Mega 4-star", "mega-4-star"
    if value == 7:
        return 6, "Mega 6-star", "mega-6-star"
    return value, f"{value}-star", f"{value}-star"


_DEX_CACHE: dict[str, str] = {}


def species_from_url(url: str) -> str:
    """Last resort: some sprite URLs carry the species id or slug."""
    if not url:
        return ""
    tail = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    tail = re.sub(r"\.(png|jpg|jpeg|webp)$", "", tail, flags=re.I)
    if not tail or tail.lower().startswith("egg"):
        return ""
    if tail.isdigit():
        if tail in _DEX_CACHE:
            return _DEX_CACHE[tail]
        try:
            resp = requests.get(f"https://pokeapi.co/api/v2/pokemon/{tail}", timeout=10)
            name = (resp.json().get("name") or "").replace("-", " ").title()
            if name:
                _DEX_CACHE[tail] = name
                return name
        except Exception:
            return f"#{tail}"
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-]*", tail):
        return tail.replace("_", " ").replace("-", " ").title()
    return ""


def extract_boss(raid: dict) -> str:
    for key, sub in BOSS_PATHS:
        value = raid.get(key)
        if isinstance(value, dict):
            value = value.get(sub) if sub else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# --------------------------------------------------------------------- push
def push_ntfy(title: str, body: str, priority: str, tags: list[str] | None) -> None:
    """JSON publish — UTF-8 clean, no header encoding to worry about."""
    payload = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": body,
        "priority": PRIORITIES.get(priority, 3),
        "click": MAP_LINK,
    }
    if tags:
        payload["tags"] = tags

    resp = requests.post(f"{NTFY_SERVER}/", json=payload, timeout=15)
    if resp.status_code >= 400:
        # Fall back to the header style with an ASCII-folded title.
        legacy = requests.post(
            f"{NTFY_SERVER}/{NTFY_TOPIC}",
            data=body.encode("utf-8"),
            headers={"Title": ascii_safe(title), "Priority": str(PRIORITIES.get(priority, 3)), "Click": MAP_LINK},
            timeout=15,
        )
        legacy.raise_for_status()


def push(title: str, body: str, priority: str = "default", tags: list[str] | None = None) -> None:
    if DRY_RUN:
        log.info("[dry-run] %s | %s", title, body.replace("\n", " / "))
        return

    attempted: list[str] = []
    delivered: list[str] = []

    if NTFY_TOPIC:
        attempted.append("ntfy")
        try:
            push_ntfy(title, body, priority, tags)
            delivered.append("ntfy")
        except Exception as exc:
            log.warning("ntfy push failed: %s", exc)

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        attempted.append("telegram")
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": f"{title}\n\n{body}\n\n{MAP_LINK}",
                    "disable_web_page_preview": True,
                },
                timeout=15,
            ).raise_for_status()
            delivered.append("telegram")
        except Exception as exc:
            log.warning("telegram push failed: %s", exc)

    if SMTP_HOST and MAIL_TO and SMTP_USER:
        attempted.append("email")
        try:
            msg = MIMEText(f"{body}\n\n{MAP_LINK}", "plain", "utf-8")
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
        attempted.append("webhook")
        try:
            requests.post(
                WEBHOOK_URL, json={"title": title, "body": body, "url": MAP_LINK}, timeout=15
            ).raise_for_status()
            delivered.append("webhook")
        except Exception as exc:
            log.warning("webhook push failed: %s", exc)

    if delivered:
        log.info("pushed via %s: %s", ",".join(delivered), title)
    elif attempted:
        log.warning("all push channels failed (%s): %s", ",".join(attempted), title)
    else:
        log.warning("no push channel configured — dropped: %s", title)


# --------------------------------------------------------------------- fetch
def build_query(extra: list[str]) -> str:
    pad = (" " + " ".join(extra)) if extra else ""
    return (
        "query GymWatch($input: RealityChannelMapObjectsInLatLngBoundsInput!) {"
        " realityChannelMapObjectsInLatLngBounds(input: $input) {"
        " pgoGym { name location { latitude longitude }"
        f" raid {{ rating hatchTime eggImageUrl{pad} }}"
        " } } }"
    )


def gql(extra: list[str]) -> dict:
    payload = {
        "sources": [{"name": "PGO", "dropTypes": ["PGO_GYM"]}],
        "realityChannelId": REALITY_CHANNEL_ID,
        "bounds": bounds_for(TARGET_LAT, TARGET_LNG, RADIUS_M),
    }
    resp = requests.post(
        GRAPHQL_URL,
        json={"query": build_query(extra), "variables": {"input": payload}},
        headers={
            "content-type": "application/json",
            "user-agent": "gym-watch/1.1",
            "origin": "https://pokemongo.com",
            "referer": "https://pokemongo.com/",
        },
        timeout=25,
    )
    body = resp.json()
    if body.get("errors") and not body.get("data"):
        raise RuntimeError(str(body["errors"])[:300])
    return body


def probe_schema(force: bool = False) -> list[str]:
    global _active_extra
    with _probe_lock:
        if _active_extra is not None and not force:
            return _active_extra
        for candidate in CANDIDATES:
            try:
                gql(candidate)
            except Exception:
                continue
            _active_extra = candidate
            log.info("schema: using extra fields %s", candidate or "(none)")
            return candidate
        _active_extra = []
        log.warning("schema probe exhausted — boss name unavailable")
        return []


def fetch_gyms() -> tuple[list[dict], Any]:
    extra = probe_schema()
    try:
        body = gql(extra)
    except Exception:
        extra = probe_schema(force=True)
        body = gql(extra)

    rows = (body.get("data") or {}).get("realityChannelMapObjectsInLatLngBounds") or []
    out = []
    for row in rows:
        gym = row.get("pgoGym") or {}
        loc = gym.get("location") or {}
        if not loc:
            continue
        out.append(
            {
                "id": gym.get("fortId") or "",
                "name": gym.get("name") or "Unnamed gym",
                "lat": loc["latitude"],
                "lng": loc["longitude"],
                "raid": gym.get("raid"),
            }
        )
    return out, body


def pick_target(gyms: list[dict]) -> dict | None:
    if GYM_ID:
        for gym in gyms:
            if gym["id"] == GYM_ID:
                return gym
    if GYM_NAME:
        for gym in gyms:
            if GYM_NAME.lower() in gym["name"].lower():
                return gym
    best, best_d = None, float(MAX_MATCH_M)
    for gym in gyms:
        d = meters_between(TARGET_LAT, TARGET_LNG, gym["lat"], gym["lng"])
        if d < best_d:
            best, best_d = gym, d
    return best


# --------------------------------------------------------------------- poll
def poll_once() -> dict:
    gyms, raw = fetch_gyms()
    gym = pick_target(gyms)
    result: dict[str, Any] = {"gyms_in_box": len(gyms), "gym": None, "events": []}
    _state["last_raw"] = raw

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
        hatch = parse_ts(hatch_iso)
        if not hatch:
            result["note"] = "unparseable hatchTime"
            _state["last"] = result
            return result

        now = datetime.now(timezone.utc)
        tier, tier_text, _slug = tier_label(raid.get("rating"))
        boss = extract_boss(raid)

        key = f"{gym['id']}:{hatch_iso}"
        record = seen.setdefault(key, {"egg": False, "hatch": False})

        if hatch > now and not record["egg"]:
            record["egg"] = True
            if tier >= MIN_TIER and within_active_hours():
                body = (
                    f"A {tier_text} raid egg has appeared.\n\n"
                    f"Hatches at {hhmm(hatch)} ({human_gap(hatch - now)} from now).\n"
                    f"Gym: {gym['name']}\n\n"
                    f"Tap to open the map."
                )
                push(
                    f"Egg reported — {gym['name']}",
                    body,
                    "high" if tier >= 5 else "default",
                    ["egg"],
                )
                result["events"].append("egg")

        if hatch <= now and not record["hatch"]:
            record["hatch"] = True
            if within_active_hours():
                if not boss:
                    boss = species_from_url(raid.get("eggImageUrl") or "")
                species = boss or f"an unidentified {tier_text} boss"
                ends = hatch + timedelta(minutes=RAID_LENGTH_MIN)
                left = ends - now
                body = (
                    f"The {tier_text} egg hatched into {species}.\n\n"
                    f"Raid ends around {hhmm(ends)}"
                    + (f" ({human_gap(left)} left).\n" if left.total_seconds() > 0 else ".\n")
                    + f"Gym: {gym['name']}\n\n"
                    f"Tap to open the map."
                )
                push(f"Hatched: {boss or 'boss'} — {gym['name']}", body, "high", ["crossed_swords"])
                result["events"].append("hatch")

        cutoff = now - timedelta(hours=3)
        for k in list(seen):
            ts = parse_ts(k.split(":", 1)[1])
            if ts and ts < cutoff:
                del seen[k]

        _state["last"] = result
        save_state()

    return result


def poller() -> None:
    log.info("poller up — gym %s @ %.6f,%.6f", GYM_ID or "(proximity)", TARGET_LAT, TARGET_LNG)
    probe_schema()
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
        schema=_active_extra,
        dry_run=DRY_RUN,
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
        out = poll_once()
        if request.args.get("raw"):
            out["raw"] = _state.get("last_raw")
        return jsonify(out)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.get("/raw")
def raw():
    return jsonify(raw=_state.get("last_raw"), schema=_active_extra)


@app.post("/test-notifications")
def test_notifications():
    supplied = request.headers.get("X-Test-Token", "")
    if not TEST_NOTIFICATION_TOKEN:
        return jsonify(error="TEST_NOTIFICATION_TOKEN is not configured"), 503
    if not hmac.compare_digest(supplied, TEST_NOTIFICATION_TOKEN):
        return jsonify(error="Unauthorized"), 401

    push(
        "Egg reported — Test Gym",
        "A 5-star raid egg has appeared.\n\n"
        "Hatches at 13:15 (20 min from now).\n"
        "Gym: Test Gym\n\n"
        "Tap to open the map.\n\n"
        "[SIMULATED TEST — not a real raid]",
        "high",
        ["egg"],
    )
    push(
        "Hatched: Mewtwo — Test Gym",
        "The 5-star egg hatched into Mewtwo.\n\n"
        "Raid ends around 13:45 (30 min from now).\n"
        "Gym: Test Gym\n\n"
        "Tap to open the map.\n\n"
        "[SIMULATED TEST — not a real raid]",
        "high",
        ["crossed_swords"],
    )
    return jsonify(ok=True, sent=["egg", "hatch"], simulated=True)


@app.get("/test")
def test_push():
    push("Test alert", "gym-watch is connected and can reach your phone.\n\nNothing else to do.", "default")
    return jsonify(ok=True, dry_run=DRY_RUN)


load_state()
threading.Thread(target=poller, daemon=True).start()
threading.Thread(target=keepalive, daemon=True).start()
