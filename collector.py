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
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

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

BIZJETS = {
    "C25A", "C25B", "C25C", "C25M", "C500", "C501", "C510", "C525", "C526", "C550", "C551",
    "C55B", "C560", "C56X", "C650", "C680", "C68A", "C700", "C750", "E50P", "E55P", "E545",
    "E550", "E135", "LJ31", "LJ35", "LJ40", "LJ45", "LJ55", "LJ60", "LJ70", "LJ75", "GLF2",
    "GLF3", "GLF4", "GLF5", "GLF6", "GA5C", "GA6C", "GA7C", "GA8C", "G150", "G280", "GALX",
    "ASTR", "CL30", "CL35", "CL60", "GL5T", "GL7T", "GLEX", "F2TH", "F900", "FA10", "FA20",
    "FA50", "FA6X", "FA7X", "FA8X", "H25A", "H25B", "H25C", "HA4T", "PRM1", "BE40", "HDJT",
    "PC24", "SF50", "EA50", "WW24",
}
UA = {"User-Agent": "flight-watch-collector/1.1 (+github pages fan site)"}


def get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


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
            if not hit:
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
                    if not ev.get(k) and row[k]:
                        ev[k] = row[k]
                prev["t"] = now
                continue
            ev = dict(row, id=f"{code}-{hexid}-{now}", kind=kind, time=now, last_seen=now)
            events.append(ev)
            by_id[ev["id"]] = ev
            seen[key] = {"t": now, "id": ev["id"]}
            if kind == "departure" and not hexid.startswith("~"):
                track[hexid] = {"id": ev["id"], "since": now}


def follow_departures(now, by_id, state, errors):
    """Look up each departed plane; when it lands (or vanishes low), record where."""
    track = state.setdefault("track", {})
    for hexid, t in list(track.items()):
        ev = by_id.get(t["id"])
        if not ev or ev.get("other"):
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
            if alt == "ground" or (isinstance(alt, (int, float)) and alt < 2500 and (ac.get("gs") or 999) < 150):
                a = nearest_airport(ac["lat"], ac["lon"])
                if a and a[0] != ev["airport"]:
                    ev["other"] = place(a[0])
                    ev["other_time"] = now
                    track.pop(hexid)
            continue
        last = t.get("last")
        if last and isinstance(last[2], (int, float)) and last[2] < LOST_LOW_FT and now - last[3] > 900:
            a = nearest_airport(last[0], last[1], 15)
            if a and a[0] != ev["airport"]:
                ev["other"] = place(a[0])
                ev["other_time"] = last[3]
                ev["other_guess"] = True
            track.pop(hexid)
        elif now - t["since"] > TRACK_MAX_SEC:
            track.pop(hexid)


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


def main():
    now = int(time.time())
    flights = load(FLIGHTS, {"updated": 0, "events": []})
    state = load(STATE, {})
    if "seen" not in state and state:   # migrate v1 state
        state = {"seen": state}
    events = flights["events"]
    by_id = {e["id"]: e for e in events}
    errors = []

    poll_airports(now, events, by_id, state, errors)
    follow_departures(now, by_id, state, errors)
    opensky_origins(now, events, state, errors)

    cutoff = now - KEEP_DAYS * 86400
    events = sorted((e for e in events if e["time"] >= cutoff), key=lambda e: -e["time"])
    state["seen"] = {k: v for k, v in state.get("seen", {}).items() if now - v["t"] < DEDUP_SEC * 2}
    home = {k: dict(v, code=k) for k, v in AIRPORTS.items()}
    out = {"updated": now, "airports": home, "errors": errors, "events": events}

    os.makedirs(DATA, exist_ok=True)
    with open(FLIGHTS, "w") as f:
        json.dump(out, f, indent=1)
    with open(STATE, "w") as f:
        json.dump(state, f)
    print(f"{len(events)} events, tracking {len(state.get('track', {}))}; errors: {errors or 'none'}")
    return 1 if sum(e.startswith("K") for e in errors) == len(AIRPORTS) else 0


if __name__ == "__main__":
    sys.exit(main())
