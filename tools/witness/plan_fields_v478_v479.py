#!/usr/bin/env python3
"""Does the LIVE engine read the v4.78/v4.79 plan fields THIS code emits?

tools/test_plan_fields_v478_v479.py proves our tables. It cannot prove the
engine agrees -- and the whole point of a plan field is that the engine reads
it. So this builds a payload out of plans produced by plans.neighbors() itself,
runs it through the engine the server is serving right now, and checks that the
field changed play. A field we offer that the engine ignores is worse than a
missing one: the sweep spends real time on it and reports "no improvement".

It fetches the engine from GET /api/v1/engine and REFUSES to run unless the
bytes hash to the sha that endpoint declares.

    python3 tools/witness/plan_fields_v478_v479.py
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

from abagent import plans  # noqa: E402

UA = {"User-Agent": "abagent-plan-witness/1.0"}
APS = plans.APS_CARD_ID
REAL = 97701
BOLT, BLANK, JUNK = 97901, 97902, 97903


def relic(i, n, cost=0, triggers=()):
    return {"card_id": i, "name": n, "cost": cost, "supertype": "Relic",
            "card_type": "permanent", "tags": ["relic"], "stats_json": None,
            "effects_json": {"passives": [], "triggers": list(triggers)}}


def build_payload() -> dict:
    cards = {
        APS: relic(APS, "V APS"), REAL: relic(REAL, "V Real"),
        # The Plantaxian Bolt shape, copied from main's build_v479_payload.py:
        # cost 901 so it is never cast, plays itself when DISCARDED, and deals
        # 20 on entry. Every Bolt a plan pitches is 20 damage, so the discard
        # pick is visible in the turn count.
        BOLT: relic(BOLT, "V Bolt", 901, [
            {"event": "on_enter", "condition": "in_play",
             "effect": {"type": "deal_damage_to_player", "amount": 20}},
            {"from": "hand", "event": "on_discard", "condition": "in_play",
             "effect": {"type": "play_self", "amount": 1}}]),
        BLANK: relic(BLANK, "V Blank", 900), JUNK: relic(JUNK, "V Junk", 902),
    }
    aps_deck = [APS] * 20 + [REAL] * 20
    base = {"play_priority": "card_order", "card_order": [REAL, APS]}
    pair = plans.neighbors({**base, "aps_first": False}, "aps_first",
                           [True, False], aps_deck, {})
    assert len(pair) == 1 and pair[0]["aps_first"] is True, pair
    assert plans.is_live_field(pair[0], "aps_first", aps_deck, {})

    pitch_deck = [BOLT] * 10 + [BLANK] * 15 + [JUNK] * 15
    seeded = plans.neighbors({"play_priority": "cheapest", "discard_priority": "random"},
                             "discard_priority", ["custom_order"], pitch_deck, {})
    assert len(seeded) == 1 and seeded[0].get("discard_order"), seeded

    slots = {
        "APSON": (aps_deck, pair[0]),
        "APSOFF": (aps_deck, {**base, "aps_first": False}),
        "SEEDED": (pitch_deck, {**seeded[0], "play_priority": "cheapest"}),
        # The same value with NO list -- main's own fixture calls this case
        # "EMPTY ... same as OTHER", i.e. the lowest-cost tiebreak.
        "UNSEEDED": (pitch_deck, {"play_priority": "cheapest",
                                  "discard_priority": "custom_order"}),
        "CHEAPEST": (pitch_deck, {"play_priority": "cheapest",
                                  "discard_priority": "cheapest"}),
        "OPP": ([REAL] * 40, {"play_priority": "cheapest"}),
        "OPPB": ([BLANK] * 40, {"play_priority": "cheapest"}),
    }
    seeds = (1, 2, 3, 42, 777, 91)
    matches = [{"match_id": f"{a}-OPP_s{s}", "slot_a": a, "slot_b": "OPP", "seed": s}
               for a in ("APSON", "APSOFF") for s in seeds]
    matches += [{"match_id": f"{a}-OPPB_s{s}", "slot_a": a, "slot_b": "OPPB", "seed": s}
                for a in ("SEEDED", "UNSEEDED", "CHEAPEST") for s in seeds]
    return {"cards": {str(k): v for k, v in cards.items()},
            "slots": [{"slot_id": k, "cards": d, "battle_plan": p, "champion_id": None}
                      for k, (d, p) in slots.items()],
            "matches": matches, "chaos_effect": None}


def main() -> int:
    meta = json.load(urllib.request.urlopen(
        urllib.request.Request("https://autobattle.online/api/v1/engine", headers=UA), timeout=30))
    raw = urllib.request.urlopen(
        urllib.request.Request(meta["engine_url"], headers=UA), timeout=120).read()
    got = hashlib.sha256(raw).hexdigest()
    print(f"engine {meta['engine_version']}  sha {got[:16]}")
    if got != meta["engine_sha256"]:
        print(f"REFUSING: fetched sha {got} != declared {meta['engine_sha256']}")
        return 2
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "engine.js").write_bytes(raw)
        (d / "payload.json").write_text(json.dumps(build_payload()))
        r = subprocess.run(
            ["node", str(HERE / "plan_fields_v478_v479.js"), str(d / "engine.js"),
             str(d / "payload.json")], capture_output=True, text=True)
        print(r.stdout.rstrip())
        if r.stderr.strip():
            print(r.stderr.rstrip(), file=sys.stderr)
        return r.returncode


if __name__ == "__main__":
    sys.exit(main())
