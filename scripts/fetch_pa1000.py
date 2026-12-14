#!/usr/bin/env python3
"""
Builds data/pa1000.json: every game of the MbL vs Lewis "Play All 1000" series.

Source of truth for results is Liquipedia's series page (Lewis_vs_MbL), which
the players' community keeps game-by-game (day, winner, both civs). It was
cross-checked against the stream's own on-screen score (106-142 going into the
Dec 10 stream) and is accurate; aoe2companion, in contrast, simply never
recorded roughly 10% of the games.

aoe2companion is still used for *detail*: where one of its matches lines up
with a Liquipedia game it supplies the real map name, exact start time, length
and match id. Games it never recorded keep Liquipedia's day, civs and winner.

Liquipedia is edited by hand and lags the live series, so games after its last
logged day come straight from aoe2companion.

Which aoe2companion games count (matches how Liquipedia logs the series):
  * Unranked 2-player lobbies between Lewis and MbL, from SERIES_START
  * ranked 1v1 ladder games between them, from RANKED_COUNT_FROM (Liquipedia
    started logging those on Nov 18; their October ranked games are not in it)

No dependencies - stdlib only.
"""
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

LEWIS_ID = 8793414
MBL_ID = 251265
SERIES_START = "2026-08-31"       # first game of the series
RANKED_COUNT_FROM = "2026-11-18"  # Liquipedia logs their ladder games from this day
SERIES_TARGET = 1000
LIQUI_PAGE = "Lewis_vs_MbL"
LIQUI_API = "https://liquipedia.net/ageofempires/api.php"
COMPANION_API = "https://data.aoe2companion.com/api/matches"
# Liquipedia asks for an identifiable client and rate-limits action=parse to one
# call per 30s. Reuse the main pipeline's identifier rather than inventing one.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from fetch_liquipedia_data import USER_AGENT as LIQUI_UA
except Exception:
    LIQUI_UA = "AoE2TournamentAutoScout/1.0"
LIQUI_UA = os.environ.get("PA1000_LIQUI_UA", LIQUI_UA)   # override for local test runs
COMPANION_UA = "AoE2DataPipeline/1.0"
PAGE_DELAY = 1.0
MAX_PAGES = 250
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "pa1000.json")

# Fallback only: Liquipedia's 3-letter civ codes. The real mapping is learned
# from the data itself (majority vote over games that line up); this just covers
# codes that never appeared alongside an aoe2companion match.
FALLBACK_CIV_CODES = {
    "arm": "Armenians", "azt": "Aztecs", "ben": "Bengalis", "ber": "Berbers", "boh": "Bohemians",
    "bri": "Britons", "brg": "Burgundians", "bul": "Bulgarians", "bur": "Burmese", "byz": "Byzantines",
    "cel": "Celts", "chi": "Chinese", "cms": "Cumans", "dan": "Danes", "dra": "Dravidians",
    "eth": "Ethiopians", "fra": "Franks", "geo": "Georgians", "got": "Goths", "gur": "Gurjaras",
    "hin": "Hindustanis", "hun": "Huns", "inc": "Inca", "ita": "Italians", "jap": "Japanese",
    "jur": "Jurchens", "khi": "Khitans", "khm": "Khmer", "kor": "Koreans", "lit": "Lithuanians",
    "mag": "Magyars", "mal": "Malians", "map": "Mapuche", "may": "Maya", "mli": "Malians",
    "mly": "Malay", "mon": "Mongols", "mui": "Muisca", "per": "Persians", "pol": "Poles",
    "por": "Portuguese", "rom": "Romans", "sar": "Saracens", "sax": "Saxons", "shu": "Shu",
    "sic": "Sicilians", "sla": "Slavs", "spa": "Spanish", "tat": "Tatars", "teu": "Teutons",
    "tup": "Tupi", "tur": "Turks", "var": "Varangians", "vie": "Vietnamese", "vik": "Vikings",
    "wei": "Wei", "wu": "Wu",
}


