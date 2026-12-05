"""Tag each flight with what kind of flying it is (private, charter/fractional, cargo, airline...).

Only from hard evidence, never a guess. If the evidence doesn't settle it, the flight gets no tag.
Evidence used, in order:
  1. Owner opted out of tracking (FAA LADD)                  -> "Private (owner opt-out)"
  2. US military transponder block / military flag          -> "Military"
  3. The call sign's ICAO operator prefix (EJA = NetJets...) -> the operator's line of business
  4. NetJets tail numbers (N...QS) on business jets          -> "Charter / fractional"
  5. The registered owner (FAA registry, via the public tar1090 aircraft database, which copies the
     FAA's owner field for US tails): fractional programs, air ambulance, government, flight schools
     and clubs, charter companies, trusts, companies and individuals.

Individual owners' names are never published; only the category is.
"""
import csv
import gzip
import io
import os
import re
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "data", "aircraft-db.csv.gz")
DB_URL = "https://raw.githubusercontent.com/wiedehopf/tar1090-db/csv/aircraft.csv.gz"
DB_MAX_AGE = 20 * 3600

LABELS = {
    "optout": "Private (owner opt-out)",
    "private": "Private (individual owner)",
    "company": "Company-owned",
    "org": "Organization-owned",
    "trust": "Held in trust",
    "fractional": "Charter / fractional",
    "charter": "Charter",
    "mixed": "Charter (cargo or passengers)",
    "cargo": "Cargo",
    "airline": "Airline",
    "school": "Flight school / club",
    "medical": "Medical",
    "government": "Government",
    "military": "Military",
}

# Call-sign prefixes we are sure about. kind, operator name, and optionally the aircraft types the
# kind applies to (other types from that operator fall back to `else_kind`, or no tag).
OPERATORS = {
    # fractional ownership / jet-card / membership programs
    "EJA": ("fractional", "NetJets"),
    "LXJ": ("fractional", "Flexjet"),
    "CNS": ("fractional", "PlaneSense"),
    "WUP": ("fractional", "Wheels Up"),
    # on-demand passenger charter
    "PRY": ("charter", "Priority Air Charter"),
    "JTL": ("charter", "Jet Linx"),
    "PXT": ("charter", "Pacific Coast Jet"),
    "LYM": ("charter", "Key Lime Air", {"E135", "E145"}),
    # cargo-only operators
    "JUS": ("cargo", "USA Jet Airlines"),
    "VTM": ("cargo", "Aeronaves TSM"),
    "KII": ("cargo", "Kalitta Charters II"),
    "AIP": ("cargo", "Alpine Air Express"),
    "CKS": ("cargo", "Kalitta Air"),
    "FDX": ("cargo", "FedEx"),
    "UPS": ("cargo", "UPS"),
    "GTI": ("cargo", "Atlas Air"),
    "ABX": ("cargo", "ABX Air"),
    "ATN": ("cargo", "Air Transport International"),
    "AMF": ("cargo", "Ameriflight"),
    "MRA": ("cargo", "Martinaire"),
    "WIG": ("cargo", "Wiggins Airways"),
    "MTN": ("cargo", "Mountain Air Cargo"),
    # operators that fly both freight and passengers: cargo only for their freighter types
    "FRG": ("cargo", "Freight Runners Express", {"E120", "BE99"}, "mixed"),
    "AJI": ("cargo", "Ameristar", {"FA20"}, "mixed"),
    "KFS": ("mixed", "Kalitta Charters"),
    "BYA": ("mixed", "Berry Aviation"),
    # scheduled airlines
    "AAL": ("airline", "American Airlines"), "DAL": ("airline", "Delta Air Lines"),
    "UAL": ("airline", "United Airlines"), "SWA": ("airline", "Southwest Airlines"),
    "JBU": ("airline", "JetBlue"), "ASA": ("airline", "Alaska Airlines"),
    "NKS": ("airline", "Spirit Airlines"), "FFT": ("airline", "Frontier Airlines"),
    "AAY": ("airline", "Allegiant Air"), "SCX": ("airline", "Sun Country"),
    "MXY": ("airline", "Breeze Airways"), "VXP": ("airline", "Avelo Airlines"),
    "SKW": ("airline", "SkyWest Airlines"), "ENY": ("airline", "Envoy Air"),
    "RPA": ("airline", "Republic Airways"), "EDV": ("airline", "Endeavor Air"),
    "PDT": ("airline", "Piedmont Airlines"), "JIA": ("airline", "PSA Airlines"),
    "ASH": ("airline", "Mesa Airlines"), "GJS": ("airline", "GoJet"),
    "UCA": ("airline", "CommuteAir"), "AWI": ("airline", "Air Wisconsin"),
    "ACA": ("airline", "Air Canada"), "JZA": ("airline", "Jazz"),
    "CAP": ("government", "Civil Air Patrol"),
}

