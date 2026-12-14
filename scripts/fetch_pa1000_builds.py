#!/usr/bin/env python3
"""Opening / follow-up / late-game unit data for the MbL vs Lewis "Play All 1000" series, read from game recordings.

For every series game that has a match id and is still inside Microsoft's recording-retention window
(about three weeks), this downloads one player's recording through the same aoe.ms replay link the Auto Scout
site uses, decodes it with the vendored replay tools, keeps a few hundred bytes of facts per player, and throws the
recording away. Output: data/pa1000_builds.json  (read by the Insights tab).

Per player and game it stores:
  - Feudal / Castle / Imperial click times (ms of game clock)
  - the first 16 units queued, plus the Man-at-Arms upgrade time  -> enough to re-run the opening rules later
  - units queued in four phases: feudal (everything before the Castle click), earlyCastle, lateCastle (the Castle
    phase split at its midpoint), imp.  Counts are units *queued* (a command), not units that came out.
  - the labels: opening (Fast Castle / Men-at-arms / Scouts / Archers / Other) and followUp (the unit line that
    dominates the next stretch of production).

Recordings expire, so labels are re-computable from the stored facts:  python scripts/fetch_pa1000_builds.py --reclassify

Usage:
  python scripts/fetch_pa1000_builds.py                      # nightly mode: fetch + decode anything new
  python scripts/fetch_pa1000_builds.py --reclassify         # recompute labels from stored facts, no network
  python scripts/fetch_pa1000_builds.py --local-zips DIR     # test: read DIR/<id>/<id>_<lewis|mbl>.zip, no network
Needs: pip install mgz numpy
"""
import argparse
import glob
import io
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts", "replay_tools"))
PA1000 = os.path.join(ROOT, "data", "pa1000.json")
OUT = os.path.join(ROOT, "data", "pa1000_builds.json")

LEWIS_ID, MBL_ID = 8793414, 251265
UA = {"User-Agent": "AoE2DataPipeline/1.0"}
RETENTION_DAYS = 23        # observed: games ~21 days old were still there, ~25 days old were gone
SLEEP_BETWEEN = 3.0        # seconds between replay requests
MAX_ZIP_BYTES = 8 * 1024 * 1024
MAX_RUN_SECONDS = 20 * 60  # stop cleanly well inside the Action's time limit; the rest waits for tomorrow
WINDOW_MS = 120 * 60000    # decode the whole game
PARSER_VERSION = 1         # bump when decoding/summarising changes in a way that needs recordings re-read

# ---- opening rules -------------------------------------------------------------------------------------------
SCOUT = {"Scout Cavalry", "Champi Scout", "Eagle Scout", "Camel Scout"}
INFANTRY = {"Militia", "Serjeant"}
RANGED = {"Archer", "Skirmisher"}
IGNORE_FOR_OPENING = {"Spearman", "Mangonel"}          # counters / siege don't define an opening
NOT_ARMY = {"Monk", "Mangonel", "Trebuchet", "Scorpion", "Battering Ram", "Bombard Cannon", "Petard", "Onager",
            "Siege Tower", "Capped Ram", "Siege Ram"}   # excluded when picking the dominant follow-up unit
FAST_CASTLE_BY = 15.5 * 60000      # Castle click by ~15:30 ...
FAST_CASTLE_MAX_UNITS = 6          # ... with at most this many military units queued before it
OPENING_UNITS = 10                 # the opening = the first N military units queued
FOLLOWUP_MIN_UNITS = 8             # early Castle needs at least this many army units to define the follow-up
FIRST_KEPT = 16                    # raw unit names kept so the opening rules can be re-run later
PHASE_TOP = 8                      # unit lines kept per phase


def classify_opening(rec):
    """Opening label from the stored facts (rec: one player's record)."""
    first = [u for u in rec["first"] if u not in IGNORE_FOR_OPENING][:OPENING_UNITS]
    c_inf = sum(u in INFANTRY for u in first)
    c_sc = sum(u in SCOUT for u in first)
    c_rng = sum(u in RANGED for u in first)
    castle, maa = rec.get("castle"), rec.get("maaTech")
    if castle is not None and castle <= FAST_CASTLE_BY and rec.get("preCastleUnits", 99) <= FAST_CASTLE_MAX_UNITS:
        return "Fast Castle"
    if first and first[0] in INFANTRY and (c_inf >= 4 or (maa is not None and maa <= 10 * 60000 and c_inf >= 3)):
        return "Men-at-arms"
    if c_sc >= 5:
        return "Scouts"
    if c_rng >= 5:
        return "Archers"
    return "Other"


