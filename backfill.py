#!/usr/bin/env python3
"""Fill in missing origins/destinations from adsb.lol's published daily history.

adsb.lol publishes each day's full flight traces as GitHub releases in
adsblol/globe_history_<year> (the sanctioned way to get history in bulk).
For each logged flight that still lacks an origin (arrivals, planes first seen
on the ground) or a destination (departures), this downloads that day's archive
once, pulls out just those planes' traces, and finds the airport where the
plane was last on the ground before landing here, or first on the ground after
leaving. Results go to data/backfill.json, which collector.py merges in.
"""
import gzip
import io
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import collector as C  # noqa: E402

OUT = os.path.join(ROOT, "data", "backfill.json")
UA = {"User-Agent": "tailwatch-backfill/1.0", "Accept": "application/vnd.github+json"}
if os.environ.get("GITHUB_TOKEN"):
    UA["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]


def gh(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return json.load(r)


def release_for(day):
    """Find the release for a UTC date (tags look like v2026.11.27-planes-readsb-prod-0)."""
    stamp = day.strftime("%Y.%m.%d")
    page = 1
    while page <= 5:
        rels = gh(f"https://api.github.com/repos/adsblol/globe_history_{day.year}/releases?per_page=30&page={page}")
        if not rels:
            break
        for r in rels:
            if stamp in r["tag_name"] and "prod" in r["tag_name"] and r.get("assets"):
                return r
        page += 1
    return None


def stream_traces(release, wanted):
    """Download the release's tar (split across assets) and return {hex: trace dict} for wanted hexes."""
    assets = sorted(release["assets"], key=lambda a: a["name"])
    names = [a["name"] for a in assets]
    print("assets:", names, flush=True)
    urls = [a["browser_download_url"] for a in assets if re.search(r"\.tar(\.[a-z]{2})?$|\.tar\.\w+$", a["name"]) or len(assets) == 1]
    if not urls:
        urls = [a["browser_download_url"] for a in assets]
    # concatenate parts with curl into tar's stdin; let Python read the stream
    cmd = "set -o pipefail; " + " && ".join(f"curl -sfL '{u}'" for u in urls)
    proc = subprocess.Popen(["bash", "-c", "{ " + cmd + "; }"], stdout=subprocess.PIPE)
    found = {}
    tokens = any(C.is_tok(w) for w in wanted)
    pat = re.compile(r"trace_full_(~?[0-9a-f]{6})\.json$")
    seen = 0
    with tarfile.open(fileobj=proc.stdout, mode="r|*") as tf:
        for m in tf:
            seen += 1
            if seen <= 3 or seen % 20000 == 0 or ("trace" in m.name and seen % 5000 == 1):
                print("  member:", seen, m.name, m.size, flush=True)
            last = m.name
            mm = pat.search(m.name)
            if not mm:
                continue
            key = mm.group(1)
            if key not in wanted and tokens:
                key = C.tok(key)       # opted-out planes are listed under a private token
            if key not in wanted:
                continue
            raw = tf.extractfile(m).read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            found[key] = json.loads(raw)
            if len(found) == len(wanted):
                break
    rc = proc.poll()
    proc.kill()
    print(f"  scanned {seen} files, last {locals().get('last')}, download exit {rc}", flush=True)
    return found


def points(trace):
    base = trace.get("timestamp", 0)
    for p in trace.get("trace", []):
        t, lat, lon, alt = base + p[0], p[1], p[2], p[3]
        gs = p[4] if len(p) > 4 else None
        yield t, lat, lon, alt, gs


def on_ground_at(lat, lon, alt, gs):
    return C.field_low(lat, lon, alt, gs)


def leg_end(trace, t_ref, forward):
    """Walk from t_ref along the flight until it lands (or the track ends / has a long gap).
    Returns (airport, time, certain) or None. Home fields are returned too (local flights)."""
    pts = list(points(trace))
    if not forward:
        pts = [p for p in pts if p[0] <= t_ref - 120][::-1]
    else:
        pts = [p for p in pts if p[0] >= t_ref + 120]
    if not pts:
        return None
    # The trace has to pick up close to t_ref. If it ends (or starts) hours away from our event, other
    # flights may have happened in between, so we can't tell which airport this leg really used.
    t0, alt0 = pts[0][0], pts[0][3]
    cruising = isinstance(alt0, (int, float)) and alt0 > 5000
    if abs(t0 - t_ref) > (3 * 3600 if cruising else 1800):
        return None
    prev_t, last, away = None, None, False
    home = list(C.AIRPORTS.values())
    for t, lat, lon, alt, gs in pts:
        if prev_t is not None and abs(t - prev_t) > 1200:
            gap = abs(t - prev_t)
            lt, llat, llon, lalt, lgs = last
            d = C.nm(lat, lon, llat, llon)
            num = lambda x: isinstance(x, (int, float))
            speed = max(gs or 0, lgs or 0)
            if gap <= 3 * 3600 and num(alt) and num(lalt) and min(alt, lalt) > 3000 and speed > 80 \
                    and d >= 0.5 * speed * gap / 3600:
                pass                   # kept flying through a coverage hole (ocean, rural area): same flight
            elif d < 15:
                # dropped out and reappeared in about the same place: it was on the ground there in between
                a1 = C.nearest_airport(lat, lon, 12)
                a2 = C.nearest_airport(llat, llon, 12)
                low = lambda a, x: a and (x == "ground" or (num(x) and x - (a[7] if len(a) > 7 else 0) < 5000))
                stop = a1 if low(a1, alt) else a2 if low(a2, lalt) else None
                if stop and (stop[0] not in C.AIRPORTS or away):
                    return stop, (t if forward else lt), bool(a1 and a2 and a1[0] == a2[0])
                break
            else:
                break                  # long gap: the previous leg ended out of coverage
        if not away and min(C.nm(lat, lon, h["lat"], h["lon"]) for h in home) > 10:
            away = True                # left the Ann Arbor area, so a home-field match now means a local round trip
        a = on_ground_at(lat, lon, alt, gs)
        if a and (a[0] not in C.AIRPORTS or away):
            return a, t, True
        prev_t, last = t, (t, lat, lon, alt, gs)
    if last:                           # coverage ended: nearest field to where we lost it, if it was low
        t, lat, lon, alt, _ = last
        a = C.nearest_airport(lat, lon, 12)
        if a and (a[0] not in C.AIRPORTS or away) and (alt == "ground" or (isinstance(alt, (int, float)) and alt - (a[7] if len(a) > 7 else 0) < 3000)):
            return a, t, False
    return None


def origin_from(trace, t_arr):
    return leg_end(trace, t_arr, forward=False)


def dest_from(trace, t_dep):
    return leg_end(trace, t_dep, forward=True)


def main():
    flights = C.load(C.FLIGHTS, {"events": []})
    done = C.load(OUT, {})
    C.LADD_KEY["k"] = C.load(os.path.join(ROOT, "data", "state.json"), {}).get("ladd_key")
    if C.LADD_KEY["k"]:
        # results saved before a plane's hex was replaced by its token: move them to the new id
        ids = {e["id"] for e in flights["events"]}
        for k in list(done):
            parts = k.split("-")
            if len(parts) == 3 and len(parts[1]) == 6 and not parts[1].startswith("~"):
                nk = f"{parts[0]}-{C.tok(parts[1])}-{parts[2]}"
                if nk in ids and k not in ids:
                    done[nk] = done.pop(k)
    now = time.time()
    by_day = {}
    for e in flights["events"]:
        if e["id"] in done or e.get("other") or e.get("local"):
            continue
        if C.is_tok(e["hex"]) and not C.LADD_KEY["k"]:
            continue
        if e["kind"] not in ("arrival", "ground", "departure"):
            continue
        day = datetime.fromtimestamp(e["time"], timezone.utc).date()
        if (datetime.now(timezone.utc).date() - day).days < 1:
            continue  # that day's archive isn't published until after midnight UTC
        by_day.setdefault(day, []).append(e)
    today = datetime.now(timezone.utc).date()
    plan = []   # pass 1: each flight's own day; pass 2: arrivals in the day before, departures in the day after
    for day in sorted(by_day, reverse=True):
        plan.append((day, by_day[day]))
    for day in sorted(by_day, reverse=True):
        prev = [x for x in by_day[day] if x["kind"] != "departure"]
        nxt = [x for x in by_day[day] if x["kind"] == "departure"]
        if prev:
            plan.append((day - timedelta(days=1), prev))
        if nxt and day + timedelta(days=1) < today:
            plan.append((day + timedelta(days=1), nxt))
    releases = {}
    for day, evs in plan:
        evs = [x for x in evs if x["id"] not in done]
        if not evs:
            continue
        if day not in releases:
            releases[day] = release_for(day)
        rel = releases[day]
        if not rel:
            print(f"{day}: no archive published yet", flush=True)
            continue
        wanted = {x["hex"] for x in evs}
        print(f"{day}: {rel['tag_name']} looking for {len(wanted)} planes", flush=True)
        traces = stream_traces(rel, wanted)
        print(f"{day}: found {len(traces)} traces", flush=True)
        for x in evs:
            tr = traces.get(x["hex"])
            if not tr:
                continue
            hit = dest_from(tr, x["time"]) if x["kind"] == "departure" else origin_from(tr, x["time"])
            if hit:
                a, t, certain = hit
                if a[0] in C.AIRPORTS:
                    done[x["id"]] = {"local": True}
                    print(f"  {x.get('reg') or x['hex']} {x['kind']} -> local flight", flush=True)
                else:
                    done[x["id"]] = {"other": C.place(a[0]), "other_time": int(t), "other_src": "history"}
                    if not certain:
                        done[x["id"]]["other_guess"] = True
                    print(f"  {x.get('reg') or x['hex']} {x['kind']} -> {a[0]} {a[2]}{'' if certain else ' (likely)'}", flush=True)
        with open(OUT, "w") as f:
            json.dump(done, f, indent=1)
    with open(OUT, "w") as f:
        json.dump(done, f, indent=1)


def probe(day, hexid):
    """Check that a day's archive can be read: python3 backfill.py --probe 2026-11-27 a482fc"""
    d = datetime.strptime(day, "%Y-%m-%d").date()
    rel = release_for(d)
    print("release:", rel and rel["tag_name"], flush=True)
    if rel:
        tr = stream_traces(rel, {hexid}).get(hexid)
        print("trace points:", len(tr["trace"]) if tr else None, flush=True)
        if tr:
            last = 0
            for t, lat, lon, alt, gs in points(tr):
                if t - last > 900:
                    near = C.nearest_airport(lat, lon, 30)
                    print("  ", datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M"), lat, lon, alt, gs, near and near[0], flush=True)
                    last = t
                a = on_ground_at(lat, lon, alt, gs)
                if a:
                    print("  on ground/low near", a[0], datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M"), flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[1] == "--probe":
        probe(sys.argv[2], sys.argv[3])
    else:
        main()