HELI = {"EC35", "EC45", "EC55", "EC30", "EC25", "H160", "B06", "B407", "B429", "B430", "S76", "A109",
        "A119", "A139", "AS50", "AS65", "AS55", "R44", "R22", "R66", "BK17", "B412", "S92"}
BIZJETS_QS = {"C56X", "C68A", "C700", "C750", "E55P", "CL35", "CL60", "GL5T", "GLEX", "GLF4", "GLF6",
              "G280", "F2TH", "FA7X", "FA8X", "C680", "C560"}

# Owners whose line of business we know for sure (checked before the generic word rules below).
KNOWN_OWNERS = [("KALITTA CHARTERS II", "cargo", "Kalitta Charters II"), ("KALITTA AIR", "cargo", "Kalitta Air"),
                ("KALITTA CHARTERS", "mixed", "Kalitta Charters"), ("USA JET AIRLINES", "cargo", "USA Jet Airlines"),
                ("MCNEELY CHARTER", "mixed", "McNeely Charter Service"), ("BERRY AVIATION", "mixed", "Berry Aviation")]
ORG_WORDS = {"UNIVERSITY", "COLLEGE", "MUSEUM", "FOUNDATION", "CHURCH", "MINISTRIES", "ASSOCIATION", "REGENTS",
             "SOCIETY", "INSTITUTE"}

# Owner-name evidence. Each entry: kind, words that must appear (as whole words or phrases).
FRACTIONAL_OWNERS = [("NETJETS", "NetJets"), ("FLEXJET", "Flexjet"), ("PLANESENSE", "PlaneSense"),
                     ("WHEELS UP", "Wheels Up")]
MEDICAL_WORDS = ["HOSPITAL", "HOSPITALS", "HEALTH", "HEALTHCARE", "MEDICAL", "AERO MED", "AEROMED",
                 "MED-TRANS", "MED TRANS", "AIR METHODS", "LIFE FLIGHT", "LIFEFLIGHT", "SURVIVAL FLIGHT",
                 "AIR EVAC", "AIR AMBULANCE"]
GOV_PATTERNS = [r"^STATE OF ", r"^CITY OF ", r"^COUNTY OF ", r"^TOWNSHIP OF ", r"^UNITED STATES",
                r"^U ?S DEPARTMENT", r"\bDEPARTMENT OF\b", r"\bSTATE POLICE\b", r"\bSHERIFF", r"\bPOLICE DEPARTMENT\b",
                r"\bCIVIL AIR PATROL\b", r"\bU ?S CUSTOMS\b", r"\bNASA\b", r"\bFEDERAL AVIATION ADMINISTRATION\b"]
SCHOOL_PATTERNS = [r"\bFLYING CLUB\b", r"\bAERO CLUB\b", r"\bFLIGHT SCHOOL\b", r"\bFLIGHT TRAINING\b",
                   r"\bFLIGHT ACADEMY\b", r"\bAVIATION ACADEMY\b", r"\bFLIGHT INSTRUCTION\b", r"\bINSTRUCTION\b",
                   r"\bUNIVERSITY OF MICHIGAN FLYERS\b", r"\bANN ARBOR FLYERS\b"]
