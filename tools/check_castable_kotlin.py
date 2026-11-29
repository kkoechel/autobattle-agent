#!/usr/bin/env python3
"""Does engine/Castable.kt REACH the same verdicts as abagent/castable.py?

check_castable_kotlin_parity.py diffs the two files' tables. Matching tables
are not the claim that matters: the Python port's own history is of a table
that held the right names while the code around it never read them -- it knew
twelve metrics and examined three. So this runs both implementations over the
same bytes and compares the answers.

    python3 tools/check_castable_kotlin.py --emit  <dir>   # write the cases
    python3 tools/check_castable_kotlin.py --diff  <dir>   # compare the answers

The Kotlin half runs on a plain JVM -- see tools/castable_kt/Harness.kt and
run_on_box.sh, which compile Cards.kt + Castable.kt with kotlinc and need
neither Gradle nor a device. This laptop cannot run Gradle, so the Kotlin side
runs on a throwaway droplet and these two files are the seam.

WHAT IS COMPARED, and why it is not simply dead_cards():

  * One PASS, not a fixpoint. dead_cards() iterates until nothing new dies;
    Archetype.kt judges the finished list once, on purpose (see its comment).
    So the Python side here calls dead_reason() per card over the whole deck,
    which is the unit Kotlin implements.
  * chaos=False. The main app must allow for a Chaos cohort roll poisoning or
    recycling for you; the agent league is a plain round-robin, so Castable.kt
    carries no chaos table and answers as castable.py does with chaos=False.
  * play_self and token copies are filtered the way Castable.kt returns early
    on them -- a card that reaches the board without being cast is not dead
    weight whatever its gate says.
  * Reasons are compared after folding "honour" to "honor". The app spells it
    the British way in its own log line; it is the same verdict.

THE CASES

  1. The v4.74 synthetic pairs from tools/test_castable_v474.py, each in its
     own tiny catalogue so every verdict is strict. These prove the new
     payment keys are READ, which a table diff cannot.
  2. The three pinned canary decks from tools/check_castable.py -- FlintVale's
     Brazen Blight as the 2026-10-26 handover found it, and the two live decks
     the main app's monitor reported on 2026-10-29.
  3. A TABLE-DRIVEN sweep generated from castable.py's own tables: one case
     for every entry in SELF_TALLY, OPP_TALLY and STAT_GAIN, pairing a gate
     that needs that metric with a card that drives it the one way that entry
     names. Each carries a CONTROL -- the gate must come out live on BOTH
     sides -- so an entry the Kotlin code never reads fails here even though
     the table diff passes. That is the failure the Python port actually had:
     twelve metrics in the table, three examined by the code.

  4. LIVE PAIRS, on real card data: every live card with a self-side
     turn_tally gate, paired with every live card that drives that metric
     through a COST key or a gravecast `pay` rather than an effect. Those are
     the two routes a port gets wrong -- a cost key is a table entry a reader
     can miss, and `sacrifice` is spelled "creature" on fourteen live cards,
     which is a string where a port is tempted to read an int. The catalogue
     is the pair plus the filler and nothing else, because a route an opponent
     could take withholds the verdict and would hide the difference.

  5. TWO SWEEPS over every card in the live catalogue, each judged in a
     two-card deck with the inert filler.

     "solo" keeps the WHOLE catalogue, which is how the app sees it: opponent
     routes are read catalogue-wide, so almost every self-side gate becomes
     unjudgeable and the sweep tests the walk over 1,529 real effects_json
     blobs rather than the verdicts.

     "strict" gives each card a catalogue of just itself and the filler, so
     there is no opponent anywhere and every gate bites. That is the setting
     in which a missing producer surfaces as a false dead, and it is the one
     that measures what the port's staleness actually cost.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from abagent import castable  # noqa: E402

INERT_FILLER = 1          # Ancient Power Station: temp energy and nothing else

# The pinned decks, copied from tools/check_castable.py rather than imported:
# that file raises SystemExit at import time, and a fixture worth pinning is
# worth having in front of the reader.
BRAZEN_BLIGHT = {
    1189: 15, 828: 15, 1: 15, 21: 10, 1139: 10, 779: 7,
    700: 7, 821: 7, 517: 3, 1109: 3, 555: 3, 683: 1, 748: 1, 679: 1,
    30: 1, 401: 1,
}
FLINT_102186 = {
    1: 15, 517: 15, 828: 15, 1189: 15, 21: 10, 700: 7, 779: 7,
    821: 7, 30: 1, 80: 1, 679: 1, 683: 1, 748: 1, 888: 1, 921: 1, 1035: 1,
    1139: 1,
}
ROOK_51580 = {
    1: 17, 260: 15, 1086: 15, 1115: 15, 782: 10, 983: 10, 1002: 10, 995: 3,
    679: 1, 683: 1, 723: 1, 1123: 1, 1139: 1,
}


def card(cid: int, name: str, **eff) -> dict:
    return {"id": cid, "name": name, "supertype": "Relic", "effects_json": eff}


def gate(cid: int, name: str, metric: str, amount: int = 1) -> dict:
    return card(cid, name, play_requires=[{"kind": "turn_tally", "metric": metric,
                                           "op": "gte", "amount": amount}])


def synthetic() -> list[tuple[str, list[dict]]]:
    """The v4.74 cases, each as (case name, its own whole catalogue)."""
    out: list[tuple[str, list[dict]]] = []
    out.append(("control: a poison_gained gate alone",
                [gate(9001, "Poison Gate", "poison_gained")]))
    for n, (key, metric, gid) in enumerate([
            ("poison", "poison_gained", 9001),
            ("mill", "cards_milled", 9011),
            ("exile_library", "cards_exiled", 9012)], start=1):
        out.append((f"additional_cost {key!r} opens a {metric} gate",
                    [gate(gid, f"{metric} Gate", metric),
                     card(9100 + n, f"{key} Payer", additional_cost={key: 2})]))
    out.append(("additional_cost 'poison' opens a life_lost gate",
                [gate(9013, "Life Lost Gate", "life_lost"),
                 card(9113, "Poison Payer", additional_cost={"poison": 2})]))
    out.append(("a gravecast pay 'mill' opens a cards_milled gate",
                [gate(9021, "Mill Gate", "cards_milled"),
                 card(9022, "Dark Dealer",
                      passives=[{"type": "gravecast", "cost": 2, "pay": {"mill": 2}}])]))
    out.append(("control: an honor HAND cost with no gain is dead",
                [card(9031, "Honor Hand Cost", additional_cost={"honor": 5})]))
    out.append(("the same cost in a gravecast pay is NOT dead",
                [card(9032, "Honor Grave Cost",
                      passives=[{"type": "gravecast", "cost": 2, "pay": {"honor": 5}}])]))
    pay_and = card(9140, "Pay And",
                   triggers=[{"event": "on_enter",
                              "effect": {"type": "pay_and", "pay": {"mill": 1},
                                         "then": [{"type": "gain_energy", "amount": 1}]}}])
    for gid, metric in [(9041, "cards_milled"), (9042, "permanents_died"),
                        (9043, "cards_discarded"), (9044, "honor_lost")]:
        out.append((f"pay_and opens a {metric} gate",
                    [gate(gid, f"{metric} Gate", metric), pay_and]))
    # An object-valued cost key: the reference asks plain truthiness, and an
    # optInt() read of a sacrifice object is 0 -- a producer read as absent.
    out.append(("an object-valued 'sacrifice' cost opens permanents_died",
                [gate(9051, "Died Gate", "permanents_died"),
                 card(9052, "Object Sacrifice",
                      additional_cost={"sacrifice": {"count": 1, "tags": ["creature"]}})]))
    return out


def table_driven() -> list[tuple[str, list[dict], int]]:
    """One case per table entry: (name, catalogue, the id that must be LIVE).

    Generated from castable.SELF_TALLY, OPP_TALLY and STAT_GAIN rather than
    hand-listed, so an entry added to the tables tomorrow arrives here with
    it. A hand-written list is how a table grows an entry nothing reads.
    """
    out: list[tuple[str, list[dict], int]] = []
    pid = 9200
    gid_of: dict[str, int] = {}

    def gid_for(key: str) -> int:
        # Allocated in order, never hashed: hash() is randomised per process
        # for strings, and these ids are written into a file the other side
        # reads back.
        return gid_of.setdefault(key, 9300 + len(gid_of))

    def payer(kind: str, key: str, event: str = "on_enter") -> dict:
        nonlocal pid
        pid += 1
        if kind == "effect":
            return card(pid, f"{key} via {event}",
                        triggers=[{"event": event, "effect": {"type": key, "amount": 2}}])
        if kind == "cost":
            return card(pid, f"{key} cost payer", additional_cost={key: 2})
        return card(pid, f"{key} passive", passives=[{"type": key}])

    for m, spec in castable.SELF_TALLY.items():
        gid = gid_for("self:" + m)
        # A producer that only counts what it REMOVES needs the stat supplied
        # as well -- a cure with no poison on you opens nothing. Which is a
        # verdict of its own, not the one under test here.
        need = spec.get("requires_stat")
        extra = [card(9399, "Poison Source",
                      triggers=[{"event": "on_enter", "effect": {"type": "gain_poison",
                                                                 "amount": 2}}])] if need else []
        for kind, keys in (("effect", spec.get("effects", ())),
                           ("cost", spec.get("costs", ())),
                           ("passive", spec.get("passives", ()))):
            for key in keys:
                g = gate(gid, f"{m} Gate", m)
                out.append((f"SELF_TALLY[{m}] {kind} {key!r} opens the gate",
                            [g, payer(kind, key)] + extra, gid))

    for m, types in castable.OPP_TALLY.items():
        gid = gid_for("opp:" + m)
        for key in types:
            # An opponent acts on YOUR turn only through a passive or an
            # on_death/on_leave/on_discard trigger, so the route has to be in
            # the reactive bucket to count at all.
            g = gate(gid, f"{m} Gate", m)
            out.append((f"OPP_TALLY[{m}] {key!r} withholds the verdict",
                        [g, payer("effect", key, event="on_death")], gid))

    for st, spec in castable.STAT_GAIN.items():
        if castable.START[st] >= 1:
            continue        # Life starts at 100: a "gte 1" gate is already true
        gid = gid_for("stat:" + st)
        for kind, keys in (("effect", spec.get("effects", ())),
                           ("passive", spec.get("passives", ()))):
            for key in keys:
                g = card(gid, f"{st} Gate",
                         play_requires=[{"kind": "stat", "stat": st, "op": "gte", "amount": 1}])
                out.append((f"STAT_GAIN[{st}] {kind} {key!r} opens the gate",
                            [g, payer(kind, key)], gid))
        for key in spec.get("opp", ()):
            g = card(gid, f"{st} Gate",
                     play_requires=[{"kind": "stat", "stat": st, "op": "gte", "amount": 1}])
            out.append((f"STAT_GAIN[{st}] opp {key!r} withholds the verdict",
                        [g, payer("effect", key, event="on_death")], gid))
    return out


def live_pairs(catalog: dict) -> list[tuple[str, list[dict], int]]:
    """(name, strict catalogue, the gate id) for every real gate/payer pair."""
    cat = castable.catalogue(catalog)
    facts = cat["facts"]
    out: list[tuple[str, list[dict], int]] = []

    gated: list[tuple[int, str]] = []
    for cid, f in facts.items():
        for g in f["gates"]:
            if not isinstance(g, dict) or g.get("kind") != "turn_tally":
                continue
            if g.get("side") == "opponent":
                continue
            m = str(g.get("metric") or "")
            op, amount = str(g.get("op") or "gte"), float(g.get("amount") or 0)
            if m in castable.SELF_TALLY and castable._needs_some(op, amount):
                gated.append((cid, m))

    for gid, m in sorted(gated):
        for key in sorted(castable.SELF_TALLY[m].get("costs", ())):
            for pid, f in sorted(facts.items()):
                if pid == gid:
                    continue
                site = ("additional_cost" if f["cost"].get(key)
                        else "gravecast pay" if f["alt_cost"].get(key) else None)
                if site is None:
                    continue
                pair = [catalog[gid], catalog[pid]]
                if INERT_FILLER not in (gid, pid):
                    pair.append(catalog[INERT_FILLER])
                out.append((f"live: {facts[gid]['name']} ({m}) + "
                            f"{f['name']} ({site} {key!r})", pair, gid))
    return out


def flatten(deck: dict[int, int]) -> list[int]:
    return [cid for cid, n in deck.items() for _ in range(n)]


def verdicts(deck_ids: list[int], catalog: dict, proven_only: bool) -> dict[str, str]:
    """castable.py's answers in the shape Castable.deadReason returns them."""
    cat = castable.catalogue(catalog)
    facts = cat["facts"]
    deck = list(dict.fromkeys(deck_ids))
    enters = {t for c in deck if c in facts for (t, opp) in facts[c]["tokens"] if not opp}
    out: dict[str, str] = {}
    for cid in deck:
        f = facts.get(cid)
        if f is None or f["play_self"] or cid in enters:
            continue
        why = castable.dead_reason(cid, deck_ids, catalog, proven_only=proven_only,
                                   chaos=False, cat=cat)
        if why:
            out[str(cid)] = why
    return out


