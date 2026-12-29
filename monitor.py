#!/usr/bin/env python3
"""
Link 369: monitor kanalow Kick i Twitch.

Jedno uruchomienie = jedno sprawdzenie wszystkich kanalow z listy CHANNELS.
Odpalane przez GitHub Actions (budzik w Supabase co 3 min + harmonogram GitHuba).

Dla kazdego kanalu zapisuje:
  * channel_status : LIVE / OFFLINE, tytul, widzowie, link live
  * streams        : kazdy stream z linkiem master .m3u8 do nagrania (VOD)

Kanaly: CHANNELS = "platforma:login:nazwa_zakladki,..."
Zmienne: SUPABASE_URL, SUPABASE_SECRET_KEY, opcjonalnie CHANNELS.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from curl_cffi import requests

DEFAULT_CHANNELS = "kick:tsxnine:369,kick:mamm0n:mamm0n,twitch:eskyycs:eskyy,twitch:pafubiceps:pafu,twitch:abyzou:abyzou,twitch:xadrr:xad"
CHANNELS = []
for i, part in enumerate((os.environ.get("CHANNELS") or DEFAULT_CHANNELS).split(",")):
    bits = [b.strip() for b in part.strip().split(":")]
    if len(bits) >= 2 and bits[0] in ("kick", "twitch"):
        CHANNELS.append({"platform": bits[0], "login": bits[1].lower(),
                         "label": bits[2] if len(bits) > 2 and bits[2] else bits[1], "sort": i})

SB_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SB_KEY = os.environ["SUPABASE_SECRET_KEY"].strip()

http = requests.Session(impersonate="chrome")
http.headers.update({"Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8"})

sb = requests.Session()
sb.headers.update({"apikey": SB_KEY, "Content-Type": "application/json"})
if SB_KEY.startswith("eyJ"):  # stary klucz JWT
    sb.headers["Authorization"] = f"Bearer {SB_KEY}"

T0 = time.time()
TOTAL_BUDGET_S = 200      # caly przebieg
CHANNEL_LOOKUP_S = 70     # max czasu na szukanie linkow VOD na jeden kanal
TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # publiczny klient strony twitch.tv
M3U8_RE = re.compile(r'https://[^"\'\s<>\\]+?/media/hls/master\.m3u8')


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat() if dt else None


def parse_time(s):
    """Kick: '2026-12-12 16:55:20' (UTC), Twitch/nowe API: ISO z 'Z'."""
    if not s:
        return None
    s = str(s).replace("T", " ").replace("Z", "").split(".")[0].split("+")[0]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def over_budget():
    return time.time() - T0 > TOTAL_BUDGET_S


# ---------------- Supabase ----------------

def sb_upsert(table, row, conflict):
    r = sb.post(f"{SB_URL}/rest/v1/{table}?on_conflict={conflict}", json=row,
                headers={"Prefer": "resolution=merge-duplicates,return=minimal"}, timeout=20)
    if r.status_code >= 300:
        print(f"Supabase {table} HTTP {r.status_code}: {r.text}")
        sys.exit(1)


def sb_existing(channel, ids):
    if not ids:
        return {}
    q = ",".join(str(i) for i in ids)
    r = sb.get(f"{SB_URL}/rest/v1/streams?select=stream_id,vod_url,vod_expires_at"
               f"&channel=eq.{channel}&stream_id=in.({q})", timeout=20)
    if r.status_code >= 300:
        print(f"Supabase select HTTP {r.status_code}: {r.text}")
        sys.exit(1)
    return {x["stream_id"]: x for x in r.json()}


def save_status(ch, data):
    row = {"channel": ch["login"], "platform": ch["platform"], "label": ch["label"],
           "sort": ch["sort"], "checked_at": iso(now())}
    row.update(data)
    sb_upsert("channel_status", row, "channel")


# ---------------- Kick ----------------

def kick_json(url, ref, tries=3):
    last = None
    for i in range(tries):
        try:
            r = http.get(url, timeout=20, headers={"Accept": "application/json", "Referer": ref})
            if r.status_code == 200:
                return r.json(), None
            if r.status_code == 404:
                return None, None
            last = f"Kick HTTP {r.status_code}: {url}"
        except Exception as e:
            last = f"Kick blad: {url}: {e}"
        print(last)
        time.sleep(2 + i * 3)
    return None, last


def kick_vod_master(login, vod_id, started):
    """Link master jest wpisany w kod strony VOD (kick.com/<kanal>/videos/<id>)."""
    url = f"https://kick.com/{login}/videos/{vod_id}"
    for _ in range(2):
        if time.time() - started > CHANNEL_LOOKUP_S or over_budget():
            return None
        try:
            t = time.time()
            r = http.get(url, timeout=30, headers={"Accept": "text/html,application/xhtml+xml"})
            print(f"  strona VOD {vod_id[:8]}: HTTP {r.status_code}, {time.time() - t:.1f} s")
            if r.status_code == 200:
                found = M3U8_RE.findall(r.text.replace("\\/", "/"))
                return found[0] if found else None
            if r.status_code == 404:
                return None
        except Exception as e:
            print(f"  blad strony VOD {vod_id}: {e}")
        time.sleep(3)
    return None


def kick_category(obj):
    cats = obj.get("categories") or []
    if cats and isinstance(cats[0], dict):
        return cats[0].get("name")
    cat = obj.get("category")
    return cat.get("name") if isinstance(cat, dict) else None


def kick_thumb(obj):
    t = obj.get("thumbnail")
    if isinstance(t, dict):
        return t.get("src") or t.get("url")
    return t if isinstance(t, str) else None


def do_kick(ch):
    login = ch["login"]
    ref = f"https://kick.com/{login}"
    ts = iso(now())
    info, err = kick_json(f"https://kick.com/api/v2/channels/{login}", ref)
    live = None
    if info:
        ls = info.get("livestream") or {}
        if ls.get("is_live"):
            live = ls
            row = {"stream_id": ls.get("id"), "channel": login, "platform": "kick",
                   "title": ls.get("session_title"), "category": kick_category(ls),
                   "started_at": iso(parse_time(ls.get("start_time") or ls.get("created_at"))),
                   "is_live": True, "thumbnail": kick_thumb(ls), "updated_at": ts}
            if info.get("playback_url"):
                row["live_url"] = info["playback_url"]
            if row["stream_id"]:
                sb_upsert("streams", row, "channel,stream_id")
    print(f"[{ch['label']}] {'LIVE' if live else 'offline'}")

    items, err2 = kick_json(f"https://kick.com/api/v2/channels/{login}/videos", ref)
    items = items or []
    if isinstance(items, dict):
        items = items.get("data") or []
    channel_id = (info or {}).get("id") or next((it.get("channel_id") for it in items if it.get("channel_id")), None)
    newer = {}
    if channel_id:
        d, _ = kick_json(f"https://web.kick.com/api/v1/channels/{channel_id}/videos", ref, tries=2)
        for v in (d or {}).get("data") or []:
            key = parse_time(v.get("start_time"))
            if key:
                newer[iso(key)] = v

    have = sb_existing(login, [it.get("id") for it in items if it.get("id")])
    started = time.time()
    for it in items:
        sid = it.get("id")
        if not sid:
            continue
        row = {"stream_id": sid, "channel": login, "platform": "kick",
               "title": it.get("session_title"), "category": kick_category(it),
               "started_at": iso(parse_time(it.get("start_time") or it.get("created_at"))),
               "is_live": bool(it.get("is_live")), "thumbnail": kick_thumb(it), "updated_at": ts}
        if it.get("duration"):
            row["duration_min"] = round(it["duration"] / 60000)
        vod_id = (it.get("video") or {}).get("uuid")
        nv = newer.get(row["started_at"]) or {}
        if nv.get("id"):
            vod_id = nv["id"]
            if (nv.get("thumbnail") or {}).get("src"):
                row["thumbnail"] = nv["thumbnail"]["src"]
        if vod_id:
            row["vod_uuid"] = vod_id
            row["vod_page"] = f"https://kick.com/{login}/videos/{vod_id}"
        known = (have.get(sid) or {}).get("vod_url")
        if not known and vod_id:
            src = it.get("source") or kick_vod_master(login, vod_id, started)
            if src:
                row["vod_url"] = src
                row["vod_found_at"] = ts
                print(f"  NOWY LINK VOD: {row['title']}\n    {src}")
        sb_upsert("streams", row, "channel,stream_id")

    if info is None and not items:
        save_status(ch, {"last_error": (err or err2 or "brak odpowiedzi z Kicka")[:500]})
        return False
    save_status(ch, {
        "is_live": live is not None,
        "title": (live or {}).get("session_title"),
        "category": kick_category(live or {}),
        "viewers": (live or {}).get("viewer_count"),
        "started_at": iso(parse_time((live or {}).get("start_time"))),
        "stream_id": (live or {}).get("id"),
        "thumbnail": kick_thumb(live or {}),
        "live_url": info.get("playback_url") if (info and live) else None,
        "last_ok_at": ts, "last_error": None,
    })
    return True


# ---------------- Twitch ----------------

def twitch_gql(query, variables):
    for i in range(3):
        try:
            r = http.post("https://gql.twitch.tv/gql", timeout=20,
                          headers={"Client-ID": TWITCH_CLIENT_ID, "Content-Type": "text/plain;charset=UTF-8"},
                          data=json.dumps({"query": query, "variables": variables}))
            if r.status_code == 200:
                j = r.json()
                if j.get("errors"):
                    print(f"Twitch GQL bledy: {j['errors']}")
                return j.get("data"), None
            err = f"Twitch HTTP {r.status_code}"
        except Exception as e:
            err = f"Twitch blad: {e}"
        print(err)
        time.sleep(2 + i * 3)
    return None, err


PLAYBACK_PARAMS = '{platform:"web", playerBackend:"mediaplayer", playerType:"site"}'


def twitch_vod_master(vod_id):
    d, _ = twitch_gql(f'query($id:ID!){{ videoPlaybackAccessToken(id:$id, params:{PLAYBACK_PARAMS}){{ value signature }} }}',
                      {"id": str(vod_id)})
    t = (d or {}).get("videoPlaybackAccessToken")
    if not t:
        return None, None
    exp = datetime.fromtimestamp(json.loads(t["value"]).get("expires", 0), timezone.utc)
    url = (f"https://usher.ttvnw.net/vod/{vod_id}.m3u8?allow_source=true&allow_audio_only=true"
           f"&player=twitchweb&playlist_include_framerate=true&sig={t['signature']}&token={quote(t['value'], safe='')}")
    return url, exp


def twitch_live_master(login):
    d, _ = twitch_gql(f'query($l:String!){{ streamPlaybackAccessToken(channelName:$l, params:{PLAYBACK_PARAMS}){{ value signature }} }}',
                      {"l": login})
    t = (d or {}).get("streamPlaybackAccessToken")
    if not t:
        return None
    return (f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?allow_source=true&allow_audio_only=true"
            f"&player=twitchweb&playlist_include_framerate=true&sig={t['signature']}&token={quote(t['value'], safe='')}")


def do_twitch(ch):
    login = ch["login"]
    ts = now()
    q = """query($l:String!){ user(login:$l){ id login displayName
      stream{ id title viewersCount createdAt game{name} previewImageURL(width:640,height:360) archiveVideo{ id } }
      videos(first:30, type:ARCHIVE, sort:TIME){ edges{ node{ id title createdAt lengthSeconds status
        previewThumbnailURL(width:640,height:360) game{name} } } } } }"""
    d, err = twitch_gql(q, {"l": login})
    user = (d or {}).get("user")
    if not user:
        save_status(ch, {"last_error": (err or f"Twitch: brak kanalu {login}")[:500]})
        print(f"[{ch['label']}] blad: {err or 'brak kanalu'}")
        return False

    st = user.get("stream")
    live_url = twitch_live_master(login) if st else None
    live_vod = ((st or {}).get("archiveVideo") or {}).get("id")
    print(f"[{ch['label']}] {'LIVE' if st else 'offline'}")

    if st and not live_vod:  # kanal bez zapisywania VOD: zapisz chociaz stream z linkiem live
        sb_upsert("streams", {
            "stream_id": int(st["id"]), "channel": login, "platform": "twitch",
            "title": st.get("title"), "category": (st.get("game") or {}).get("name"),
            "started_at": iso(parse_time(st.get("createdAt"))), "is_live": True,
            "thumbnail": st.get("previewImageURL"), "live_url": live_url,
            "vod_page": f"https://www.twitch.tv/{login}", "updated_at": iso(ts)}, "channel,stream_id")

    vids = [e["node"] for e in ((user.get("videos") or {}).get("edges") or [])]
    have = sb_existing(login, [int(v["id"]) for v in vids])
    refresh_before = ts + timedelta(hours=8)
    refreshed = 0
    for v in vids:
        vid = int(v["id"])
        recording = v.get("status") == "RECORDING" or (live_vod and str(vid) == str(live_vod))
        row = {"stream_id": vid, "channel": login, "platform": "twitch",
               "title": v.get("title"), "category": (v.get("game") or {}).get("name"),
               "started_at": iso(parse_time(v.get("createdAt"))), "is_live": bool(recording),
               "thumbnail": v.get("previewThumbnailURL"),
               "duration_min": round((v.get("lengthSeconds") or 0) / 60) or None,
               "vod_uuid": str(vid), "vod_page": f"https://www.twitch.tv/videos/{vid}",
               "updated_at": iso(ts)}
        if recording and live_url:
            row["live_url"] = live_url
        old = have.get(vid) or {}
        exp_old = parse_time(old.get("vod_expires_at"))
        if (not old.get("vod_url") or not exp_old or exp_old < refresh_before) and refreshed < 12 and not over_budget():
            refreshed += 1
            url, exp = twitch_vod_master(vid)
            if url:
                row["vod_url"] = url
                row["vod_expires_at"] = iso(exp)
                if not old.get("vod_url"):
                    row["vod_found_at"] = iso(ts)
                    print(f"  NOWY LINK VOD: {row['title']}")
        sb_upsert("streams", row, "channel,stream_id")

    save_status(ch, {
        "is_live": st is not None,
        "title": (st or {}).get("title"),
        "category": ((st or {}).get("game") or {}).get("name"),
        "viewers": (st or {}).get("viewersCount"),
        "started_at": iso(parse_time((st or {}).get("createdAt"))),
        "stream_id": int(live_vod) if live_vod else (int(st["id"]) if st else None),
        "thumbnail": (st or {}).get("previewImageURL"),
        "live_url": live_url,
        "last_ok_at": iso(ts), "last_error": None,
    })
    return True


def main():
    ok = 0
    for ch in CHANNELS:
        if over_budget():
            print("Koniec czasu na ten przebieg")
            break
        try:
            ok += bool(do_kick(ch) if ch["platform"] == "kick" else do_twitch(ch))
        except SystemExit:
            raise
        except Exception as e:
            print(f"[{ch['label']}] wyjatek: {e}")
    print(f"OK: {ok}/{len(CHANNELS)} kanalow, {time.time() - T0:.0f} s")
    if ok == 0:
        sys.exit(2)


if __name__ == "__main__":
    main()
