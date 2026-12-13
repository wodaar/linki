#!/usr/bin/env python3
"""
Link 369: monitor kanalu Kick (domyslnie tsxnine).

Jedno uruchomienie = jedno sprawdzenie. GitHub Actions odpala to co ~5 min.
  * zapisuje status kanalu (LIVE / OFFLINE) w tabeli channel_status
  * zapisuje kazdy stream w tabeli streams:
      - live_url : link master .m3u8 transmisji na zywo (dziala tylko w trakcie)
      - vod_url  : link master .m3u8 nagrania VOD (pojawia sie po streamie,
                   czasem juz w trakcie)

Zmienne srodowiskowe:
  SUPABASE_URL         https://<ref>.supabase.co
  SUPABASE_SECRET_KEY  klucz Secret (sb_secret_...) albo stary service_role
  KICK_CHANNEL         domyslnie tsxnine
"""
import os
import re
import sys
import time
from datetime import datetime, timezone

from curl_cffi import requests

CHANNEL = os.environ.get("KICK_CHANNEL", "tsxnine").strip().lower()
SB_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SB_KEY = os.environ["SUPABASE_SECRET_KEY"].strip()

kick = requests.Session(impersonate="chrome")
kick.headers.update({
    "Accept": "application/json",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
    "Referer": f"https://kick.com/{CHANNEL}",
})

sb = requests.Session()
sb.headers.update({"apikey": SB_KEY, "Content-Type": "application/json"})
if SB_KEY.startswith("eyJ"):  # stary klucz JWT
    sb.headers["Authorization"] = f"Bearer {SB_KEY}"

errors = []
T0 = time.time()
BUDGET_S = 150  # max czasu na szukanie linkow VOD w jednym uruchomieniu


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def kick_time(s):
    """Kick podaje czas UTC jako '2026-12-12 16:55:20' albo ISO."""
    if not s:
        return None
    s = str(s).replace("T", " ").replace("Z", "").split(".")[0]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def kick_get(url, tries=3):
    for i in range(tries):
        try:
            r = kick.get(url, timeout=20)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
            msg = f"Kick HTTP {r.status_code}: {url}"
        except Exception as e:
            msg = f"Kick blad: {url}: {e}"
        print(msg)
        time.sleep(2 + i * 3)
    errors.append(msg)
    return None


def sb_upsert(table, row, conflict):
    r = sb.post(
        f"{SB_URL}/rest/v1/{table}?on_conflict={conflict}",
        json=row,
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        timeout=20,
    )
    if r.status_code >= 300:
        print(f"Supabase {table} HTTP {r.status_code}: {r.text}")
        sys.exit(1)


def sb_existing(ids):
    if not ids:
        return {}
    q = ",".join(str(i) for i in ids)
    r = sb.get(f"{SB_URL}/rest/v1/streams?select=stream_id,vod_url&stream_id=in.({q})", timeout=20)
    if r.status_code >= 300:
        print(f"Supabase select HTTP {r.status_code}: {r.text}")
        sys.exit(1)
    return {x["stream_id"]: x for x in r.json()}


def first_category(obj):
    cats = obj.get("categories") or []
    if cats and isinstance(cats[0], dict):
        return cats[0].get("name")
    cat = obj.get("category")
    if isinstance(cat, dict):
        return cat.get("name")
    return None


def thumb_of(obj):
    t = obj.get("thumbnail")
    if isinstance(t, dict):
        return t.get("src") or t.get("url")
    return t if isinstance(t, str) else None


M3U8_RE = re.compile(r'https://[^"\'\s<>\\]+?/media/hls/master\.m3u8')


def vod_source(uuid):
    """Link master jest wpisany w kod strony VOD (kick.com/<kanal>/videos/<uuid>)."""
    url = f"https://kick.com/{CHANNEL}/videos/{uuid}"
    for i in range(2):
        if time.time() - T0 > BUDGET_S:
            return None
        try:
            t = time.time()
            r = kick.get(url, timeout=30, headers={"Accept": "text/html,application/xhtml+xml"})
            print(f"  strona VOD {uuid[:8]}: HTTP {r.status_code}, {time.time() - t:.1f} s")
            if r.status_code == 200:
                html = r.text.replace("\\/", "/")
                found = M3U8_RE.findall(html)
                if found:
                    return found[0]
                print(f"Brak linku master w stronie VOD {uuid}")
                return None
            if r.status_code == 404:
                return None
        except Exception as e:
            print(f"Kick blad: {url}: {e}")
        time.sleep(3)
    return None