def live_catalogue() -> tuple[list[dict], Path]:
    path = Path(os.environ.get("AGENT_CARDS") or ROOT / "var/cards.json")
    raw = json.load(open(path))
    cards = raw["cards"] if isinstance(raw, dict) else raw
    return cards, path


def build() -> tuple[dict, dict, str]:
    cards, path = live_catalogue()
    catalog = {int(c["id"]): c for c in cards}
    note = f"{path} ({len(catalog)} cards)"

    need = set(BRAZEN_BLIGHT) | set(FLINT_102186) | set(ROOK_51580) | {INERT_FILLER}
    missing = sorted(need - set(catalog))
    if missing:
        raise SystemExit(f"catalogue {note} is missing {missing} -- "
                         "`python3 -m abagent.cli fetch`")

    catalogues: dict[str, list[dict]] = {"live": cards}
    cases: list[dict] = []
    expected: dict[str, dict[str, str]] = {}
    controls: dict[str, int] = {}

    for name, cat_cards in synthetic():
        key = "synth_" + str(len(catalogues))
        catalogues[key] = cat_cards
        ids = [int(c["id"]) for c in cat_cards]
        cases.append({"name": name, "catalogue": key, "deck": ids, "proven_only": False})
        expected[name] = verdicts(ids, {int(c["id"]): c for c in cat_cards}, False)

    for name, cat_cards, live_id in table_driven():
        key = "tbl_" + str(len(catalogues))
        catalogues[key] = cat_cards
        ids = [int(c["id"]) for c in cat_cards]
        cases.append({"name": name, "catalogue": key, "deck": ids, "proven_only": False})
        expected[name] = verdicts(ids, {int(c["id"]): c for c in cat_cards}, False)
        controls[name] = live_id

    for name, cat_cards, live_id in live_pairs(catalog):
        key = "pair_" + str(len(catalogues))
        catalogues[key] = cat_cards
        ids = [int(c["id"]) for c in cat_cards]
        cases.append({"name": name, "catalogue": key, "deck": ids, "proven_only": True})
        expected[name] = verdicts(ids, {int(c["id"]): c for c in cat_cards}, True)
        # Only where castable.py says the gate opens: a live card may carry a
        # second gate of its own, and that verdict is not the subject here.
        if str(live_id) not in expected[name]:
            controls[name] = live_id

    for name, deck in (("canary: Brazen Blight", BRAZEN_BLIGHT),
                       ("canary: FlintVale 102186", FLINT_102186),
                       ("canary: Rook 51580", ROOK_51580)):
        ids = flatten(deck)
        cases.append({"name": name, "catalogue": "live", "deck": ids, "proven_only": True})
        expected[name] = verdicts(ids, catalog, True)

    for cid in sorted(catalog):
        ids = [cid, INERT_FILLER]
        name = f"solo {cid}"
        cases.append({"name": name, "catalogue": "live", "deck": ids, "proven_only": True})
        expected[name] = verdicts(ids, catalog, True)

        # The strict twin: no catalogue to hide behind, so the gate bites.
        name = f"strict {cid}"
        pair = [catalog[cid]] if cid == INERT_FILLER else [catalog[cid], catalog[INERT_FILLER]]
        key = f"strict_{cid}"
        catalogues[key] = pair
        cases.append({"name": name, "catalogue": key, "deck": ids, "proven_only": True})
        expected[name] = verdicts(ids, {int(c["id"]): c for c in pair}, True)

    return {"catalogues": catalogues, "cases": cases}, expected, controls, note


