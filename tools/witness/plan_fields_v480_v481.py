#!/usr/bin/env python3
"""Does the LIVE engine read the v4.80/v4.81 plan fields THIS code emits?

tools/test_plan_fields_v480_v481.py proves our tables and our deck gates. It
cannot prove the engine agrees, and the whole point of a plan field is that the
engine reads it. A field we offer that the engine ignores is worse than a
missing one: the sweep spends a cohort on it and reports "no improvement".

So every plan below comes out of plans.neighbors() -- the same call the sweep
makes -- and every ON deck is one plans.is_live_field() calls live. Then the
engine the server is serving RIGHT NOW decides.

The card shapes are main's, copied from shell/regression/build_v480_payload.py
and build_v481_payload.py, because a fixture whose behaviour main has already
pinned on three engines is worth more than one I invent. The log phrases the
checker greps are main's too. What is ours is the plan dicts and the gates.

Two CONTROLS matter as much as the positives, and both are main's design: a
Squire can pay its own utilise cost, and a Daze stuns its owner's permanent
rather than an enemy's, so neither flag may change either game. A flag that
changes a game it should not is as wrong as one the engine ignores.

It fetches the engine from GET /api/v1/engine and REFUSES to run unless the
bytes hash to the sha that endpoint declares.

    python3 tools/witness/plan_fields_v480_v481.py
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
SEEDS = (1, 2, 3, 42, 777, 91)

# main's ids, kept identical so a log line means the same thing in both repos.
KNIGHT, SHRINE, RITE, SQUIRE, BLANK = 98001, 98002, 98003, 98004, 98005
LINE, WORKER, TAP = 98006, 98007, 98008
AXE, DAZE, BRUTE, PLAIN = 98101, 98103, 98104, 98106
BODY = {"melee": 0, "armor": 0, "health": 50}


def card(i, n, cost, st, triggers=(), stats=None, passives=()):
    perm = st != "Spell"
    return {"card_id": i, "name": n, "cost": cost, "supertype": st,
            "card_type": "permanent" if perm else "spell", "tags": [st.lower()],
            "stats_json": stats,
            "effects_json": {"passives": list(passives), "triggers": list(triggers)}}


def oe(eff):
    return {"event": "on_enter", "effect": eff, "condition": "in_play"}


def dmg(n):
    return [{"type": "deal_damage_to_player", "amount": n}]


def cards() -> dict:
    return {
        KNIGHT: card(KNIGHT, "V Knight", 2, "Creature",
                     [oe({"type": "pay_honor_and", "amount": 5, "then": dmg(30)})], BODY),
        SHRINE: card(SHRINE, "V Shrine", 1, "Relic",
                     [{"event": "each_turn", "condition": "in_play",
                       "effect": {"type": "gain_honor", "amount": 1}}]),
        RITE: card(RITE, "V Rite", 1, "Spell",
                   [oe({"type": "sacrifice_and", "target_supertype": "creature",
                        "then": dmg(25)})]),
        SQUIRE: card(SQUIRE, "V Squire", 1, "Creature",
                     [oe({"type": "utilize_and", "target_supertype": "creature",
                          "then": dmg(5)})], BODY),
        BLANK: card(BLANK, "V Blank", 900, "Relic"),
        LINE: card(LINE, "V Line", 2, "Relic", passives=[
            {"type": "on_self_utilized", "effect": {"type": "deal_damage_to_player",
                                                    "amount": 3}}]),
        WORKER: card(WORKER, "V Worker", 1, "Creature", [], BODY),
        TAP: card(TAP, "V Tap", 1, "Spell",
                  [oe({"type": "utilize_and", "target_supertype": "permanent",
                       "then": dmg(1)})]),
        AXE: card(AXE, "W Axe", 1, "Creature",
                  [oe({"type": "deal_damage_to_random_tagged", "tag": "creature",
                       "amount": 2})], BODY),
        DAZE: card(DAZE, "W Daze", 1, "Spell",
                   [oe({"type": "stun_permanent", "side": "own", "amount": 1})]),
        BRUTE: card(BRUTE, "W Brute", 3, "Creature", [], BODY),
        PLAIN: card(PLAIN, "W Worker", 1, "Creature", [], BODY),
    }


def flip(base: dict, field: str, deck: list[int], catalog: dict) -> dict:
    """The ON plan, produced the way the sweep produces it.

    neighbors() excludes the plan it is given, so a base that sets the field
    False yields exactly one variation: the True one. Asserting that is how we
    know the sweep would actually offer this plan, rather than that we can
    write the key by hand.
    """
    got = plans.neighbors({**base, field: False}, field, [True, False], deck, catalog)
    assert len(got) == 1 and got[0][field] is True, (field, got)
    assert plans.is_live_field(got[0], field, deck, catalog), \
        f"our own gate calls {field} DEAD for this deck -- the witness would prove nothing"
    return got[0]


def build_payload() -> dict:
    c = cards()
    catalog = {cid: {"effects_json": v["effects_json"]} for cid, v in c.items()}
    off = {"play_priority": "cheapest"}
    lowcost = {"play_priority": "cheapest", "cost_preference": "lowest_cost"}

    kd = [KNIGHT] * 10 + [SHRINE] * 10 + [BLANK] * 20
    rd = [RITE] * 10 + [BLANK] * 30
    sd = [SQUIRE] * 10 + [BLANK] * 30
    ud = [LINE] * 5 + [WORKER] * 5 + [TAP] * 10 + [BLANK] * 20
    ad = [AXE] * 10 + [BLANK] * 30
    dd = [DAZE] * 10 + [PLAIN] * 10 + [BLANK] * 20

    HOLD_PAY, HOLD_EFF, UTIL = ("hold_until_payable", "hold_effects_without_target",
                                "utilize_rewarded_first")
    slots = {
        "KOFF": (kd, off),   "KON": (kd, flip(off, HOLD_PAY, kd, catalog)),
        "ROFF": (rd, off),   "RON": (rd, flip(off, HOLD_PAY, rd, catalog)),
        # CONTROL: a Squire may utilise itself, so the bonus is always payable.
        "SOFF": (sd, off),   "SON": (sd, flip(off, HOLD_PAY, sd, catalog)),
        "AOFF": (ad, off),   "AON": (ad, flip(off, HOLD_EFF, ad, catalog)),
        # CONTROL: a self-stun is not an enemy target effect.
        "DOFF": (dd, off),   "DON": (dd, flip(off, HOLD_EFF, dd, catalog)),
        "UOFF": (ud, off),   "UON": (ud, flip(off, UTIL, ud, catalog)),
        "UCOFF": (ud, lowcost), "UCON": (ud, flip(lowcost, UTIL, ud, catalog)),
        "OPP": ([BLANK] * 40, off),
        "OPPB": ([BRUTE] * 8 + [BLANK] * 32, off),
    }
    blank_side = ("KOFF", "KON", "ROFF", "RON", "SOFF", "SON",
                  "UOFF", "UON", "UCOFF", "UCON")
    matches = [{"match_id": f"{a}-OPP_s{s}", "slot_a": a, "slot_b": "OPP", "seed": s}
               for a in blank_side for s in SEEDS]
    matches += [{"match_id": f"{a}-OPP_s{s}", "slot_a": a, "slot_b": "OPPB", "seed": s}
                for a in ("AOFF", "AON", "DOFF", "DON") for s in SEEDS]
    return {"cards": {str(k): v for k, v in c.items()},
            "slots": [{"slot_id": k, "cards": d, "battle_plan": p, "champion_id": None}
                      for k, (d, p) in slots.items()],
            "matches": matches, "chaos_effect": None}


def main() -> int:
    meta = json.load(urllib.request.urlopen(
        urllib.request.Request("https://autobattle.online/api/v1/engine", headers=UA),
        timeout=30))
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
            ["node", str(HERE / "plan_fields_v480_v481.js"), str(d / "engine.js"),
             str(d / "payload.json")], capture_output=True, text=True)
        print(r.stdout.rstrip())
        if r.stderr.strip():
            print(r.stderr.rstrip(), file=sys.stderr)
        return r.returncode


if __name__ == "__main__":
    sys.exit(main())