def dominant(counts):
    best = [(n, u) for u, n in counts.items() if u not in NOT_ARMY]
    return max(best)[1] if best else None


def classify_followup(rec):
    """The unit line that dominates production after the opening: early Castle if there is enough of it,
    otherwise the rest of the Feudal phase (minus the opening's own units)."""
    ph = rec["phases"]
    early = ph["earlyCastle"]
    if sum(n for u, n in early["top"].items() if u not in NOT_ARMY) >= FOLLOWUP_MIN_UNITS:
        return dominant(early["top"])
    rest = dict(ph["feudal"]["top"])
    for u in [u for u in rec["first"] if u not in IGNORE_FOR_OPENING][:OPENING_UNITS]:
        if rest.get(u, 0) > 0:
            rest[u] -= 1
    rest = {u: n for u, n in rest.items() if n > 0}
    return dominant(rest) if sum(n for u, n in rest.items() if u not in NOT_ARMY) >= 3 else None


def label(rec):
    rec["opening"] = classify_opening(rec)
    rec["followUp"] = classify_followup(rec)


# ---- recording -> compact facts ------------------------------------------------------------------------------
def summarise_player(p, duration_ms):
    ages = {a["name"].split()[0]: a["click"] for a in p["ages"]}
    castle, imp = ages.get("Castle"), ages.get("Imperial")
    units = sorted(p["units"], key=lambda u: u["t"])
    seq = []
    for u in units:
        seq += [u["name"]] * u["n"]
    end_castle = imp if imp is not None else duration_ms
    mid = None if castle is None else castle + (end_castle - castle) // 2
    buckets = {"feudal": {}, "earlyCastle": {}, "lateCastle": {}, "imp": {}}
    for u in units:
        t = u["t"]
        if castle is None or t < castle:
            k = "feudal"
        elif t < mid:
            k = "earlyCastle"
        elif imp is None or t < imp:
            k = "lateCastle"
        else:
            k = "imp"
        buckets[k][u["name"]] = buckets[k].get(u["name"], 0) + u["n"]
    phases = {}
    for k, cnt in buckets.items():
        top = dict(sorted(cnt.items(), key=lambda kv: -kv[1])[:PHASE_TOP])
        phases[k] = {"total": sum(cnt.values()), "top": top}
    pre = sum(u["n"] for u in units if (castle is not None and u["t"] < castle) and u["name"] not in IGNORE_FOR_OPENING | NOT_ARMY)
    rec = {
        "feudal": ages.get("Feudal"), "castle": castle, "imp": imp,
        "maaTech": next((t["t"] for t in p["techs"] if t["name"] == "Man-at-Arms"), None),
        "preCastleUnits": pre,
        "first": seq[:FIRST_KEPT],
        "phases": phases,
    }
    label(rec)
    return rec


def who_is(name):
    n = (name or "").lower()
    if "lewis" in n and "mbl" not in n:
        return "lewis"
    if "mbl" in n and "lewis" not in n:
        return "mbl"
    return None


def decode_zip(zip_bytes_or_path, gid, game):
    """Decode one recording zip -> {"day", "lewis": rec, "mbl": rec, ...} (raises on anything unexpected)."""
    import replay_core as rc
    import build_order as bo
    with tempfile.TemporaryDirectory(prefix=f"rec{gid}_") as work:
        src = zip_bytes_or_path
        zf = zipfile.ZipFile(src if isinstance(src, str) else io.BytesIO(src))
        names = [n for n in zf.namelist() if n.endswith(".aoe2record")]
        if not names or any(".." in n or n.startswith("/") for n in zf.namelist()):
            raise ValueError("unexpected zip contents")
        zf.extract(names[0], work)
        path = os.path.join(work, names[0])
        rc.download_replay = lambda *a, **k: path                      # we already have the file
        stub = {"teams": [{"players": [{"name": "-a", "profileId": 0}, {"name": "-b", "profileId": 0}]}],
                "mapName": game.get("map"), "mapSizeName": None, "leaderboardName": "Unranked", "started": None}
        rc.match_info = lambda mid: stub                                # no extra aoe2companion request
        res = bo.analyze(gid, 0, WINDOW_MS, work)
    if len(res["players"]) != 2:
        raise ValueError(f"expected 2 players, found {len(res['players'])}")
    dur = res["match"]["duration_ms"]
    out = {"day": game["day"], "durationMs": dur}
    for p in res["players"]:
        who = who_is(p["name"])
        if who is None or who in out:
            raise ValueError(f"could not tell which player is Lewis/MbL from names {[q['name'] for q in res['players']]}")
        out[who] = summarise_player(p, dur)
    if "lewis" not in out or "mbl" not in out:
        raise ValueError("did not find both players")
    return out