def norm(reason: str) -> str:
    return reason.replace("honour", "honor")


def diff(d: Path) -> int:
    expected = json.load(open(d / "expected.json"))
    got = json.load(open(d / "out.json"))
    controls = json.load(open(d / "controls.json")) if (d / "controls.json").exists() else {}
    label = (d / "label.txt").read_text().strip() if (d / "label.txt").exists() else "kotlin"

    missing_cases = sorted(set(expected) - set(got))
    extra_cases = sorted(set(got) - set(expected))
    if missing_cases or extra_cases:
        print(f"the two sides did not answer the same cases: "
              f"{len(missing_cases)} unanswered, {len(extra_cases)} unasked")
        for c in (missing_cases + extra_cases)[:5]:
            print(f"  - {c}")
        return 1

    false_dead: list[str] = []      # kotlin cuts a card python keeps -- the costly way
    missed: list[str] = []          # python cuts a card kotlin keeps
    reasons: list[str] = []
    for case in expected:
        py, kt = expected[case], got[case]
        for cid in sorted(set(py) | set(kt), key=int):
            p, k = py.get(cid), kt.get(cid)
            if p is None and k is not None:
                false_dead.append(f"{case}: card {cid} -- kotlin {k!r}, python says live")
            elif p is not None and k is None:
                missed.append(f"{case}: card {cid} -- python {p!r}, kotlin says live")
            elif p is not None and norm(p) != norm(k):
                reasons.append(f"{case}: card {cid} -- python {p!r} vs kotlin {k!r}")

    cases = len(expected)
    dead = sum(len(v) for v in expected.values())
    print(f"{label}: {cases} cases, {dead} dead verdicts from castable.py\n")
    for title, rows, why in (
            ("FALSE DEADS -- kotlin cuts a card python keeps", false_dead,
             "this is the direction that loses live cards: Archetype.kt cuts on it"),
            ("MISSED -- python cuts a card kotlin keeps", missed,
             "weaker, not unsafe: a dead card survives in the deck"),
            ("REASON TEXT differs on a shared verdict", reasons,
             "the same cut for a different stated reason")):
        print(f"  {len(rows):5d}  {title}")
        if rows:
            print(f"         ({why})")
            for r in rows[:12]:
                print(f"         - {r}")
            if len(rows) > 12:
                print(f"         ... and {len(rows) - 12} more")

    # The controls: a case whose whole point is that the gate OPENS, where a
    # side calls it dead anyway. Agreement is not enough here -- both sides
    # reading a table entry neither acts on would agree perfectly.
    dud: list[str] = []
    for case, live_id in controls.items():
        for side, answers in (("castable.py", expected[case]), (label, got[case])):
            if str(live_id) in answers:
                dud.append(f"{case}: {side} calls card {live_id} dead "
                           f"-- {answers[str(live_id)]!r}")
    print(f"  {len(dud):5d}  CONTROLS failed -- a gate that must open, called dead")
    if dud:
        print("         (the entry is in the table but nothing reads it)")
        for r in dud[:12]:
            print(f"         - {r}")
        if len(dud) > 12:
            print(f"         ... and {len(dud) - 12} more")
    print(f"  {len(controls):5d}  controls checked")

    bad = len(false_dead) + len(missed) + len(reasons) + len(dud)
    print()
    if bad:
        print(f"{bad} verdict difference(s) between Castable.kt and castable.py")
        return 1
    print("every verdict agrees")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("--emit", "--diff"):
        print(__doc__)
        return 2
    d = Path(argv[2])
    if argv[1] == "--diff":
        return diff(d)
    d.mkdir(parents=True, exist_ok=True)
    cases, expected, controls, note = build()
    (d / "cases.json").write_text(json.dumps(cases))
    (d / "expected.json").write_text(json.dumps(expected, indent=1, sort_keys=True))
    (d / "controls.json").write_text(json.dumps(controls, indent=1, sort_keys=True))
    n_dead = sum(len(v) for v in expected.values())
    size = (d / "cases.json").stat().st_size
    print(f"catalogue {note}")
    print(f"wrote {d}/cases.json: {len(cases['cases'])} cases, "
          f"{len(cases['catalogues'])} catalogues, {size / 1e6:.1f}MB")
    print(f"wrote {d}/expected.json: {n_dead} dead verdicts from castable.py "
          f"across {sum(1 for v in expected.values() if v)} case(s)")
    print(f"wrote {d}/controls.json: {len(controls)} gate(s) that must come out live")
    return 0


raise SystemExit(main(sys.argv))