CHARTER_PATTERNS = [r"\bCHARTERS?\b", r"\bAIR TAXI\b"]
TRUST_PATTERNS = [r"\bTRUSTEE\b", r"\bTRUST\b", r"\bTRUST CO\b"]
COMPANY_WORDS = {"LLC", "L L C", "INC", "INC.", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LTD.",
                 "LP", "LLP", "PLLC", "PC", "GROUP", "HOLDINGS", "PARTNERS", "ENTERPRISES", "INDUSTRIES",
                 "LEASING", "AVIATION", "AIR", "AIRLINES", "AIRWAYS", "AERO", "JET", "JETS", "SERVICES",
                 "ASSOCIATES", "MANAGEMENT", "UNIVERSITY", "COLLEGE", "SCHOOL", "MUSEUM", "FOUNDATION",
                 "CLUB", "ASSOCIATION", "CHURCH", "MINISTRIES", "REGENTS", "FLYERS", "BANK", "CAPITAL",
                 "VENTURES", "PROPERTIES", "INVESTMENTS", "HELICOPTERS", "AIRCRAFT", "FLIGHT", "FLYING",
                 "LIMITED", "INCORPORATED", "INTERNATIONAL", "TRANSPORTATION", "SYSTEMS", "SOLUTIONS",
                 "NATIONAL", "AMERICAN", "STATE", "COUNTY", "CITY", "DEPARTMENT", "TRUST", "TRUSTEE",
                 "DBA", "SHARES", "MOTORS", "FARMS", "CATTLE", "CONSTRUCTION", "EQUIPMENT", "CENTER",
                 "PARTNERSHIP", "ENTERPRISE", "SALES", "SUPPLY", "ENERGY", "OIL", "GAS", "BROS",
                 "HEALTH", "HEALTHCARE", "HOSPITAL", "HOSPITALS", "MEDICAL", "MED", "CLINIC", "PATROL", "POLICE",
                 "SHERIFF", "SOCIETY", "INSTITUTE", "AEROSPACE", "AVIONICS", "CHARTER", "CHARTERS", "OF", "THE", "AND"}


def _has(pats, s):
    return any(re.search(p, s) for p in pats)


def _parts(owner):
    return [p.strip() for p in (owner or "").upper().split(",") if p.strip()]


def _is_company(part):
    w = re.sub(r"[^A-Z0-9& ]", " ", part).split()
    return any(x in COMPANY_WORDS for x in w) or any(ch.isdigit() for ch in part)


def _is_person(part):
    """FAA writes individuals as 'LAST FIRST M' (2-4 plain words, no company or organisation words)."""
    w = part.replace(".", "").split()
    if not 2 <= len(w) <= 5 or any(ch.isdigit() for ch in part):
        return False
    if any(x in COMPANY_WORDS for x in w):
        return False
    return all(re.fullmatch(r"[A-Z][A-Z'\-]*", x) for x in w)


KEEP_UPPER = {"LLC", "LP", "LLP", "PLLC", "II", "III", "IV", "USA", "US", "PC", "UPS", "PHI"}


def _nice(part):
    out = []
    for w in part.split():
        core = w.strip(".,")
        if core in KEEP_UPPER or not re.search(r"[AEIOUY]", core) or any(c.isdigit() for c in core):
            out.append(w)
        elif core in {"OF", "THE", "AND", "DBA"} and out:
            out.append(w.lower())
        else:
            out.append(w.capitalize())
    return " ".join(out)


def _companies(owner):
    """The owner names that aren't individuals (individuals' names are never shown)."""
    return ", ".join(_nice(p) for p in _parts(owner) if not _is_person(p)) or None


def tag(kind, op=None, why=""):
    d = {"k": kind, "label": LABELS[kind]}
    if op:
        d["op"] = op
    if why:
        d["why"] = why
    return d


