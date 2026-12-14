"""Read an Age of Empires II: DE .aoe2record into plain Python data.

What this gives you (everything the file actually stores, nothing the game computes):
  - body operations: every command with game-clock ms, player, selected object ids, target, x/y
  - the recording player's chat/notification messages (age-ups, defeats, "Villager Created")
  - the header's starting object table (type id, object id, x, y) found by pattern scan
  - the header's terrain tile grid

Needs:  pip install mgz numpy      (mgz is only used for its command-stream decoder)
"""
import io
import json
import pkgutil
import re
import struct
import urllib.request
import zipfile
import zlib

import numpy as np
from mgz.fast import operation
from mgz.fast.enums import Operation

UA = {"User-Agent": "AoE2DataPipeline/1.0"}


def dataset():
    """Unit/building/tech/terrain names. The bundled list is older than the game, so some ids are missing."""
    return json.loads(pkgutil.get_data("aocref", "data/datasets/100.json"))


def download_replay(match_id, profile_id, out_dir):
    """Fetch the replay zip through the same aoe.ms link the site uses and unzip it. Returns the .aoe2record path."""
    import os
    os.makedirs(out_dir, exist_ok=True)
    url = f"https://aoe.ms/replay/?gameId={match_id}&profileId={profile_id}"
    zpath = os.path.join(out_dir, f"{match_id}.zip")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA)) as r, open(zpath, "wb") as f:
        f.write(r.read())
    with zipfile.ZipFile(zpath) as z:
        names = [n for n in z.namelist() if n.endswith(".aoe2record")]
        assert names and all(".." not in n and not n.startswith("/") for n in z.namelist())
        z.extract(names[0], out_dir)
    return os.path.join(out_dir, names[0])


def match_info(match_id):
    """Players, civs, ratings and settings from aoe2companion."""
    req = urllib.request.Request(f"https://data.aoe2companion.com/api/matches/{match_id}", headers=UA)
    return json.load(urllib.request.urlopen(req))


def read_header(path):
    d = open(path, "rb").read()
    hl, = struct.unpack("<I", d[:4])
    return d, hl, zlib.decompress(d[8:hl], -15)


def parse_body(d, hl):
    """-> list of (t_ms, kind, payload). kind: SYNC / ACTION / CHAT / VIEWLOCK / POSTGAME."""
    data = io.BytesIO(d[hl:])
    ops, t = [], 0
    while True:
        pos = data.tell()
        peek = data.read(4)
        if len(peek) < 4:
            break
        data.seek(pos)
        op_id, = struct.unpack("<I", peek)
        if op_id == 5:                       # START block: fixed 32 bytes in current DE builds
            data.seek(pos + 32)
            continue
        try:
            op, payload = operation(data)
        except EOFError:
            break
        if op == Operation.SYNC:
            inc, _, stats = payload
            t += inc
            ops.append((t, "SYNC", stats))
        elif op == Operation.ACTION:
            a, pl = payload
            ops.append((t, "ACTION", (a.name, pl)))
        elif op == Operation.CHAT:
            ops.append((t, "CHAT", payload.decode("utf-8", "replace")))
        elif op == Operation.VIEWLOCK:
            ops.append((t, "VIEWLOCK", payload))
        else:
            ops.append((t, op.name, payload))
    return ops


def player_names(hdr):
    """Player names in slot order (slot 1 first)."""
    out = []
    for ln, s in re.findall(rb"\x60\x0a([\x01-\x30])\x00([\x20-\x7e]+)", hdr):
        name = s[: ln[0]].decode("latin1")
        if name.startswith("NONE:") or name in out:
            continue
        out.append(name)
        if len(out) >= 8:
            break
    return out


def scan_objects(hdr, limit_xy=260):
    """Starting object table. Heuristic pattern scan -> {object_id: (type_id, x, y)}.
    Reliable for Town Centers, villagers, mines, relics, animals, trees; a few stray records can appear."""
    n = len(hdr)
    a = np.frombuffer(hdr, dtype=np.uint8)
    cand = np.nonzero((a[8:n - 20] >= 0x3F) & (a[8:n - 20] <= 0x43) & (a[12:n - 16] >= 0x3F) & (a[12:n - 16] <= 0x43))[0]
    out = {}
    for i in cand:
        i = int(i)
        if i < 16:
            continue
        x, y = struct.unpack_from("<ff", hdr, i + 5)
        if not (0.4 < x < limit_xy and 0.4 < y < limit_xy):
            continue
        oid, = struct.unpack_from("<I", hdr, i)
        ut, = struct.unpack_from("<H", hdr, i - 16)
        if 0 < oid < 80000 and ut:
            out.setdefault(oid, (ut, x, y))
    return out


def find_tiles(hdr, size):
    """Terrain grid: 'size*size' tiles of 10 bytes (terrain id at byte 0, elevation at byte 3). Located by its stride pattern."""
    a = np.frombuffer(hdr, dtype=np.uint8)
    n = len(a)
    eq = a[1:n - 1] == a[2:n]
    need = size * size
    for r in range(10):
        e = eq[r::10].astype(np.int8)
        m = np.concatenate(([0], e, [0]))
        d = np.diff(m)
        starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
        runs = ends - starts
        for j in np.nonzero(runs >= need)[0]:
            off = r + int(starts[j]) * 10
            t = a[off:off + need * 10].reshape(need, 10)
            return t[:, 0].reshape(size, size), t[:, 3].reshape(size, size)
    return None, None


def mmss(ms):
    s = int(ms // 1000)
    return f"{s // 60}:{s % 60:02d}"