def new_videos(channel_id):
    """Nowe API Kicka (to samo co strona): id nagran uzywane w linkach /videos/<id>."""
    if not channel_id:
        return {}
    d = kick_get(f"https://web.kick.com/api/v1/channels/{channel_id}/videos", tries=2)
    out = {}
    for v in (d or {}).get("data") or []:
        key = kick_time(v.get("start_time"))
        if key:
            out[key] = v
    return out


def main():
    ts = now_iso()

    # ---------- 1. status kanalu / live ----------
    ch = kick_get(f"https://kick.com/api/v2/channels/{CHANNEL}")
    live = None
    if ch:
        ls = ch.get("livestream") or {}
        if ls.get("is_live"):
            live = ls
            row = {
                "stream_id": ls.get("id"),
                "channel": CHANNEL,
                "title": ls.get("session_title"),
                "category": first_category(ls),
                "started_at": kick_time(ls.get("start_time") or ls.get("created_at")),
                "is_live": True,
                "thumbnail": thumb_of(ls),
                "updated_at": ts,
            }
            if ch.get("playback_url"):
                row["live_url"] = ch["playback_url"]
            if row["stream_id"]:
                sb_upsert("streams", row, "stream_id")
            print(f"LIVE: {row['title']} ({ls.get('viewer_count')} widzow)")
        else:
            print("OFFLINE")

    # ---------- 2. lista VOD + linki master ----------
    items = kick_get(f"https://kick.com/api/v2/channels/{CHANNEL}/videos") or []
    if isinstance(items, dict):
        items = items.get("data") or []
    ids = [it.get("id") for it in items if it.get("id")]
    have = sb_existing(ids)
    channel_id = (ch or {}).get("id") or next((it.get("channel_id") for it in items if it.get("channel_id")), None)
    newer = new_videos(channel_id)
    print(f"Streamow: {len(items)}, w nowym API: {len(newer)}")
    lookups = 0

    for it in items:
        sid = it.get("id")
        if not sid:
            continue
        video = it.get("video") or {}
        uuid = video.get("uuid")
        row = {
            "stream_id": sid,
            "channel": CHANNEL,
            "title": it.get("session_title"),
            "category": first_category(it),
            "started_at": kick_time(it.get("start_time") or it.get("created_at")),
            "is_live": bool(it.get("is_live")),
            "thumbnail": thumb_of(it),
            "updated_at": ts,
        }
        if it.get("duration"):
            row["duration_min"] = round(it["duration"] / 60000)
        nv = newer.get(row["started_at"]) or {}
        if nv.get("id"):
            uuid = nv["id"]
            thumb = (nv.get("thumbnail") or {}).get("src")
            if thumb:
                row["thumbnail"] = thumb
        if uuid:
            row["vod_uuid"] = uuid
            row["vod_page"] = f"https://kick.com/{CHANNEL}/videos/{uuid}"

        known = (have.get(sid) or {}).get("vod_url")
        src = it.get("source") or None
        if not known and not src and uuid and lookups < 25 and time.time() - T0 < BUDGET_S:
            lookups += 1
            src = vod_source(uuid)
        if src and src != known:
            row["vod_url"] = src
            row["vod_found_at"] = ts
            print(f"NOWY LINK VOD: {row['title']}\n  {src}")
        sb_upsert("streams", row, "stream_id")

    # ---------- 3. zapis statusu ----------
    status = {"channel": CHANNEL, "checked_at": ts}
    if ch is not None:
        status.update({
            "is_live": live is not None,
            "title": (live or {}).get("session_title"),
            "category": first_category(live or {}),
            "viewers": (live or {}).get("viewer_count"),
            "started_at": kick_time((live or {}).get("start_time")),
            "stream_id": (live or {}).get("id"),
            "thumbnail": thumb_of(live or {}),
            "live_url": ch.get("playback_url") if live else None,
            "last_ok_at": ts,
            "last_error": None,
        })
    else:
        status["last_error"] = "; ".join(errors)[:500] or "brak odpowiedzi z Kicka"
    sb_upsert("channel_status", status, "channel")

    if ch is None and not items:
        print("Kick nie odpowiada / blokuje:", status.get("last_error"))
        sys.exit(2)
    print("OK")


if __name__ == "__main__":
    main()