def categorize(e, rec):
    """e: a flight event. rec: (flags, owner) from the aircraft database, or None."""
    hexid = str(e.get("hex") or "")
    if e.get("pia"):
        return tag("optout", why="Owner is on the FAA's opt-out list, so the tail number is hidden")
    if hexid.startswith("~"):
        return None                      # no real transponder address (TIS-B or similar): nothing to go on
    flags, owner = rec or ("", "")
    typ = (e.get("type") or "").upper()
    if (re.fullmatch(r"a[ef][0-9a-f]{4}", hexid) or flags[:1] == "1"):
        return tag("military", why="Transponder code is in the US military block")

    cs = (e.get("callsign") or "").upper()
    m = re.fullmatch(r"([A-Z]{3})(\d[0-9A-Z]{0,4})", cs)
    if m and m.group(1) in OPERATORS:
        spec = OPERATORS[m.group(1)]
        kind, name = spec[0], spec[1]
        types = spec[2] if len(spec) > 2 else None
        if types is not None and typ not in types:
            kind = spec[3] if len(spec) > 3 else None
        if kind:
            return tag(kind, name, f"Call sign {cs} belongs to {name}")

    reg = (e.get("reg") or "").upper()
    if re.fullmatch(r"N\d{1,3}QS", reg) and typ in BIZJETS_QS:
        return tag("fractional", "NetJets", f"{reg} is a NetJets tail number")

    parts = _parts(owner)
    if not parts:
        return None
    up = ", ".join(parts)
    src = "FAA owner record" if reg.startswith("N") else "Owner record"
    for word, kind, name in KNOWN_OWNERS:
        if up.startswith(word):
            return tag(kind, name, f"{src}: {name}")
    for word, name in FRACTIONAL_OWNERS:
        if word in up:
            return tag("fractional", name, f"{src}: shares owned through {name}")
    if any(w in up for w in MEDICAL_WORDS) or ("REGENTS OF THE UNIVERSITY OF MICHIGAN" in up and typ in HELI):
        op = _companies(owner)
        if "REGENTS OF THE UNIVERSITY OF MICHIGAN" in up and typ in HELI:
            op = "Michigan Medicine Survival Flight"
        return tag("medical", op, f"{src}: {op or 'medical operator'}")
    if any(_has(GOV_PATTERNS, p) for p in parts):
        return tag("government", _companies(owner), f"{src}: government owner")
    if any(_has(SCHOOL_PATTERNS, p) for p in parts):
        return tag("school", _companies(owner), f"{src}: flight school or flying club")
    if any(_has(CHARTER_PATTERNS, p) for p in parts):
        return tag("charter", _companies(owner), f"{src}: registered to a charter company")
    if all(_is_person(p) for p in parts):
        return tag("private", None, f"{src}: registered to {'an individual' if len(parts) == 1 else 'individuals'}")
    if any(_has(TRUST_PATTERNS, p) for p in parts):
        return tag("trust", _companies(owner), f"{src}: registered through a trustee, so the real owner isn't public")
    if any(w in ORG_WORDS for p in parts for w in p.split()):
        return tag("org", _companies(owner), f"{src}: registered to a university, museum or similar organization")
    if all(_is_company(p) and not _is_person(p) for p in parts):
        return tag("company", _companies(owner), f"{src}: registered to {'a company' if len(parts) == 1 else 'companies'}")
    return None


_DB = {}


def load_db(log=print):
    """hex -> (flags, owner). Downloads the public aircraft database at most about once a day."""
    if _DB:
        return _DB
    fresh = os.path.exists(DB_PATH) and time.time() - os.path.getmtime(DB_PATH) < DB_MAX_AGE
    if not fresh:
        try:
            req = urllib.request.Request(DB_URL, headers={"User-Agent": "flight-watch-collector/1.1"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
            gzip.decompress(raw)        # make sure it's a whole gzip file before replacing
            os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
            with open(DB_PATH + ".tmp", "wb") as f:
                f.write(raw)
            os.replace(DB_PATH + ".tmp", DB_PATH)
        except Exception as exc:
            log(f"aircraft db download failed: {exc}")
    if not os.path.exists(DB_PATH):
        return _DB
    with gzip.open(DB_PATH, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.rstrip("\n").split(";")
            if len(p) > 6 and (p[6] or p[3].strip("0")):
                _DB[p[0].lower()] = (p[3], p[6])
    return _DB


def tag_all(events, real_hex=lambda h: h, log=print):
    """Set e['cat'] on every event. Keeps the previous tag if the database couldn't be loaded."""
    db = load_db(log)
    if not db:
        return
    for e in events:
        c = categorize(e, db.get(real_hex(e.get("hex") or "")) if not e.get("pia") else None)
        if c:
            e["cat"] = c
        else:
            e.pop("cat", None)


if __name__ == "__main__":
    import json
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "data", "flights.json")
    data = json.load(open(path))
    tag_all(data["events"])
    from collections import Counter
    print(Counter((e.get("cat") or {}).get("label", "(none)") for e in data["events"]).most_common())
    if "--write" in sys.argv:
        with open(path, "w") as f:
            json.dump(data, f, indent=1)
