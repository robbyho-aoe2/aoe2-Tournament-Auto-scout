"""Turn one replay into a build-order data file for a time window (default: the first 11 game-minutes).

    python build_order.py MATCH_ID PROFILE_ID [window_minutes] > out/MATCH_ID.json

MATCH_ID / PROFILE_ID are the two numbers in the site's replay link: aoe.ms/replay/?gameId=...&profileId=...
PROFILE_ID is whose recording you download. That player is the "recorder", and the game's own notifications
("Villager Created", age-ups) only exist for them, which is why their villager timeline is the most exact.

How the villager allocation is rebuilt (the file never says "villager X is on wood"):
  1. When each villager was made: the recorder's own "Villager Created" messages; for everyone else the queue
     commands replayed at 25 s per villager, with the Town Center blocked while an age-up researches.
  2. A new villager goes wherever the Town Center rally point was pointing when it came out.
  3. Every gather/build command lists the object ids it was given. Those ids are matched back to production
     order, so a later group order moves the right villagers.
It is an estimate. Villagers that never get an explicit command are assumed to stay on their rally point.
"""
import json
import math
import re
import sys
import os
from collections import Counter, defaultdict

import replay_core as rc

# ids the bundled unit list does not know yet (names taken from the game's own messages / the Inca)
BUILDING_NAMES = {2556: "Settlement", 1889: "Mule Cart"}
UNIT_NAMES = {2550: "Champi Scout", 1963: "Llama"}
TECH_NAMES = {1402: "Champi Runner", 1351: "Champi Warrior", 1352: "Elite Champi Warrior"}

MILITARY_BLD = {"Barracks", "Archery Range", "Stable", "Siege Workshop", "Castle", "Krepost", "Donjon"}
DROPOFF_BLD = {"Lumber Camp", "Mining Camp", "Mill", "Settlement", "Mule Cart", "Dock", "Folwark"}
AGE_TECH = {101: "Feudal Age", 102: "Castle Age", 103: "Imperial Age"}
FOOD_NAMES = {"Wild Boar", "Deer", "Goose", "Sheep", "Goat", "Pig", "Cow A", "Cow B", "Cow C", "Cow D", "Llama", "Fruit Bush", "Forage Bush", "Javelina", "Zebra", "Ostrich", "Gazelle", "Elephant", "Turkey", "Ibex", "Wild Horse", "Wild Camel", "Wild Bactrian Camel", "Rhinoceros"}
VILLAGER_TYPES = {83, 293}


