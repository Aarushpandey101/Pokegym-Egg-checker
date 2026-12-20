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
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO
from typing import Any
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, jsonify, redirect, request
from PIL import Image, ImageDraw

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
CLOCK = os.getenv("CLOCK", "24").lower()
DRY_RUN = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
IMAGES = os.getenv("IMAGES", "1").lower() not in ("0", "false", "no")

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

BANNER_SIZE = (640, 360)
ICON_SIZE = (192, 192)
MAX_SRC_BYTES = 6 * 1024 * 1024

ALLOWED_IMG_HOSTS = (
    "googleusercontent.com",
    "googleapis.com",
    "nianticlabs.com",
    "scopely.com",
    "githubusercontent.com",
)

SPRITE_URL = (
    "https://raw.githubusercontent.com/PokeMiners/pogo_assets/master/"
    "Images/Pokemon/pokemon_icon_{dex:03d}_00.png"
)

app = Flask(__name__)

# --------------------------------------------------------------------- schema probing
# Gym fields, boss name and boss image are three independent unknowns. Probe
# them in order and keep whatever the API accepts; re-probe on poll errors.
GYM_CANDIDATES: list[list[str]] = [
    ["fortId", "imageUrl"],
    ["imageUrl"],
    ["fortId"],
    [],
]

BOSS_NAME_CANDIDATES: list[list[str]] = [
    ["bossName"],
    ["raidBossName"],
    ["pokemonName"],
    ["raidBoss { name }"],
    ["pokemon { name }"],
    [],
]

BOSS_IMG_CANDIDATES: list[list[str]] = [
    ["bossImageUrl"],
    ["raidImageUrl"],
    ["imageUrl"],
    ["bossImage"],
    ["bossSpriteUrl"],
    ["spriteUrl"],
    ["pokemonImageUrl"],
    [],
]

BOSS_PATHS = [
    ("bossName", None),
    ("raidBossName", None),
    ("pokemonName", None),
    ("raidBoss", "name"),
    ("pokemon", "name"),
]

BOSS_IMG_PATHS = [
    ("bossImageUrl", None),
    ("raidImageUrl", None),
    ("imageUrl", None),
    ("bossImage", None),
    ("bossSpriteUrl", None),
    ("spriteUrl", None),
    ("pokemonImageUrl", None),
    ("raidBoss", "imageUrl"),
    ("pokemon", "imageUrl"),
]

_active_gym: list[str] | None = None
_active_raid: list[str] | None = None
_probe_lock = threading.Lock()
_background_start_lock = threading.Lock()
_background_started = False

# --------------------------------------------------------------------- state
_lock = threading.Lock()
_state: dict[str, Any] = {"seen": {}, "last": None, "last_error": None, "last_raw": None}
_img_cache: dict[str, tuple[bytes, str]] = {}
_sprite_cache: dict[str, str] = {}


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
    fmt = "%-I:%M %p" if CLOCK in ("12", "12h") else "%H:%M"
    return dt.astimezone(timezone(timedelta(minutes=TZ_OFFSET_MIN))).strftime(fmt)


def human_gap(delta: timedelta) -> str:
    total = int(delta.total_seconds() // 60)
    if total <= 1:
        return "under a minute"
    if total < 60:
        return f"{total} min"
    return f"{total // 60} h {total % 60} min"


def ascii_safe(value: str) -> str:
    folded = (
        value.replace("\u2014", "-").replace("\u2013", "-")
        .replace("\u2018", "'").replace("\u2019", "'")
        .replace("\u201c", '"').replace("\u201d", '"')
    )
    return folded.encode("latin-1", "replace").decode("latin-1")


def tier_label(rating: str | None) -> tuple[int, str]:
    """Campfire encodes tiers oddly: 6 = Mega 4*, 7 = Mega 6*, >10 = Shadow."""
    try:
        value = int(rating or 0)
    except ValueError:
        return 0, "Unknown-tier"
    if value > 10:
        return value % 10, f"Shadow {value % 10}-star"
    if value == 6:
        return 4, "Mega 4-star"
    if value == 7:
        return 6, "Mega 6-star"
    return value, f"{value}-star"


def looks_like_egg(url: str) -> bool:
    tail = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1].lower()
    return "egg" in tail