# ── HTTP ────────────────────────────────────────────────────────────────────
def http_json(url, ua, label):
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or e.code >= 500:
                wait = [10, 30, 60, 90, 120][attempt]
                print(f"  HTTP {e.code} ({label}); waiting {wait}s (attempt {attempt + 1}/5)", flush=True)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            wait = [5, 15, 30, 60, 90][attempt]
            print(f"  network error ({label}): {e}; waiting {wait}s", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"gave up ({label}): {last}")


# ── Liquipedia ──────────────────────────────────────────────────────────────
def fetch_liquipedia_wikitext():
    qs = urllib.parse.urlencode({"action": "parse", "page": LIQUI_PAGE, "prop": "wikitext", "format": "json", "redirects": 1})
    data = http_json(f"{LIQUI_API}?{qs}", LIQUI_UA, "liquipedia")
    if "error" in data:
        raise RuntimeError(f"Liquipedia API error: {data['error']}")
    return data["parse"]["wikitext"]["*"]


def balanced(text, start):
    """Return text[start:end] for the {{...}} template that opens at `start`."""
    depth, i = 0, start
    while i < len(text):
        if text.startswith("{{", i):
            depth += 1
            i += 2
        elif text.startswith("}}", i):
            depth -= 1
            i += 2
            if depth == 0:
                return text[start:i]
        else:
            i += 1
    return text[start:]


def kv(block, key):
    m = re.search(r"\|\s*" + key + r"\s*=\s*([^|\n}]*)", block)
    return m.group(1).strip() if m else None