# ---- network ---------------------------------------------------------------------------------------------------
class RateLimited(Exception):
    pass


def fetch_recording(gid):
    """Lewis's recording first, then MbL's. Returns bytes, or None if neither is available."""
    for pid in (LEWIS_ID, MBL_ID):
        time.sleep(SLEEP_BETWEEN)
        url = f"https://aoe.ms/replay/?gameId={gid}&profileId={pid}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                data = r.read(MAX_ZIP_BYTES + 1)
                if r.status == 200 and 0 < len(data) <= MAX_ZIP_BYTES:
                    return data
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RateLimited()
            if e.code not in (404, 403, 410):
                print(f"  {gid}: HTTP {e.code} for profile {pid}", flush=True)
        except Exception as e:
            print(f"  {gid}: {type(e).__name__} for profile {pid}", flush=True)
    return None


# ---- main --------------------------------------------------------------------------------------------------------
def load_store():
    if os.path.exists(OUT):
        d = json.load(open(OUT, encoding="utf-8"))
        d.setdefault("games", {})
        d.setdefault("failed", {})
        return d
    return {"games": {}, "failed": {}}


def save_store(store):
    store["version"] = 1
    store["generatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, OUT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reclassify", action="store_true", help="recompute labels from stored facts (no network)")
    ap.add_argument("--local-zips", metavar="DIR", help="test mode: read DIR/<id>/<id>_<lewis|mbl>.zip instead of downloading")
    args = ap.parse_args()
    store = load_store()

    if args.reclassify:
        for g in store["games"].values():
            for who in ("lewis", "mbl"):
                label(g[who])
        save_store(store)
        print(f"reclassified {len(store['games'])} games")
        return

    series = json.load(open(PA1000, encoding="utf-8"))["games"]
    by_id = {str(g["id"]): g for g in series if g["id"]}

    if args.local_zips:
        todo = []
        for z in sorted(glob.glob(os.path.join(args.local_zips, "*", "*.zip"))):
            gid = os.path.basename(os.path.dirname(z))
            if gid in by_id:
                todo.append((gid, z))
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
        todo = [(gid, None) for gid, g in by_id.items()
                if g["day"] >= cutoff and gid not in store["games"]
                and store["failed"].get(gid, {}).get("v") != PARSER_VERSION]
        todo.sort(key=lambda t: by_id[t[0]]["day"], reverse=True)       # newest first: those expire last
        print(f"{len(todo)} games to try (series games with a match id since {cutoff}, not yet decoded)", flush=True)

    started = time.time()
    added = unavailable = failed = 0
    for gid, zpath in todo:
        if time.time() - started > MAX_RUN_SECONDS:
            print("time budget used - the rest will be picked up on the next run", flush=True)
            break
        game = by_id[gid]
        try:
            data = zpath if zpath else fetch_recording(gid)
            if data is None:
                unavailable += 1
                continue
            store["games"][gid] = decode_zip(data, gid, game)
            store["failed"].pop(gid, None)
            added += 1
            print(f"  {game['day']} {gid}: "
                  f"Lewis {store['games'][gid]['lewis']['opening']} -> {store['games'][gid]['lewis']['followUp']}, "
                  f"MbL {store['games'][gid]['mbl']['opening']} -> {store['games'][gid]['mbl']['followUp']}", flush=True)
        except RateLimited:
            print("rate limited - stopping; the rest will be picked up on the next run", flush=True)
            break
        except Exception as e:
            failed += 1
            store["failed"][gid] = {"v": PARSER_VERSION, "why": f"{type(e).__name__}: {str(e)[:120]}"}
            print(f"  {gid}: could not decode ({type(e).__name__}: {str(e)[:120]})", flush=True)

    save_store(store)
    print(f"done: {added} decoded, {unavailable} no recording available, {failed} failed; "
          f"{len(store['games'])} games stored in data/pa1000_builds.json")


if __name__ == "__main__":
    main()
