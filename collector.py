#!/usr/bin/env python3
"""Log arrivals and departures at KARB and KYIP from the free adsb.lol API.

Run every few minutes (GitHub Actions cron). Each run:
  1. asks adsb.lol for every aircraft within a few miles of each airport and logs
     planes that are on the ground, landing or taking off (de-duplicated per visit);
  2. follows each departed plane by its transponder code until it lands, then
     records the nearest airport as its destination;
  3. about once an hour, asks OpenSky Network for its estimated origin of each
     arrival (OpenSky publishes these in batches, so they can take hours to appear).

Output: data/flights.json (newest first, last 30 days) and data/state.json.
"""
import hashlib
import hmac
import json
import secrets
import math
import os
import sys
import time
import urllib.parse
import urllib.error
import urllib.request

import categories

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
FLIGHTS = os.path.join(DATA, "flights.json")
STATE = os.path.join(DATA, "state.json")
AIRPORT_DB = os.path.join(DATA, "airports.json")

AIRPORTS = {
    "KARB": {"name": "Ann Arbor Municipal", "lat": 42.2230, "lon": -83.7456, "elev": 839},
    "KYIP": {"name": "Willow Run (Ypsilanti)", "lat": 42.2379, "lon": -83.5304, "elev": 716},
}
RADIUS_NM = 6
CLOSE_NM = 4.5
MAX_AGL = 2500
DEDUP_SEC = 45 * 60
KEEP_DAYS = 30
TRACK_MAX_SEC = 10 * 3600       # stop following a departure after this long
LOST_LOW_FT = 5000              # if a plane vanishes below this, it probably landed nearby
LANDED_NM = 6                   # nearest airport must be within this to count as the destination
OPENSKY_EVERY = 3600
WIDE_NM = 250                   # watch every plane within this radius to learn where arrivals took off
TRAIL_KEEP_SEC = 12 * 3600
LOW_FT = 3500                   # below this (MSL) and near a field = on approach or just departed
LOW_FIELD_NM = 4

BIZJETS = {
    "C25A", "C25B", "C25C", "C25M", "C500", "C501", "C510", "C525", "C526", "C550", "C551",
    "C55B", "C560", "C56X", "C650", "C680", "C68A", "C700", "C750", "E50P", "E55P", "E545",
    "E550", "E135", "LJ31", "LJ35", "LJ40", "LJ45", "LJ55", "LJ60", "LJ70", "LJ75", "GLF2",
    "GLF3", "GLF4", "GLF5", "GLF6", "GA5C", "GA6C", "GA7C", "GA8C", "G150", "G280", "GALX",
    "ASTR", "CL30", "CL35", "CL60", "GL5T", "GL7T", "GLEX", "F2TH", "F900", "FA10", "FA20",
    "FA50", "FA6X", "FA7X", "FA8X", "H25A", "H25B", "H25C", "HA4T", "PRM1", "BE40", "HDJT",
    "PC24", "SF50", "EA50", "WW24",
}
UA = {"User-Agent": "flight-watch-collector/1.1 (+github pages project)"}


BACKOFF = {"until": 0}