def analyze(match_id, profile_id, window_ms=660000, workdir=None):
    workdir = workdir or os.path.join(os.path.dirname(__file__), "out", str(match_id))
    info = rc.match_info(match_id)
    path = rc.download_replay(match_id, profile_id, workdir)
    d, hl, hdr = rc.read_header(path)
    ops = rc.parse_body(d, hl)
    ds = rc.dataset()
    OBJ, TECH = ds["objects"], ds["technologies"]
    objs = rc.scan_objects(hdr)

    # ---- players, in slot order
    api = [p for t in info["teams"] for p in t["players"]]
    names = rc.player_names(hdr)[: len(api)]
    by_name = {p["name"].lower(): p for p in api}
    players = []
    for i, nm in enumerate(names, 1):
        a = by_name.get(nm.lower()) or {}
        players.append(dict(slot=i, name=nm, civ=a.get("civName"), rating=a.get("rating"), won=a.get("won"),
                            profile=a.get("profileId"), team=a.get("team")))
    recorder = next((p["slot"] for p in players if p["profile"] == int(profile_id)), 1)

    # ---- start Town Centers (type 109), villagers, scouts, in slot order
    tcs = sorted(o for o, (ut, x, y) in objs.items() if ut == 109 and o > 1000)[: len(players)]
    for p, tid in zip(players, tcs):
        p["tc_id"], p["tc"] = tid, [objs[tid][1], objs[tid][2]]
    known = {"Gold Mine", "Stone Mine", "Relic"} | FOOD_NAMES
    thr = max(o for o, (ut, x, y) in objs.items() if OBJ.get(str(ut)) in known)      # ids above the last map resource are created in-game
    start_vills = {}
    for p in players:
        tx, ty = p["tc"]
        start_vills[p["slot"]] = sorted(o for o, (ut, x, y) in objs.items() if ut in VILLAGER_TYPES and math.dist((x, y), (tx, ty)) < 14)

    acts = [(t, a, pl) for t, k, (a, pl) in [(t, k, v) for t, k, v in ops if k == "ACTION"]]
    chat = [(t, m) for t, k, m in ops if k == "CHAT"]

    # ---- age-up completion times, from the game's own messages (all players)
    age_done = defaultdict(dict)
    for t, m in chat:
        g = re.search(r"player_id,(\d+),\d+> advanced to the (\w+) Age", m)
        if g:
            age_done[int(g.group(1))][g.group(2) + " Age"] = t
    rec_vill = [t for t, m in chat if m == "--Villager Created--"]

    def tname(unit_id):
        return UNIT_NAMES.get(unit_id) or OBJ.get(str(unit_id)) or f"unit {unit_id}"

    def bname(bid):
        return BUILDING_NAMES.get(bid) or OBJ.get(str(bid)) or f"building {bid}"

    animal_ids = [o for o, (ut, x, y) in objs.items() if (OBJ.get(str(ut)) or "") in FOOD_NAMES]
    a_lo, a_hi = (min(animal_ids), max(animal_ids)) if animal_ids else (0, 0)

    LABELS = {"Wild Boar": "lure boar", "Deer": "deer", "Goose": "goose", "Sheep": "sheep", "Llama": "llama", "Fruit Bush": "berries",
              "Forage Bush": "berries", "Javelina": "lure javelina", "Zebra": "zebra", "Ostrich": "ostrich", "Gazelle": "gazelle",
              "Elephant": "lure elephant", "Rhinoceros": "lure rhinoceros", "Turkey": "turkey", "Ibex": "ibex", "Elk": "elk",
              "Wild Horse": "wild horse", "Wild Camel": "wild camel", "Wild Bactrian Camel": "wild camel"}

    def obj_class(oid, p):
        """(resource, label) for a target object, or None."""
        o = objs.get(oid)
        if not o:
            return None
        ut, x, y = o
        nm = OBJ.get(str(ut)) or ""
        if nm in FOOD_NAMES:
            return "food", LABELS.get(nm, nm.lower())
        if "Tree" in nm or nm in ("Bush A", "Bush B"):     # 'Bush B' ringed round each Town Center = straggler trees
            return "wood", "trees"
        if nm == "Gold Mine":
            return "gold", "gold"
        if nm == "Stone Mine":
            return "stone", "stone"
        if not nm:                                           # type newer than the bundled list
            if math.dist((x, y), p["tc"]) <= 8:              # one animal beside the Town Center at the start
                return "food", ("llama" if p.get("civ") == "Inca" else "livestock")
            if a_lo <= oid <= a_hi:                          # inside the block of map animals
                return "food", "hunt"
        return None

    def res_of_obj(oid, p):
        c = obj_class(oid, p)
        return c[0] if c else None

    res_pts = [(x, y, c[0], c[1]) for o, (ut, x, y) in objs.items() if (c := obj_class(o, players[0])) and 0 < x < 260]
    # drop-off buildings are placed beside static resources, never beside animals that wander
    static_pts = [(x, y, c[0], c[1]) for o, (ut, x, y) in objs.items()
                  if (c := obj_class(o, players[0])) and 0 < x < 260 and (OBJ.get(str(ut)) or "") not in FOOD_NAMES - {"Fruit Bush", "Forage Bush"} and OBJ.get(str(ut))]

    farm_builds = [(t, pl["x"], pl["y"]) for t, a, pl in acts if a == "BUILD" and pl.get("x", -1) > 0 and bname(pl["building_id"]) == "Farm"]

    def classify(p, pl, t=None):
        tid = pl.get("target_id", -1)
        r = obj_class(tid, p) if tid > 0 else None
        if r:
            return r
        if tid > 0:                      # aimed at something that is not a map resource
            if tid not in objs and t is not None and pl.get("x", -1) >= 0 and any(
                    ft <= t and math.dist((fx, fy), (pl["x"], pl["y"])) <= 2.5 for ft, fx, fy in farm_builds):
                return "food", "farm"    # a farm built in game
            return None
        x, y = pl.get("x", -1), pl.get("y", -1)
        if x >= 0:
            best = min(res_pts, key=lambda q: math.dist((x, y), (q[0], q[1])), default=None)
            if best and math.dist((x, y), (best[0], best[1])) <= 3:
                return best[2], best[3]
        return None

    # ---- per-player pass
    out_players = []
    first_mil = {}
    for p in players:
        s = p["slot"]
        mine = [(t, a, pl) for t, a, pl in acts if pl.get("player_id") == s and t <= window_ms + 60000]
        q_units = [(t, pl) for t, a, pl in mine if a == "DE_QUEUE" and pl["unit_id"] not in VILLAGER_TYPES]
        first_mil[s] = min((t for t, pl in q_units), default=None)

    for p in players:
        s = p["slot"]
        mine = [(t, a, pl) for t, a, pl in acts if pl.get("player_id") == s and t <= window_ms]
        # age clicks / completions
        ages = []
        for t, a, pl in mine:
            if a == "RESEARCH" and pl["technology_id"] in AGE_TECH:
                nm = AGE_TECH[pl["technology_id"]]
                ages.append(dict(name=nm, click=t, done=age_done[s].get(nm)))
        p["ages"] = ages
        busy = [(x["click"], x["done"] or x["click"] + 130000) for x in ages]
        # villager creation times
        vq = [(t, pl["amount"]) for t, a, pl in mine if a == "DE_QUEUE" and pl["unit_id"] in VILLAGER_TYPES]
        if s == recorder:
            created = [t for t in rec_vill if t <= window_ms]
        else:
            created, free = [], 0
            for t, n in vq:
                for _ in range(n):
                    st = max(t, free)
                    for b0, b1 in busy:                                  # TC is researching: queue resumes afterwards
                        if t >= b0 and st < b1:
                            st = b1
                    fin = st + 25000
                    if any(b0 < fin <= b0 + 30000 and st < b0 for b0, b1 in busy):   # was still training when the age-up took the TC
                        continue
                    free = fin
                    created.append(fin)
            created = [c for c in created if c <= window_ms]
        p["_created"] = created

    # ---- id -> creation index
    def new_ids(p):
        s = p["slot"]
        lim = (first_mil[s] + 30000) if first_mil[s] else window_ms
        ids = set()
        for t, a, pl in acts:
            if t > min(lim, window_ms) or pl.get("player_id") != s or not pl.get("object_ids"):
                continue
            if a == "BUILD" or (a == "ORDER" and classify(p, pl)):
                ids.update(v for v in pl["object_ids"] if thr < v < 100000)
        return sorted(ids)

    rec = players[recorder - 1]
    rec_ids = new_ids(rec)
    anchors = list(zip(rec_ids, rec["_created"]))
    idmaps = {recorder: {v: i + 1 for i, v in enumerate(rec_ids[: len(rec["_created"])])}}
    for p in players:
        if p["slot"] == recorder:
            continue
        m = {}
        for v in new_ids(p):
            lo = [(i, t) for i, t in anchors if i < v]
            hi = [(i, t) for i, t in anchors if i > v]
            (li, lt), (ui, ut_) = (max(lo) if lo else (None, -1)), (min(hi) if hi else (None, 10 ** 9))
            est = lt + (v - li) / (ui - li) * (ut_ - lt) if (li and ui) else (lt if li else ut_)
            cands = [k for k, c in enumerate(p["_created"]) if lt < c <= ut_ + 1500]
            if cands:
                m[v] = min(cands, key=lambda k: abs(p["_created"][k] - est)) + 1
        idmaps[p["slot"]] = m

    # ---- allocation engine
    for p in players:
        s = p["slot"]
        created = p["_created"]
        events = []
        for t, a, pl in acts:
            if t > window_ms or pl.get("player_id") != s:
                continue
            ids = pl.get("object_ids") or []
            if a == "GATHER_POINT" and ids[:1] == [p["tc_id"]]:
                events.append((t, "rally", classify(p, pl, t), pl))
            elif a == "ORDER" and ids:
                c = classify(p, pl, t)
                if c:
                    events.append((t, "order", c, pl))
            elif a == "BUILD" and ids:
                nm = bname(pl["building_id"])
                if nm in ("Lumber Camp", "Mill", "Mining Camp", "Farm", "Settlement"):
                    near = min(static_pts, key=lambda q: math.dist((pl["x"], pl["y"]), (q[0], q[1])), default=None)
                    c = {"Lumber Camp": ("wood", "trees"), "Mill": ("food", "berries"), "Farm": ("food", "farm")}.get(nm) \
                        or ((near[2], near[3]) if near else None)
                    if c:
                        events.append((t, "order", c, pl))
        creations = [(c, "create", None, None) for c in created]
        state, key_of, rally = {}, {}, None
        start_label = None
        for i, vid in enumerate(start_vills[s]):
            state[("s", i)] = "food"
            key_of[vid] = ("s", i)
        timeline, last_snap = [], -1
        reassign, rally_log, created_to = [], [], []
        idmap = idmaps[s]
        for t, kind, c, pl in sorted(creations + events, key=lambda e: (e[0], 0 if e[1] == "create" else 1)):
            if kind == "create":
                r_ = rally or ("food", "food")
                state[("n", len([k for k in state if k[0] == "n"]))] = r_[0]
                created_to.append(dict(t=t, to=r_[0], label=r_[1]))
            elif kind == "rally":
                if c and c != rally:
                    rally_log.append(dict(t=t, to=c[0], label=c[1]))
                rally = c or rally
            else:
                moved, frm = 0, Counter()
                for vid in pl["object_ids"]:
                    k = key_of.get(vid) or (("n", idmap[vid] - 1) if vid in idmap else None)
                    if k in state and state[k] != c[0]:
                        frm[state[k]] += 1
                        state[k] = c[0]
                        moved += 1
                if moved:
                    reassign.append(dict(t=t, n=moved, to=c[0], label=c[1], frm=dict(frm)))
                if start_label is None and t <= 40000 and any(v in key_of for v in pl["object_ids"]):
                    start_label = c[1]
            cnt = Counter(state.values())
            timeline.append((t, cnt.get("food", 0), cnt.get("wood", 0), cnt.get("gold", 0), cnt.get("stone", 0)))
        p["villagers"] = dict(created=created, created_to=created_to, timeline=timeline, rally=rally_log, reassign=reassign,
                              start=len(start_vills[s]), start_label=start_label or (rally_log[0]["label"] if rally_log else "food"))

        # ---- buildings / techs / units / ages
        blds, techs, units = [], [], []
        for t, a, pl in acts:
            if t > window_ms or pl.get("player_id") != s:
                continue
            if a == "BUILD" and pl.get("x", -1) > 0:
                nm = bname(pl["building_id"])
                kind = "military" if nm in MILITARY_BLD else "dropoff" if nm in DROPOFF_BLD else "house" if nm == "House" else "farm" if nm == "Farm" else "tc" if nm == "Town Center" else "other"
                b = dict(t=t, name=nm, kind=kind, x=round(pl["x"]), y=round(pl["y"]))
                if kind == "dropoff":
                    near = min(static_pts, key=lambda q: math.dist((pl["x"], pl["y"]), (q[0], q[1])), default=None)
                    b["serves"] = near[3] if near else None
                blds.append(b)
            elif a == "RESEARCH" and pl["technology_id"] not in AGE_TECH:
                techs.append(dict(t=t, name=TECH_NAMES.get(pl["technology_id"]) or TECH.get(str(pl["technology_id"])) or f"tech {pl['technology_id']}"))
            elif a == "DE_QUEUE" and pl["unit_id"] not in VILLAGER_TYPES:
                units.append(dict(t=t, name=tname(pl["unit_id"]), n=pl["amount"]))
        p["buildings"], p["techs"], p["units"] = blds, techs, units
        del p["_created"]

    res = dict(
        match=dict(id=int(match_id), map=info.get("mapName"), size=info.get("mapSizeName"), duration_ms=ops[-1][0],
                   leaderboard=info.get("leaderboardName"), started=info.get("started"), window_ms=window_ms),
        recorder=recorder, players=players)
    return res


if __name__ == "__main__":
    mid, pid = sys.argv[1], sys.argv[2]
    win = int(float(sys.argv[3]) * 60000) if len(sys.argv) > 3 else 660000
    print(json.dumps(analyze(mid, pid, win), indent=1))
