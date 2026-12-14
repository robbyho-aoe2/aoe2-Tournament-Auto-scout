# replay_tools (vendored)

`replay_core.py` and `build_order.py` are copied unchanged from the Auto Scout repo's `replay-tools/` folder
(same author). They decode an Age of Empires II: DE `.aoe2record` into ages, buildings, techs and unit queues.
`../fetch_pa1000_builds.py` uses them for the Lewis vs MbL "Play All 1000" opening stats.

Needs `pip install mgz numpy`. If the originals get fixed (new unit ids, etc.), re-copy them here.