def parse_liquipedia(wikitext):
    """-> list of {day, winner, lewisCode, mblCode, map}, in page order.

    Comments are stripped first: the page keeps a commented-out template for the
    next day, and counting it would invent seven games with no result."""
    text = re.sub(r"<!--.*?-->", "", wikitext, flags=re.S)
    games = []
    for dm in re.finditer(r"\|M\d+=\{\{Match", text):
        match_block = balanced(text, dm.start() + len(dm.group(0)) - len("{{Match"))
        date = re.search(r"\|\s*date\s*=\s*([A-Za-z]+ \d{1,2}, \d{4})", match_block)
        if not date:
            continue
        day = datetime.strptime(date.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
        for mm in re.finditer(r"\|map\d+\s*=\s*\{\{Map", match_block):
            blk = balanced(match_block, mm.end() - len("{{Map"))
            w = kv(blk, "winner")
            if w not in ("1", "2"):
                continue            # not played / not decided yet
            games.append({
                "day": day,
                "winner": "lewis" if w == "1" else "mbl",
                "lewisCode": (kv(blk, "civs1") or "").lower() or None,
                "mblCode": (kv(blk, "civs2") or "").lower() or None,
                "map": kv(blk, "map"),
            })
    return games


# ── aoe2companion ───────────────────────────────────────────────────────────
def players_of(match):
    return [p for t in match.get("teams", []) for p in t.get("players", [])]


def companion_game(match):
    lb = match.get("leaderboardName")
    started = match.get("started") or ""
    day = started[:10]
    if day < SERIES_START:
        return None
    if lb == "Unranked":
        pass
    elif lb == "1v1 Random Map" and day >= RANKED_COUNT_FROM:
        pass
    else:
        return None
    ps = players_of(match)
    if len(ps) != 2:
        return None
    by_id = {p.get("profileId"): p for p in ps}
    if LEWIS_ID not in by_id or MBL_ID not in by_id:
        return None
    lewis, mbl = by_id[LEWIS_ID], by_id[MBL_ID]
    if lewis.get("won") is True and mbl.get("won") is not True:
        winner = "lewis"
    elif mbl.get("won") is True and lewis.get("won") is not True:
        winner = "mbl"
    else:
        winner = None
    dur = None
    try:
        if match.get("finished"):
            a = datetime.fromisoformat(started.replace("Z", "+00:00"))
            b = datetime.fromisoformat(match["finished"].replace("Z", "+00:00"))
            dur = max(0, int((b - a).total_seconds()))
    except Exception:
        dur = None
    return {"id": match["matchId"], "day": day, "started": started, "dur": dur, "map": match.get("mapName"),
            "lewisCiv": lewis.get("civName"), "mblCiv": mbl.get("civName"), "winner": winner,
            "ranked": lb != "Unranked"}


def fetch_companion_games():
    games, seen = {}, 0
    for page in range(1, MAX_PAGES + 1):
        data = http_json(f"{COMPANION_API}?profile_ids={LEWIS_ID}&page={page}", COMPANION_UA, f"companion p{page}")
        matches = data.get("matches", [])
        if not matches:
            break
        seen += 1
        for m in matches:
            g = companion_game(m)
            if g:
                games[g["id"]] = g
        if (matches[-1].get("started") or "")[:10] < SERIES_START:
            break
        time.sleep(PAGE_DELAY)
    else:
        print("::warning::hit MAX_PAGES without reaching the series start")
    print(f"  aoe2companion: {len(games)} series games from {seen} pages")
    return sorted(games.values(), key=lambda g: g["started"])


# ── merge ───────────────────────────────────────────────────────────────────
def learn_civ_codes(lq_by_day, c_by_day):
    """Majority-vote Liquipedia code -> civ name from days where both sources
    logged the same number of games (so they line up one-to-one)."""
    votes = defaultdict(Counter)
    for day, lg in lq_by_day.items():
        cg = c_by_day.get(day, [])
        if len(lg) != len(cg):
            continue
        for a, b in zip(lg, cg):
            if a["lewisCode"] and b["lewisCiv"]:
                votes[a["lewisCode"]][b["lewisCiv"]] += 1
            if a["mblCode"] and b["mblCiv"]:
                votes[a["mblCode"]][b["mblCiv"]] += 1
    codes = {c: v.most_common(1)[0][0] for c, v in votes.items()}
    return codes


def align(lg, cg, codes):
    """Pair Liquipedia games with aoe2companion games for one Liquipedia day.

    Matches on the civ pairing first, so two games logged in a different order
    by the two sources still pair correctly; whatever is left is paired in
    order when the leftovers balance. Returns {liquipedia index: companion index}."""
    key_l = [(codes.get(a["lewisCode"]), codes.get(a["mblCode"])) for a in lg]
    key_c = [(b["lewisCiv"], b["mblCiv"]) for b in cg]
    pairs = {}
    used_c = set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, key_l, key_c, autojunk=False).get_opcodes():
        if tag == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                pairs[i] = j
                used_c.add(j)
    # Same civ pairing, different order.
    for i, k in enumerate(key_l):
        if i in pairs:
            continue
        for j, kc in enumerate(key_c):
            if j not in used_c and kc == k:
                pairs[i] = j
                used_c.add(j)
                break
    # Leftovers that balance one-to-one: pair in order (a civ recorded differently).
    left_l = [i for i in range(len(lg)) if i not in pairs]
    left_c = [j for j in range(len(cg)) if j not in used_c]
    if left_l and len(left_l) == len(left_c):
        pairs.update(zip(left_l, left_c))
    return pairs