_DEX_CACHE: dict[str, str] = {}


def _clean_species(name: str) -> str:
    base = name.lower().strip()
    base = re.sub(r"^(mega|shadow|primal|dynamax)\s+", "", base)
    base = re.sub(r"\s*\(.*?\)\s*$", "", base).strip()
    return base.replace(" ", "-").replace(".", "").replace("'", "")


def species_from_url(url: str) -> str:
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


def sprite_for_name(name: str) -> str:
    """Derive a sprite from the boss name via PokeAPI dex lookup."""
    key = _clean_species(name)
    if not key:
        return ""
    if key in _sprite_cache:
        return _sprite_cache[key]
    try:
        resp = requests.get(f"https://pokeapi.co/api/v2/pokemon/{quote(key)}", timeout=10)
        if resp.status_code != 200:
            return ""
        dex = resp.json().get("id")
        if not dex:
            return ""
        url = SPRITE_URL.format(dex=int(dex))
        if len(_sprite_cache) > 120:
            _sprite_cache.clear()
        _sprite_cache[key] = url
        return url
    except Exception:
        return ""


def _extract(raid: dict, paths: list[tuple[str, str | None]]) -> str:
    for key, sub in paths:
        value = raid.get(key)
        if isinstance(value, dict):
            value = value.get(sub) if sub else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def extract_boss(raid: dict) -> str:
    return _extract(raid, BOSS_PATHS)


def extract_boss_image(raid: dict, boss_name: str = "") -> str:
    found = _extract(raid, BOSS_IMG_PATHS)
    if found and not looks_like_egg(found):
        return found
    egg = raid.get("eggImageUrl") or ""
    if egg and not looks_like_egg(egg):
        return egg
    return sprite_for_name(boss_name)


# --------------------------------------------------------------------- images
def base_url() -> str:
    return (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")


def img_url(kind: str, src: str, ext: str) -> str:
    base = base_url()
    if not base or not src or not IMAGES:
        return ""
    return f"{base}/img/{kind}.{ext}?u={quote(src, safe='')}"


def host_ok(url: str) -> bool:
    if not url.startswith("https://"):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_IMG_HOSTS)