def get_json(url, headers=None, timeout=30, tries=3):
    if "adsb.lol" in url and time.time() < BACKOFF["until"]:
        raise RuntimeError("paused after rate limit")
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and "adsb.lol" in url:
                BACKOFF["until"] = time.time() + 45
            raise
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def nm(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 3440.065 * 2 * math.asin(math.sqrt(a))


_DB = None


def airport_db():
    global _DB
    if _DB is None:
        _DB = {a[0]: a for a in load(AIRPORT_DB, [])}
    return _DB


def nearest_airport(lat, lon, max_nm=LANDED_NM):
    best, bd = None, max_nm
    for a in airport_db().values():
        if abs(a[4] - lat) > 0.5:
            continue
        d = nm(lat, lon, a[4], a[5])
        # prefer bigger fields when two are about equally close
        d_adj = d - (0.8 if a[6] in "ml" else 0)
        if d_adj < bd:
            best, bd = a, d_adj
    return best


def field_low(lat, lon, alt, gs, max_nm=3):
    """The airport a plane is on, or just above (under ~1,200 ft over the field and slow), else None."""
    if alt == "ground":
        return nearest_airport(lat, lon, max_nm)
    if not isinstance(alt, (int, float)) or (gs or 999) > 170:
        return None
    a = nearest_airport(lat, lon, max_nm)
    if a and alt - (a[7] if len(a) > 7 else 0) < 1200:
        return a
    return None


def place(code):
    a = airport_db().get(code)
    if not a:
        return {"code": code}
    return {"code": a[0], "name": a[1], "city": a[2], "region": a[3], "lat": a[4], "lon": a[5]}


def classify(ac, ap):
    dst = ac.get("dst")
    if dst is None or dst > CLOSE_NM:
        return None
    alt = ac.get("alt_baro")
    if alt == "ground":
        return "ground", 0
    if not isinstance(alt, (int, float)):
        return None
    agl = alt - ap["elev"]
    if agl > MAX_AGL:
        return None
    rate = ac.get("baro_rate", ac.get("geom_rate")) or 0
    if rate <= -150:
        return "arrival", agl
    if rate >= 150:
        return "departure", agl
    return ("arrival" if agl < 1200 else None), agl


def poll_airports(now, events, by_id, state, errors):
    seen = state.setdefault("seen", {})
    track = state.setdefault("track", {})
    for code, ap in AIRPORTS.items():
        try:
            resp = get_json(f"https://api.adsb.lol/v2/point/{ap['lat']}/{ap['lon']}/{RADIUS_NM}")
        except Exception as exc:
            errors.append(f"{code}: {exc}")
            continue
        for ac in resp.get("ac", []):
            hit = classify(ac, ap)
            if not hit or not hit[0]:
                continue
            kind, agl = hit
            hexid = ac.get("hex", "").lower()
            key = f"{code}|{hexid}"
            prev = seen.get(key)
            typ = (ac.get("t") or "").upper()
            row = {
                "airport": code, "hex": hexid,
                "reg": (ac.get("r") or "").strip(),
                "callsign": (ac.get("flight") or "").strip(),
                "type": typ, "desc": ac.get("desc") or "", "owner": ac.get("ownOp") or "",
                "jet": typ in BIZJETS,
                "hidden": hexid.startswith("~") or not ac.get("r"),
                "pia": bool((ac.get("dbFlags") or 0) & 8),
            }
            if prev and now - prev["t"] < DEDUP_SEC and prev["id"] in by_id:
                ev = by_id[prev["id"]]
                if ev["kind"] == "ground" and kind == "departure":
                    ev["kind"] = "departure"
                    ev["time"] = now
                if ev["kind"] == "departure" and not hexid.startswith("~"):
                    track[hexid] = {"id": ev["id"], "since": ev["time"]}
                ev["last_seen"] = now
                for k in ("reg", "callsign", "type", "desc", "owner"):
                    if ev.get("pia") and k in ("reg", "callsign", "owner"):
                        continue
                    if not ev.get(k) and row[k]:
                        ev[k] = row[k]
                prev["t"] = now
                continue
            pub = tok(hexid) if row["pia"] and not hexid.startswith("~") else hexid
            if pub != hexid:
                row.update(hex=pub, reg="", callsign="", owner="", hidden=True)
            ev = dict(row, id=f"{code}-{pub}-{now}", kind=kind, time=now, last_seen=now)
            events.append(ev)
            by_id[ev["id"]] = ev
            seen[key] = {"t": now, "id": ev["id"]}
            if kind == "departure" and not hexid.startswith("~"):
                track[hexid] = {"id": ev["id"], "since": now}


def follow_departures(now, by_id, state, errors):
    """Look up each departed plane; when it lands (or vanishes low), record where."""
    track = state.setdefault("track", {})
    items = sorted(track.items(), key=lambda kv: kv[1].get("checked", 0))[:3]
    for hexid, t in items:
        t["checked"] = now
        ev = by_id.get(t["id"])
        if not ev or ev.get("other") or ev.get("local"):
            track.pop(hexid, None)
            continue
        try:
            ac = (get_json(f"https://api.adsb.lol/v2/icao/{hexid}").get("ac") or [None])[0]
        except Exception as exc:
            errors.append(f"track {hexid}: {exc}")
            continue
        if ac and ac.get("lat") is not None:
            alt = ac.get("alt_baro")
            t["last"] = [ac["lat"], ac["lon"], 0 if alt == "ground" else alt, now]
            # still near home right after takeoff: keep waiting
            if nm(ac["lat"], ac["lon"], AIRPORTS[ev["airport"]]["lat"], AIRPORTS[ev["airport"]]["lon"]) < 8 and now - t["since"] < 1800:
                continue
            a = field_low(ac["lat"], ac["lon"], alt, ac.get("gs"))
            if a:
                if a[0] != ev["airport"] and a[0] not in AIRPORTS:
                    ev["other"] = place(a[0])
                    ev["other_time"] = now
                    track.pop(hexid)
                elif a and a[0] in AIRPORTS and now - t["since"] > 900:
                    ev["local"] = True
                    track.pop(hexid)
            continue
        last = t.get("last")
        if last and isinstance(last[2], (int, float)) and last[2] < LOST_LOW_FT and now - last[3] > 900:
            a = nearest_airport(last[0], last[1], 8)
            if a and a[0] != ev["airport"]:
                ev["other"] = place(a[0])
                ev["other_time"] = last[3]
                ev["other_guess"] = True
            track.pop(hexid)
        elif last and isinstance(last[2], (int, float)) and now - last[3] > 900:
            # vanished at altitude: left coverage; record the direction it was heading
            h = AIRPORTS[ev["airport"]]
            if nm(h["lat"], h["lon"], last[0], last[1]) > 40:
                ev["to_dir"] = bearing_word(h["lat"], h["lon"], last[0], last[1])
                ev["exit"] = {"lat": round(last[0], 3), "lon": round(last[1], 3)}
            if now - t["since"] > TRACK_MAX_SEC:
                track.pop(hexid)
        elif now - t["since"] > TRACK_MAX_SEC:
            track.pop(hexid)


def bearing_word(lat1, lon1, lat2, lon2):
    """Compass direction of point 2 as seen from point 1."""
    p = math.pi / 180
    y = math.sin((lon2 - lon1) * p) * math.cos(lat2 * p)
    x = math.cos(lat1 * p) * math.sin(lat2 * p) - math.sin(lat1 * p) * math.cos(lat2 * p) * math.cos((lon2 - lon1) * p)
    b = (math.degrees(math.atan2(y, x)) + 360) % 360
    return ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"][int((b + 22.5) // 45) % 8]


def note_ac(trail, ac, now):
    """Remember where we first saw a plane and the last airport it was on or near the ground at."""
    hexid = (ac.get("hex") or "").lower()
    lat, lon, alt = ac.get("lat"), ac.get("lon"), ac.get("alt_baro")
    if not hexid or lat is None:
        return
    tr = trail.get(hexid)
    if tr is None:
        tr = trail[hexid] = {"first": [round(lat, 3), round(lon, 3), alt if isinstance(alt, (int, float)) else 0, now]}
    # what the plane has done since it was last on the ground: how far from Ann Arbor it got,
    # and whether it dropped out of view for a while (left our area or flew out of coverage)
    sm = tr.setdefault("since", {"far": 0, "gap": False})
    if tr.get("t") and now - tr["t"] > 1800:
        sm["gap"] = True
    sm["far"] = max(sm["far"], round(nm(lat, lon, AIRPORTS["KARB"]["lat"], AIRPORTS["KARB"]["lon"])))
    tr["t"] = now
    if tr.get("first") and len(tr["first"]) < 5:
        tr["first"].append(ac.get("baro_rate") or 0)
    a = field_low(lat, lon, alt, ac.get("gs"))
    rate = ac.get("baro_rate") or 0
    if not a and isinstance(alt, (int, float)) and rate > 500:
        # caught climbing out: low and close to a field it is going up from counts as having left it
        n = nearest_airport(lat, lon, 8)
        if n and alt - (n[7] if len(n) > 7 else 0) < 4000:
            a = n
    if a:
        prev = tr.get("low")
        if not prev or prev[0] != a[0] or now - prev[2] > 600:
            tr["leg"] = dict(sm)       # the flight that just ended
        tr["since"] = {"far": 0, "gap": False}
        if not prev or prev[0] != a[0]:
            tr["low"] = [a[0], now, now]
        else:
            prev[2] = now


def wide_scan(now, state, errors):
    """Every plane within WIDE_NM of Ann Arbor, every cycle."""
    trail = state.setdefault("trail", {})
    c = AIRPORTS["KARB"]
    try:
        resp = get_json(f"https://api.adsb.lol/v2/point/{c['lat']}/{c['lon']}/{WIDE_NM}", timeout=60)
    except Exception as exc:
        errors.append(f"wide scan: {exc}")
        return
    for ac in resp.get("ac", []):
        note_ac(trail, ac, now)
    for k in [k for k, v in trail.items() if now - v["t"] > TRAIL_KEEP_SEC]:
        trail.pop(k)


NATIONAL_TYPES = sorted(BIZJETS | {"PC12", "B350", "BE20", "B190", "C208", "B737", "B738", "A320", "CRJ2", "E145"})
TYPES_PER_CYCLE = 2


def national_scan(now, state, errors):
    """Business jets and charter types anywhere in the country, a few types per cycle, so a jet
    that left Miami is already known to have been on the ground there before it reaches Michigan."""
    trail = state.setdefault("trail", {})
    i = state.get("type_i", 0) % len(NATIONAL_TYPES)
    batch = (NATIONAL_TYPES + NATIONAL_TYPES)[i:i + TYPES_PER_CYCLE]
    state["type_i"] = (i + TYPES_PER_CYCLE) % len(NATIONAL_TYPES)
    fails = 0
    for typ in batch:
        try:
            resp = get_json(f"https://api.adsb.lol/v2/type/{typ}", timeout=30, tries=2)
        except Exception:
            fails += 1
            continue
        for ac in resp.get("ac", []):
            note_ac(trail, ac, now)
    if fails > len(batch) // 2:
        errors.append(f"national scan: {fails}/{len(batch)} type lookups failed")


def assign_origins(now, events, state):
    """Fill in where each arrival came from, using the wide-area trail."""
    trail = state.get("trail", {})
    for e in events:
        if e["kind"] not in ("arrival", "ground") or e.get("other") or e.get("local") or now - e["time"] > 3 * 3600:
            continue
        tr = trail.get(real_hex(e["hex"], state))
        if not tr:
            continue
        hist = tr.get("hist", [])
        # fields it was low at before this arrival (excluding the arrival field itself)
        before = [h for h in hist if h[0] not in AIRPORTS and h[2] < e["time"] - (300 if e["kind"] == "arrival" else 0)]
        if before:
            e["other"] = place(before[-1][0])
            e["other_time"] = before[-1][2]
            e["other_src"] = "tracked"
            continue
        leg = tr.get("leg")
        if (e["kind"] == "arrival" and any(h[0] in AIRPORTS and h[1] < e["time"] - 600 for h in hist)
                and leg and leg["far"] < 150 and not leg["gap"]
                and any(g["hex"] == e["hex"] and g["kind"] == "departure" and g["airport"] in AIRPORTS
                        and e["time"] - 6 * 3600 < g["time"] < e["time"] for g in events)):
            e["local"] = True       # we saw it take off from here, stay nearby and come back: a local flight
            continue
        first = tr.get("first")
        if e["kind"] == "arrival" and first and first[3] < e["time"] - 300 and isinstance(first[2], (int, float)):
            # first seen climbing out not far above a field: that field is almost certainly where it took off
            near = nearest_airport(first[0], first[1], 12)
            climbing = len(first) > 4 and first[4] > 300
            if near and near[0] not in AIRPORTS and climbing and first[2] - (near[7] if len(near) > 7 else 0) < 6000:
                e["other"] = place(near[0])
                e["other_time"] = first[3]
                e["other_guess"] = True

def update_low_history(state):
    """Turn each plane's 'low' marker into a short history of fields it touched."""
    for tr in state.get("trail", {}).values():
        low = tr.get("low")
        if not low:
            continue
        hist = tr.setdefault("hist", [])
        if hist and hist[-1][0] == low[0] and hist[-1][1] == low[1]:
            hist[-1][2] = low[2]
        else:
            hist.append(list(low))
        del hist[:-6]


def opensky_origins(now, events, state, errors):
    """Fill in where arrivals came from (and missing destinations) using OpenSky's flight table."""
    if now - state.get("opensky_t", 0) < OPENSKY_EVERY:
        return
    state["opensky_t"] = now
    need = [e for e in events if now - e["time"] < 2 * 86400 and not e.get("other") and e["kind"] in ("arrival", "departure")]
    if not need:
        return
    headers = {}
    cid, secret = os.environ.get("OPENSKY_CLIENT_ID"), os.environ.get("OPENSKY_CLIENT_SECRET")
    if cid and secret:
        try:
            body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cid, "client_secret": secret}).encode()
            req = urllib.request.Request("https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token", data=body, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                headers["Authorization"] = "Bearer " + json.load(r)["access_token"]
        except Exception as exc:
            errors.append(f"opensky auth: {exc}")
    begin, end = now - 2 * 86400, now
    for code in AIRPORTS:
        for kind, path, field in (("arrival", "arrival", "estDepartureAirport"), ("departure", "departure", "estArrivalAirport")):
            todo = [e for e in need if e["airport"] == code and e["kind"] == kind]
            if not todo:
                continue
            try:
                rows = get_json(f"https://opensky-network.org/api/flights/{path}?airport={code}&begin={begin}&end={end}", headers, timeout=60)
            except Exception as exc:
                errors.append(f"opensky {code} {path}: {exc}")
                return
            for e in todo:
                for r in rows or []:
                    t = r.get("lastSeen" if kind == "arrival" else "firstSeen") or 0
                    if r.get("icao24") == e["hex"] and abs(t - e["time"]) < 3600 and r.get(field) and r[field] != code:
                        e["other"] = place(r[field])
                        e["other_src"] = "opensky"
                        if kind == "arrival" and r.get("firstSeen"):
                            e["other_time"] = r["firstSeen"]
                        break


# States on the watch list. Any flight to or from an airport in one of these states is flagged.
WATCH = [
    # Plane entries: every flight by these planes is flagged, wherever it goes. Opted-out (LADD) planes
    # are listed by their public token (the "hex" shown in flights.json), never by tail number or real hex,
    # and the site shows only the neutral name. Tokens depend on the key in the cached tracking state.
    {"key": "JET1", "name": "Watched jet", "planes": {"~ab077fa0fb"}},   # opted-out Phenom 300 based at KYIP
    {"key": "CA", "name": "California"},
    {"key": "IN", "name": "Indiana"},
    {"key": "AL", "name": "Alabama"},
    {"key": "NC", "name": "North Carolina"},
    # Area entries: specific airports instead of a whole state. "skip" = kinds of flight to ignore there
    # (O'Hare and Midway are busy; only business/private/charter traffic matters).
    {"key": "EVN", "name": "Evanston area", "airports": {"KPWK", "KORD", "KMDW", "KUGN", "KDPA"},
     "skip": {"airline", "cargo"}},
    # Memphis is FedEx's hub, so cargo (and airline) traffic there is ignored.
    {"key": "MEM", "name": "Memphis area", "airports": {"KMEM", "KOLV", "KNQA", "KAWM"},
     "skip": {"airline", "cargo"}},
]
ALERT_MAX_AGE = 12 * 3600       # never alert about flights older than this (e.g. ones filled in days later)
PLANE_ALERT_MAX_AGE = 36 * 3600  # watched planes wait for the origin/destination city, so allow the nightly backfill


def tag_watch(events):
    for e in events:
        o = e.get("other") or {}
        k = (e.get("cat") or {}).get("k")

        def hit(w):
            if "planes" in w:
                return e.get("hex") in w["planes"]
            if "airports" in w:
                return o.get("code") in w["airports"] and k not in w.get("skip", ())
            return o.get("region") == w["key"] and str(o.get("code", "")).startswith("K")
        w = next((w for w in WATCH if hit(w)), None)
        if not w:
            e.pop("watch", None)
            continue
        e["watch"] = {"key": w["key"], "state": w["name"]}


def send_alerts(now, events, errors):
    """Open a GitHub issue for each newly flagged flight. The repo owner gets it as a
    GitHub notification (email and the GitHub mobile app), so no extra accounts are needed."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    for e in events:
        if not e.get("watch") or e.get("alerted"):
            continue
        w, o = e["watch"], e.get("other") or {}
        plane = any(x["key"] == w["key"] and "planes" in x for x in WATCH)
        max_age = PLANE_ALERT_MAX_AGE if plane else ALERT_MAX_AGE
        if now - e["time"] > max_age or not token or not repo:
            e["alerted"] = "skipped" if now - e["time"] > max_age else e.get("alerted")
            continue
        if plane and (not o.get("code") or e.get("other_guess")):
            continue   # wait until the city is known (tracking or the nightly backfill) instead of alerting "unknown"
        city = f"{o.get('city') or o.get('name') or o.get('code')}, {o.get('region')}"
        field = AIRPORTS[e["airport"]]["name"] if "name" in AIRPORTS[e["airport"]] else e["airport"]
        verb = {"arrival": "landed at", "ground": "is parked at", "departure": "left"}[e["kind"]]
        tail = e.get("reg") or "A plane with a hidden tail number"
        dirw = "to" if e["kind"] == "departure" else "from"
        title = f"{w['state']}{'' if plane else ' flight'}: {tail} {verb} {field} {dirw} {city}"
        from datetime import datetime
        from zoneinfo import ZoneInfo
        when = datetime.fromtimestamp(e["time"], ZoneInfo("America/Detroit")).strftime("%-I:%M %p ET on %a %b %-d")
        body = (f"**{tail}**{' (' + e['type'] + ')' if e.get('type') else ''} {verb} {field} {dirw} "
                f"**{city}** ({o.get('code')}, {o.get('name', '')}) at {when}.\n\n"
                + ("Flagged because this plane is on the watch list.\n\n" if plane else
                   f"Flagged because it flew {dirw} {w['state']}, one of the watch-list places.\n\n") +
                f"Operator: {(e.get('cat') or {}).get('op') or e.get('owner') or e.get('callsign') or 'not broadcast'}\n\n"
                f"Category: {(e.get('cat') or {}).get('label') or 'not known'}\n\n"
                f"Site: https://maizeandblue-boop.github.io/tailwatch-a2/")
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/issues", method="POST",
            data=json.dumps({"title": title, "body": body, "labels": ["watch alert"]}).encode(),
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", **UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                e["alerted"] = json.load(r).get("html_url", True)
        except Exception as ex:  # try again next cycle
            errors.append(f"alert: {ex}")


# Planes whose owners opted out (FAA LADD) are published under a private token instead of their
# transponder code. The key lives only in the cached tracking state, never in the public repo.
LADD_KEY = {"k": None}


def tok(hexid):
    key = (LADD_KEY["k"] or "local-test-key").encode()
    return "~" + hmac.new(key, hexid.encode(), hashlib.sha256).hexdigest()[:10]


def is_tok(h):
    return isinstance(h, str) and h.startswith("~") and len(h) == 11


def protect_ladd(events, state):
    """Give opted-out planes' events a token instead of their hex (also converts older events)."""
    idmap = {}
    for e in events:
        if e.get("pia") and not is_tok(e.get("hex")) and not str(e.get("hex", "")).startswith("~"):
            t = tok(e["hex"])
            new = e["id"].replace("-" + e["hex"] + "-", "-" + t + "-")
            idmap[e["id"]] = new
            e["id"], e["hex"] = new, t
            e.update(reg="", callsign="", owner="", hidden=True)
    if idmap:
        for v in list(state.get("seen", {}).values()) + list(state.get("track", {}).values()):
            if v.get("id") in idmap:
                v["id"] = idmap[v["id"]]


def real_hex(h, state, _cache={}):
    """Turn a token back into the hex it stands for, using the planes we are currently watching."""
    if not is_tok(h):
        return h
    if h not in _cache:
        for x in state.get("trail", {}):
            _cache.setdefault(tok(x), x)
    return _cache.get(h, h)


BACKFILL = {}
BAD_MATCHES = {"KARB-a75757-1795900738", "KYIP-ab742e-1795984744",
               # matched from the previous day's archive although the trace ended hours before the arrival
               "KYIP-a30615-1795989218", "KYIP-a7c751-1795982295", "KYIP-a0e58a-1795975944",
               "KYIP-ad2a42-1795925915", "KYIP-a2f739-1795922333"}


def cycle(state, flights):
    BACKFILL.update(load(os.path.join(DATA, "backfill.json"), {}))
    now = int(time.time())
    events = flights["events"]
    by_id = {e["id"]: e for e in events}
    errors = []
    poll_airports(now, events, by_id, state, errors)
    wide_scan(now, state, errors)
    national_scan(now, state, errors)
    update_low_history(state)
    follow_departures(now, by_id, state, errors)
    protect_ladd(events, state)
    assign_origins(now, events, state)
    for e in events:   # one-time cleanup of destinations matched by the old, looser overflight rule
        if e["id"] in BAD_MATCHES:
            for k in ("other", "other_time", "other_guess", "local", "other_src"):
                e.pop(k, None)
    for e in events:   # results from backfill.py (daily history archive)
        b = BACKFILL.get(e["id"])
        if b and not e.get("other") and not e.get("local"):
            e.update(b)
    if os.environ.get("OPENSKY_CLIENT_ID"):
        opensky_origins(now, events, state, errors)
    for e in events:   # owners on the FAA's LADD opt-out list: don't show who the plane is
        if e.get("pia"):
            e.update(reg="", callsign="", owner="", hidden=True)
    try:   # private / charter / cargo / airline ... from call sign, owner record and aircraft type
        categories.tag_all(events, lambda h: real_hex(h, state), log=lambda m: errors.append(m))
    except Exception as exc:
        errors.append(f"categories: {exc}")
    tag_watch(events)
    send_alerts(now, events, errors)
    events[:] = [e for e in events if e.get("kind")]
    # A plane that dips low over one home field and lands at the other a few minutes later only arrived at the second.
    drop = set()
    for e in events:
        if e["kind"] != "arrival":
            continue
        for f in events:
            if (f is not e and f["hex"] == e["hex"] and f["airport"] != e["airport"]
                    and f["kind"] in ("arrival", "ground") and 0 < f["time"] - e["time"] < 20 * 60
                    and not any(g["hex"] == e["hex"] and g["kind"] == "departure" and e["time"] < g["time"] < f["time"] for g in events)):
                drop.add(e["id"])
    events[:] = [e for e in events if e["id"] not in drop]
    cutoff = now - KEEP_DAYS * 86400
    flights["events"] = sorted((e for e in events if e["time"] >= cutoff), key=lambda e: -e["time"])
    state["seen"] = {k: v for k, v in state.get("seen", {}).items() if now - v["t"] < DEDUP_SEC * 2}
    flights.update(updated=now, airports={k: dict(v, code=k) for k, v in AIRPORTS.items()}, errors=errors)
    return errors


def save(flights, state):
    os.makedirs(DATA, exist_ok=True)
    with open(FLIGHTS, "w") as f:
        json.dump(flights, f, indent=1)
    with open(STATE, "w") as f:
        json.dump(state, f)


_FOLDED = []


def publish(flights=None):
    """Commit and push data/flights.json (used when running inside GitHub Actions).
    Never merges with git: it takes the latest remote commit, folds in any flights the remote has that this
    run doesn't (e.g. logged by the previous run in its last minutes), writes the file and pushes."""
    import subprocess
    run = lambda *a: subprocess.run(a, cwd=ROOT, capture_output=True, text=True)
    if flights is None:
        flights = load(FLIGHTS, None)
    if not flights:
        return
    for _ in range(4):
        run("git", "fetch", "-q", "origin", "main")
        run("git", "reset", "-q", "--hard", "origin/main")
        remote = load(FLIGHTS, {"events": []})          # a broken remote file just counts as empty
        protect_ladd(remote.get("events", []), {})
        mine = {e["id"] for e in flights["events"]}
        cutoff = time.time() - KEEP_DAYS * 86400
        extra = [e for e in remote.get("events", []) if e.get("id") not in mine and e.get("time", 0) >= cutoff]
        if extra and not _FOLDED:   # only at hand-off from the previous run; later, a missing id means we dropped it
            flights["events"] = sorted(flights["events"] + extra, key=lambda e: -e["time"])
        with open(FLIGHTS, "w") as f:
            json.dump(flights, f, indent=1)
        _FOLDED.append(1)
        run("git", "add", "data/flights.json")
        if run("git", "diff", "--cached", "--quiet").returncode == 0:
            return
        run("git", "commit", "-q", "-m", "Update flight log")
        if run("git", "push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(5)


def main():
    # --loop MINUTES: keep polling every POLL_SEC for that long (one GitHub Actions job),
    # pushing the log every PUSH_SEC. Without it, run a single cycle.
    loop_min = 0
    if "--loop" in sys.argv:
        loop_min = float(sys.argv[sys.argv.index("--loop") + 1])
    poll_sec, push_sec = 60, 240
    flights = load(FLIGHTS, {"updated": 0, "events": []})
    state = load(STATE, {})
    if state and "seen" not in state and "trail" not in state:
        state = {"seen": state}
    LADD_KEY["k"] = state.setdefault("ladd_key", secrets.token_hex(16))
    end = time.time() + loop_min * 60
    last_push = time.time()
    while True:
        t0 = time.time()
        errors = cycle(state, flights)
        save(flights, state)
        print(f"{time.strftime('%H:%M:%S')} {len(flights['events'])} events, watching {len(state.get('trail', {}))} planes, "
              f"tracking {len(state.get('track', {}))}; errors: {errors or 'none'}", flush=True)
        if loop_min and time.time() - last_push >= push_sec:
            publish(flights)
            last_push = time.time()
        if time.time() + poll_sec > end:
            break
        time.sleep(max(5, poll_sec - (time.time() - t0)))
    if loop_min:
        publish(flights)
    return 0


if __name__ == "__main__":
    sys.exit(main())