def merge(lq, comp):
    lq_by_day, c_by_day = defaultdict(list), defaultdict(list)
    for g in lq:
        lq_by_day[g["day"]].append(g)
    for g in comp:
        c_by_day[g["day"]].append(g)
    codes = {**FALLBACK_CIV_CODES, **learn_civ_codes(lq_by_day, c_by_day)}
    name = lambda code: codes.get(code) if code else None

    last_day = max(lq_by_day) if lq_by_day else SERIES_START
    stats = Counter()
    out = []
    lq_days = sorted(lq_by_day)
    prev_day = ""
    for day in lq_days:
        lg = lq_by_day[day]
        # Liquipedia sometimes logs several calendar days under one entry (e.g.
        # ladder games from Nov 21-23 under "Nov 23"), so also offer it the
        # aoe2companion games from the days since the previous entry.
        gap = [c for d in sorted(c_by_day) if prev_day < d < day for c in c_by_day[d]]
        cg = gap + c_by_day.get(day, [])
        prev_day = day
        paired = align(lg, cg, codes)
        used_c = set(paired.values())
        for i, a in enumerate(lg):
            c = cg[paired[i]] if i in paired else None
            g = {
                "id": c["id"] if c else None,
                "day": day,
                "started": c["started"] if c else None,
                "dur": c["dur"] if c else None,
                "map": (c["map"] if c else None) or a["map"],
                "lewisCiv": name(a["lewisCode"]) or (c["lewisCiv"] if c else None),
                "mblCiv": name(a["mblCode"]) or (c["mblCiv"] if c else None),
                "winner": a["winner"],
                "src": "both" if c else "liquipedia",
            }
            if c and c["ranked"]:
                g["ranked"] = True
            if c and c["winner"] and c["winner"] != a["winner"]:
                g["disputed"] = True          # aoe2companion recorded the opposite winner
                stats["winnerDisputes"] += 1
            stats["matched" if c else "liquipediaOnly"] += 1
            out.append(g)
        extras = [c for j, c in enumerate(cg) if j not in used_c]
        if day == last_day:
            # Liquipedia's last day may be mid-edit: keep companion games it hasn't logged yet.
            for c in extras:
                if c["day"] == last_day:
                    out.append({**{k: c[k] for k in ("id", "day", "started", "dur", "map", "lewisCiv", "mblCiv", "winner")}, "src": "companion", **({"ranked": True} if c["ranked"] else {})})
                    stats["companionAfter"] += 1
                else:
                    stats["companionOnlyDropped"] += 1
        else:
            stats["companionOnlyDropped"] += len(extras)

    for day in sorted(c_by_day):
        if day > last_day:
            for c in c_by_day[day]:
                out.append({**{k: c[k] for k in ("id", "day", "started", "dur", "map", "lewisCiv", "mblCiv", "winner")}, "src": "companion", **({"ranked": True} if c["ranked"] else {})})
                stats["companionAfter"] += 1

    unresolved = sorted({c for g in lq for c in (g["lewisCode"], g["mblCode"]) if c and c not in codes})
    return out, last_day, stats, unresolved


def main():
    t0 = time.time()
    print("Fetching Liquipedia series page...")
    lq = parse_liquipedia(fetch_liquipedia_wikitext())
    lq_t = time.time()
    if not lq:
        raise RuntimeError("Parsed zero games from Liquipedia - refusing to overwrite data")
    lw = sum(1 for g in lq if g["winner"] == "lewis")
    print(f"  Liquipedia: {len(lq)} decided games, Lewis {lw} - {len(lq) - lw} MbL, through {max(g['day'] for g in lq)}")

    print("Fetching aoe2companion history...")
    comp = fetch_companion_games()

    games, last_day, stats, unresolved = merge(lq, comp)
    if unresolved:
        print(f"::warning::civ codes with no name: {unresolved}")

    out = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seriesStart": SERIES_START,
        "target": SERIES_TARGET,
        "liquipediaAsOf": last_day,
        "rankedFrom": RANKED_COUNT_FROM,
        "players": {"lewis": {"id": LEWIS_ID, "name": "Lewis"}, "mbl": {"id": MBL_ID, "name": "MbL"}},
        "meta": {"liquipediaGames": len(lq), **dict(stats)},
        "games": games,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    dec = [g for g in games if g["winner"]]
    l = sum(1 for g in dec if g["winner"] == "lewis")
    print(f"Wrote {len(games)} games ({len(dec)} decided): Lewis {l} - {len(dec) - l} MbL | {dict(stats)}")

    # The main pipeline's first Liquipedia parse call follows this script in the
    # workflow; stay inside Liquipedia's one-parse-per-30s limit.
    wait = 30 - (time.time() - lq_t)
    if wait > 0:
        time.sleep(wait)


if __name__ == "__main__":
    main()