def _fetch_bytes(url: str) -> bytes:
    resp = requests.get(url, timeout=15, headers={"user-agent": "gym-watch/1.5"}, stream=True)
    resp.raise_for_status()
    chunks, total = [], 0
    for chunk in resp.iter_content(65536):
        total += len(chunk)
        if total > MAX_SRC_BYTES:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _cover_crop(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    tw, th = size
    scale = max(tw / im.width, th / im.height)
    im = im.resize(
        (max(tw, int(im.width * scale) + 1), max(th, int(im.height * scale) + 1)),
        Image.LANCZOS,
    )
    left = (im.width - tw) // 2
    top = (im.height - th) // 2
    return im.crop((left, top, left + tw, top + th))


def make_banner(url: str) -> tuple[bytes, str]:
    with Image.open(BytesIO(_fetch_bytes(url))) as im:
        im = _cover_crop(im.convert("RGB"), BANNER_SIZE)
        out = BytesIO()
        im.save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue(), "image/jpeg"


def make_icon(url: str) -> tuple[bytes, str]:
    with Image.open(BytesIO(_fetch_bytes(url))) as im:
        im = im.convert("RGBA")
        im.thumbnail(ICON_SIZE, Image.LANCZOS)
        out = BytesIO()
        im.save(out, "PNG", optimize=True)
    return out.getvalue(), "image/png"


def make_boss_card(url: str) -> tuple[bytes, str]:
    """Sprite centred on a dark gradient card — reads as a raid card, not a sticker."""
    with Image.open(BytesIO(_fetch_bytes(url))) as sprite:
        sprite = sprite.convert("RGBA")
    w, h = BANNER_SIZE
    card = Image.new("RGB", BANNER_SIZE, (18, 20, 26))
    draw = ImageDraw.Draw(card)
    top, bot = (38, 42, 54), (14, 15, 19)
    for y in range(h):
        t = y / (h - 1)
        draw.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    sprite.thumbnail((int(h * 0.82), int(h * 0.82)), Image.LANCZOS)
    card.paste(sprite, ((w - sprite.width) // 2, (h - sprite.height) // 2), sprite)
    out = BytesIO()
    card.save(out, "JPEG", quality=86, optimize=True)
    return out.getvalue(), "image/jpeg"


BUILDERS = {"gym": make_banner, "icon": make_icon, "boss": make_boss_card}


def _serve(kind: str, src: str) -> Response:
    builder = BUILDERS[kind]
    if not src:
        return Response("", status=404)
    if not host_ok(src):
        return Response("bad host", status=400)
    cache_key = f"{kind}:{src}"
    cached = _img_cache.get(cache_key)
    if cached:
        return Response(cached[0], mimetype=cached[1],
                        headers={"Cache-Control": "public, max-age=86400"})
    try:
        data, ctype = builder(src)
    except Exception as exc:
        log.warning("image render failed (%s): %s", kind, exc)
        return redirect(src)
    if len(_img_cache) > 80:
        _img_cache.clear()
    _img_cache[cache_key] = (data, ctype)
    return Response(data, mimetype=ctype, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/img/gym.jpg")
def gym_image():
    return _serve("gym", request.args.get("u", ""))


@app.get("/img/icon.png")
def icon_image():
    return _serve("icon", request.args.get("u", ""))


@app.get("/img/boss.jpg")
def boss_image():
    return _serve("boss", request.args.get("u", ""))


# --------------------------------------------------------------------- push
def push_ntfy(title: str, body: str, priority: str, tags: list[str] | None,
              banner: str = "", icon: str = "") -> None:
    payload: dict[str, Any] = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": body,
        "priority": PRIORITIES.get(priority, 3),
        "click": MAP_LINK,
    }
    if tags:
        payload["tags"] = tags
    if banner:
        payload["attach"] = banner
    if icon:
        payload["icon"] = icon

    resp = requests.post(f"{NTFY_SERVER}/", json=payload, timeout=15)
    if resp.status_code >= 400:
        headers = {"Title": ascii_safe(title), "Priority": str(PRIORITIES.get(priority, 3)), "Click": MAP_LINK}
        if banner:
            headers["Attach"] = banner
        if icon:
            headers["Icon"] = icon
        legacy = requests.post(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=body.encode("utf-8"),
                               headers=headers, timeout=15)
        legacy.raise_for_status()


def push(title: str, body: str, priority: str = "default", tags: list[str] | None = None,
         banner: str = "", icon: str = "") -> None:
    if DRY_RUN:
        log.info("[dry-run] %s | %s | img=%s", title, body.replace("\n", " / "), bool(banner or icon))
        return

    attempted: list[str] = []
    delivered: list[str] = []

    if NTFY_TOPIC:
        attempted.append("ntfy")
        try:
            push_ntfy(title, body, priority, tags, banner, icon)
            delivered.append("ntfy")
        except Exception as exc:
            log.warning("ntfy push failed: %s", exc)

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        attempted.append("telegram")
        try:
            if banner:
                resp = requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
                    json={"chat_id": TELEGRAM_CHAT_ID, "photo": banner, "caption": f"{title}\n\n{body}"},
                    timeout=20,
                )
            else:
                resp = requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                    json={"chat_id": TELEGRAM_CHAT_ID, "text": f"{title}\n\n{body}\n\n{MAP_LINK}",
                          "disable_web_page_preview": True},
                    timeout=15,
                )
            resp.raise_for_status()
            delivered.append("telegram")
        except Exception as exc:
            log.warning("telegram push failed: %s", exc)

    if SMTP_HOST and MAIL_TO and SMTP_USER:
        attempted.append("email")
        try:
            msg = MIMEMultipart()
            msg["Subject"] = title
            msg["From"] = SMTP_USER
            msg["To"] = MAIL_TO
            msg.attach(MIMEText(f"{body}\n\n{MAP_LINK}", "plain", "utf-8"))
            if banner:
                try:
                    img = MIMEImage(_fetch_bytes(banner), _subtype="jpeg")
                    img.add_header("Content-Disposition", "inline", filename="gym.jpg")
                    msg.attach(img)
                except Exception as exc:
                    log.warning("email image failed: %s", exc)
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
                WEBHOOK_URL,
                json={"title": title, "body": body, "url": MAP_LINK, "image": banner, "icon": icon},
                timeout=15,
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
def build_query(gym_extra: list[str], raid_extra: list[str]) -> str:
    g = (" " + " ".join(gym_extra)) if gym_extra else ""
    r = (" " + " ".join(raid_extra)) if raid_extra else ""
    return (
        "query GymWatch($input: RealityChannelMapObjectsInLatLngBoundsInput!) {\n"
        " realityChannelMapObjectsInLatLngBounds(input: $input) {\n"
        f"  pgoGym {{ name location {{ latitude longitude }}{g}\n"
        f"   raid {{ rating hatchTime eggImageUrl{r} }}\n"
        "  }\n"
        " }\n"
        "}"
    )
def gql(gym_extra: list[str], raid_extra: list[str]) -> dict:
    payload = {
        "sources": [{"name": "PGO", "dropTypes": ["PGO_GYM"]}],
        "realityChannelId": REALITY_CHANNEL_ID,
        "bounds": bounds_for(TARGET_LAT, TARGET_LNG, RADIUS_M),
    }
    resp = requests.post(
        GRAPHQL_URL,
        json={"query": build_query(gym_extra, raid_extra), "variables": {"input": payload}},
        headers={
            "content-type": "application/json",
            "user-agent": "gym-watch/1.5",
            "origin": "https://pokemongo.com",
            "referer": "https://pokemongo.com/",
        },
        timeout=25,
    )
    body = resp.json()
    if body.get("errors") and not body.get("data"):
        raise RuntimeError(str(body["errors"])[:300])
    return body


def probe_schema(force: bool = False) -> tuple[list[str], list[str]]:
    global _active_gym, _active_raid
    with _probe_lock:
        if _active_gym is not None and _active_raid is not None and not force:
            return _active_gym, _active_raid

        gym_extra: list[str] = []
        for candidate in GYM_CANDIDATES:
            try:
                gql(candidate, [])
            except Exception:
                continue
            gym_extra = candidate
            break
        log.info("schema: gym fields %s", gym_extra or "(none)")

        name_extra: list[str] = []
        for candidate in BOSS_NAME_CANDIDATES:
            try:
                gql(gym_extra, candidate)
            except Exception:
                continue
            name_extra = candidate
            break
        log.info("schema: boss name fields %s", name_extra or "(none)")

        img_extra: list[str] = []
        for candidate in BOSS_IMG_CANDIDATES:
            try:
                gql(gym_extra, name_extra + candidate)
            except Exception:
                continue
            img_extra = candidate
            break
        log.info("schema: boss image fields %s", img_extra or "(none — will derive from name)")

        _active_gym = gym_extra
        _active_raid = name_extra + [f for f in img_extra if f not in name_extra]
        return _active_gym, _active_raid


def fetch_gyms() -> tuple[list[dict], Any]:
    gym_extra, raid_extra = probe_schema()
    try:
        body = gql(gym_extra, raid_extra)
    except Exception:
        gym_extra, raid_extra = probe_schema(force=True)
        body = gql(gym_extra, raid_extra)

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
                "image": gym.get("imageUrl") or "",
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

    result["gym"] = {"id": gym["id"], "name": gym["name"], "matched_by_id": bool(gym["id"])}
    raid = gym.get("raid")
    banner = img_url("gym", gym.get("image") or "", "jpg")

    with _lock:
        seen = _state["seen"]

        if not raid:
            seen.pop(gym["id"] or gym["name"], None)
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
        tier, tier_text = tier_label(raid.get("rating"))
        boss = extract_boss(raid)

        key = f"{gym['id'] or gym['name']}:{hatch_iso}"
        record = seen.setdefault(key, {"egg": False, "hatch": False})

        if hatch > now and not record["egg"]:
            record["egg"] = True
            if tier >= MIN_TIER and within_active_hours():
                body = (
                    f"A {tier_text} egg has appeared. "
                    f"Hatches at {hhmm(hatch)}, {human_gap(hatch - now)} from now."
                )
                push(f"Egg reported — {gym['name']}", body,
                     "high" if tier >= 5 else "default", ["egg"],
                     banner, img_url("icon", raid.get("eggImageUrl") or "", "png"))
                result["events"].append("egg")

        if hatch <= now and not record["hatch"]:
            record["hatch"] = True
            if within_active_hours():
                if not boss:
                    boss = species_from_url(raid.get("eggImageUrl") or "")
                species = boss or f"an unidentified {tier_text} boss"
                ends = hatch + timedelta(minutes=RAID_LENGTH_MIN)
                body = f"The {tier_text} egg hatched into {species}. Raid ends {hhmm(ends)}."
                boss_img = extract_boss_image(raid, boss)
                result["boss_image"] = boss_img or None
                card = img_url("boss", boss_img, "jpg") or banner
                icon = img_url("icon", boss_img, "png") or img_url("icon", raid.get("eggImageUrl") or "", "png")
                display_boss = f"Shadow {boss}" if boss and tier_text.startswith("Shadow") else boss
                push(f"Hatched: {display_boss or 'boss'} — {gym['name']}", body, "high",
                     ["crossed_swords"], card, icon)
                result["events"].append("hatch")

        cutoff = now - timedelta(hours=3)
        for k in list(seen):
            ts = parse_ts(k.split(":", 1)[-1])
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


def start_background_tasks() -> None:
    """Start background services once, after the web app receives its first request."""
    global _background_started
    with _background_start_lock:
        if _background_started:
            return
        _background_started = True
        threading.Thread(target=poller, name="gym-poller", daemon=True).start()
        threading.Thread(target=keepalive, name="keepalive", daemon=True).start()


@app.before_request
def ensure_background_tasks():
    start_background_tasks()


# --------------------------------------------------------------------- routes
@app.get("/")
@app.get("/healthz")
def healthz():
    # Keep platform health checks fast and independent of external API availability.
    return jsonify(
        ok=True,
        gym=GYM_ID,
        target=[TARGET_LAT, TARGET_LNG],
        schema={"gym": _active_gym, "raid": _active_raid},
        dry_run=DRY_RUN,
        images=IMAGES,
        base=base_url() or None,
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
    return jsonify(raw=_state.get("last_raw"), schema={"gym": _active_gym, "raid": _active_raid})


@app.post("/test-notifications")
def test_notifications():
    supplied = request.headers.get("X-Test-Token", "")
    if not TEST_NOTIFICATION_TOKEN:
        return jsonify(error="TEST_NOTIFICATION_TOKEN is not configured"), 503
    if not hmac.compare_digest(supplied, TEST_NOTIFICATION_TOKEN):
        return jsonify(error="Unauthorized"), 401

    gyms, _ = fetch_gyms()
    gym = pick_target(gyms) or {"id": GYM_ID, "name": GYM_NAME or "Test Gym", "image": "", "raid": {}}
    raid = gym.get("raid") or {}
    boss = extract_boss(raid) or "Dialga"
    boss_img = extract_boss_image(raid, boss)
    banner = img_url("gym", gym.get("image") or "", "jpg")
    icon = img_url("icon", raid.get("eggImageUrl") or "", "png")
    card = img_url("boss", boss_img, "jpg") or banner

    push(f"Egg reported — {gym['name']}",
         "A 5-star egg has appeared. Hatches at 13:15, 20 min from now.\n[SIMULATED]",
         "high", ["egg"], banner, icon)
    push(f"Hatched: {boss} — {gym['name']}",
         f"The 5-star egg hatched into {boss}. Raid ends 13:45.\n[SIMULATED]",
         "high", ["crossed_swords"], card, img_url("icon", boss_img, "png") or icon)
    return jsonify(ok=True, simulated=True, boss=boss, boss_img=boss_img or None,
                   banner=bool(banner), card=bool(card))


@app.get("/test")
def test_push():
    push("Test alert", "gym-watch is connected and can reach your phone.", "default")
    return jsonify(ok=True, dry_run=DRY_RUN)


load_state()
