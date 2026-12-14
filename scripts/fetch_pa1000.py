#!/usr/bin/env python3
"""
Builds data/pa1000.json: every game of the MbL vs Lewis "Play All 1000" series.

The series is played in private Unranked lobbies, so there is no ranked
ladder to filter on. A game counts as part of the series when it is an
Unranked, 2-player match between exactly Lewis and MbL that started on or
after SERIES_START (their earlier head-to-heads were normal ranked ladder
games and are deliberately excluded).

Data comes from the same public aoe2companion API the main Auto Scout uses.
Pages Lewis's history newest-first and stops once it passes the series start
(or, on incremental runs, a couple of days before the newest game already on
file, so a game that was still in progress last run gets its result filled in).

No dependencies - stdlib only.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

LEWIS_ID = 8793414
MBL_ID = 251265
SERIES_START = "2026-08-31"      # first Unranked Lewis-vs-MbL game of the series
SERIES_TARGET = 1000
API = "https://data.aoe2companion.com/api/matches"
HEADERS = {"User-Agent": "AoE2DataPipeline/1.0"}
PAGE_DELAY = 1.0                 # seconds between pages
MAX_PAGES = 200                  # hard safety stop
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "pa1000.json")


def get_page(page):
    url = f"{API}?profile_ids={LEWIS_ID}&page={page}"
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or e.code >= 500:
                wait = [10, 30, 60, 90, 120][attempt]
                print(f"  HTTP {e.code} on page {page}; waiting {wait}s (attempt {attempt + 1}/5)", flush=True)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            wait = [5, 15, 30, 60, 90][attempt]
            print(f"  network error on page {page}: {e}; waiting {wait}s", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"gave up on page {page}: {last}")


def players_of(match):
    return [p for t in match.get("teams", []) for p in t.get("players", [])]


def to_game(match):
    """Reduce a raw API match to the compact record the page needs, or None."""
    if match.get("leaderboardName") != "Unranked":
        return None
    ps = players_of(match)
    if len(ps) != 2:
        return None
    by_id = {p.get("profileId"): p for p in ps}
    if LEWIS_ID not in by_id or MBL_ID not in by_id:
        return None
    started = match.get("started") or ""
    if started[:10] < SERIES_START:
        return None
    lewis, mbl = by_id[LEWIS_ID], by_id[MBL_ID]
    if lewis.get("won") is True and mbl.get("won") is not True:
        winner = "lewis"
    elif mbl.get("won") is True and lewis.get("won") is not True:
        winner = "mbl"
    else:
        winner = None            # still in progress, abandoned, or not recorded
    dur = None
    try:
        if match.get("finished") and match.get("started"):
            a = datetime.fromisoformat(match["started"].replace("Z", "+00:00"))
            b = datetime.fromisoformat(match["finished"].replace("Z", "+00:00"))
            dur = max(0, int((b - a).total_seconds()))
    except Exception:
        dur = None
    return {
        "id": match["matchId"],
        "started": started,
        "dur": dur,
        "map": match.get("mapName"),
        "lewisCiv": lewis.get("civName"),
        "mblCiv": mbl.get("civName"),
        "winner": winner,
    }


def load_existing():
    try:
        with open(OUT, encoding="utf-8") as f:
            return {g["id"]: g for g in json.load(f).get("games", [])}
    except (OSError, ValueError, KeyError):
        return {}


def main():
    games = load_existing()
    print(f"Loaded {len(games)} games already on file.")

    # Where to stop paging: the series start, or - when we already have games -
    # two days before the newest one on file (re-reads recent games so a match
    # that was in progress last run gets its result).
    stop_before = SERIES_START
    if games:
        newest = max(g["started"] for g in games.values())
        newest_dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        stop_before = max(SERIES_START, (newest_dt - timedelta(days=2)).strftime("%Y-%m-%d"))
    print(f"Paging Lewis's history back to {stop_before}.")

    seen_pages = 0
    for page in range(1, MAX_PAGES + 1):
        data = get_page(page)
        matches = data.get("matches", [])
        if not matches:
            break
        seen_pages += 1
        for m in matches:
            g = to_game(m)
            if g:
                games[g["id"]] = g
        oldest = (matches[-1].get("started") or "")[:10]
        if oldest and oldest < stop_before:
            break
        time.sleep(PAGE_DELAY)
    else:
        print("::warning::hit MAX_PAGES without reaching the series start")

    ordered = sorted(games.values(), key=lambda g: g["started"])
    out = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seriesStart": SERIES_START,
        "target": SERIES_TARGET,
        "players": {
            "lewis": {"id": LEWIS_ID, "name": "Lewis"},
            "mbl": {"id": MBL_ID, "name": "MbL"},
        },
        "games": ordered,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    decided = [g for g in ordered if g["winner"]]
    lw = sum(1 for g in decided if g["winner"] == "lewis")
    print(f"Wrote {len(ordered)} games ({len(decided)} with a result) from {seen_pages} pages. "
          f"Lewis {lw} - {len(decided) - lw} MbL.")


if __name__ == "__main__":
    main()
