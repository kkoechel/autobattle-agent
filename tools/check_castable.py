#!/usr/bin/env python3
"""Does castable.py still find the card the whole dead-card hunt is about?

Muck Crawler -- "To Play: you must have cured at least 1 Poison this turn" --
is the known positive. It has now been found three times: ten copies in
FlintVale's "Brazen Blight" on 2026-10-26, and one copy each in two live
agent decks on 2026-10-29, AFTER the generator had been wired to
castable.dead_cards. It kept passing because SELF_METRIC_SOURCES knew three
metrics and poison_cured was not one of them, so the gate was never examined
and every report downstream said clean.

So this exists to make that specific silence impossible. It is the sibling of
the main app's `php shell/deck_dead_cards.php --canary`, and the verdicts
below were taken from that command on 2026-10-29.

    python3 tools/check_castable.py [path/to/cards.json]

The catalogue defaults to var/cards.json, or $AGENT_CARDS. It must contain
every card named here: opponent routes are read catalogue-WIDE, so a partial
catalogue silently changes verdicts ("nothing can ever poison you" becomes
true when you only look at seventeen cards). An inadequate catalogue is a
failure, never a pass -- refresh with `python3 -m abagent.cli fetch`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from abagent import castable           # noqa: E402

MUCK_CRAWLER = 1139      # needs self poison_cured
VIROXX_AGENT = 1109      # needs self poison_gained >= 3 -- REACHABLE here, must stay
APOTHECARY = 4           # removes 1 Poison from yourself at start of turn
MAGEFLESH_BEETLE = 779   # poisons YOU, 2 per spell played
DIRT_KINGDOM = 1157      # needs self cards_recycled >= 3
TOWER_SCHOLAR = 11       # recycles, so it opens Dirt Kingdom's gate
INERT_FILLER = 1         # Ancient Power Station: temp energy and nothing else

# The v4.58 pair. Both metrics were named in castable.py as having no
# opponent route at all -- the same shape of silence as poison_cured before
# Muck Crawler -- until engine v4.58 (8e28f46) added opponent_gain_honor and
# opponent_gain_shield.
GOOD_KARMA = 1138        # needs self honor_gained; an opponent can supply it
SHIELD_SOLDIER = 1130    # needs self shields_gained
HONOR_ASSISTANT = 1360   # Honorable Assistant: carries opponent_gain_honor

# FlintVale's deck as the 2026-10-26 handover found it: ten dead Crawlers.
# Ids pinned, not names, and kept here because the agent has since rewritten
# the deck and no version history was kept. Mirrors DC_CANARY_DECK in the main
# app's inc/deck_castability.php.
BRAZEN_BLIGHT = {
    1189: 15, 828: 15, 1: 15, 21: 10, MUCK_CRAWLER: 10, MAGEFLESH_BEETLE: 7,
    700: 7, 821: 7, 517: 3, VIROXX_AGENT: 3, 555: 3, 683: 1, 748: 1, 679: 1,
    30: 1, 401: 1,
}

# The two live decks the main app's monitor reported on 2026-10-29, pinned as
# they stood at 14:02 UTC. Each had been rewritten by its agent that morning
# and each rewrite kept one Muck Crawler.
#
# 102186 already runs Mageflesh Beetle, so it CAN poison itself -- and still
# cannot cure, which is the half that matters. 51580 can do neither.
FLINT_102186 = {
    1: 15, 517: 15, 828: 15, 1189: 15, 21: 10, 700: 7, MAGEFLESH_BEETLE: 7,
    821: 7, 30: 1, 80: 1, 679: 1, 683: 1, 748: 1, 888: 1, 921: 1, 1035: 1,
    MUCK_CRAWLER: 1,
}
ROOK_51580 = {
    1: 17, 260: 15, 1086: 15, 1115: 15, 782: 10, 983: 10, 1002: 10, 995: 3,
    679: 1, 683: 1, 723: 1, 1123: 1, MUCK_CRAWLER: 1,
}


def flatten(deck: dict[int, int]) -> list[int]:
    return [cid for cid, n in deck.items() for _ in range(n)]


def plus(deck: dict[int, int], *add: int) -> dict[int, int]:
    """The same deck with one copy of each card added, held at 100 cards.

    The slots come off the biggest pile, because a deck is a hundred cards and
    a fixture that quietly runs 102 is answering a question nobody asked.
    """
    out = dict(deck)
    for cid in add:
        out[cid] = out.get(cid, 0) + 1
        biggest = max((c for c in out if c not in add), key=lambda c: out[c])
        out[biggest] -= 1
    return out


def dead(deck: dict[int, int], catalog: dict, chaos: bool) -> dict[int, str]:
    return castable.dead_cards(flatten(deck), catalog, proven_only=True, chaos=chaos)


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent.parent
    path = Path(argv[1]) if len(argv) > 1 else Path(os.environ.get("AGENT_CARDS") or root / "var/cards.json")
    if not path.exists():
        print(f"no catalogue at {path} -- `python3 -m abagent.cli fetch`")
        return 1
    raw = json.load(open(path))
    cards = raw["cards"] if isinstance(raw, dict) else raw
    catalog = {int(c["id"]): c for c in cards}

    need = (set(BRAZEN_BLIGHT) | set(FLINT_102186) | set(ROOK_51580)
            | {APOTHECARY, MAGEFLESH_BEETLE, GOOD_KARMA, SHIELD_SOLDIER, HONOR_ASSISTANT})
    missing = sorted(need - set(catalog))
    if missing:
        print(f"catalogue {path} ({len(catalog)} cards) is missing {missing}")
        print("  a verdict read off a catalogue this thin is not a verdict --")
        print("  refresh it with `python3 -m abagent.cli fetch`")
        return 1

    fails: list[str] = []

    def want_dead(label: str, deck: dict[int, int], cid: int, chaos: bool) -> None:
        d = dead(deck, catalog, chaos)
        if cid in d:
            print(f"  ok      {label}: {catalog[cid]['name']} -- {d[cid]}")
        else:
            others = ", ".join(catalog[c]["name"] for c in d) or "nothing"
            fails.append(f"{label}: {catalog[cid]['name']} NOT flagged (flagged: {others})")

    def want_alive(label: str, deck: dict[int, int], cid: int, chaos: bool) -> None:
        d = dead(deck, catalog, chaos)
        if cid not in d:
            print(f"  ok      {label}: {catalog[cid]['name']} is not called dead")
        else:
            fails.append(f"{label}: {catalog[cid]['name']} WRONGLY flagged -- {d[cid]}")

    # The known positive, under both arena settings. poison_cured has no
    # Chaos roll behind it, so the verdict must not move with the arena --
    # and the arena DOES move other verdicts (see Dirt Kingdom below), so
    # this is a claim worth making rather than a tautology.
    for chaos in (True, False):
        tag = "chaos" if chaos else "pure "
        want_dead(f"Brazen Blight   [{tag}]", BRAZEN_BLIGHT, MUCK_CRAWLER, chaos)
        want_dead(f"deck 102186     [{tag}]", FLINT_102186, MUCK_CRAWLER, chaos)
        want_dead(f"deck 51580      [{tag}]", ROOK_51580, MUCK_CRAWLER, chaos)

    # Viroxx Agent in that same list needs 3 self poison_gained and the seven
    # Beetles supply it: rare, reachable, must never be cut.
    want_alive("Brazen Blight   [reach]", BRAZEN_BLIGHT, VIROXX_AGENT, True)

    # Give each deck what it was missing and the verdict must go away.
    want_alive("102186 + cure   [fixed]", plus(FLINT_102186, APOTHECARY), MUCK_CRAWLER, True)
    want_alive("51580 + both    [fixed]", plus(ROOK_51580, APOTHECARY, MAGEFLESH_BEETLE), MUCK_CRAWLER, False)

    # A cure with nothing to cure: an OPPONENT can still poison you, so this
    # is not a proof and must stay unjudged. The promise at the top of
    # castable.py, as a test.
    want_alive("51580 + cure    [opp]  ", plus(ROOK_51580, APOTHECARY), MUCK_CRAWLER, False)

    # THE ARENA REALLY DOES DECIDE, for exactly one metric. cards_recycled is
    # in OPP_TALLY under recycle_opponent, but no card in the catalogue can
    # fire that on your turn, so the Chaos recycle_tick roll is the only
    # route and Dirt Kingdom is dead in Pure and chaos-only in Chaos. Pinned
    # because a first pass at this module's comments claimed the chaos flag
    # could never change a verdict; this is the counter-example.
    recycle_gate = {DIRT_KINGDOM: 1, INERT_FILLER: 99}
    want_dead("Dirt Kingdom    [pure ]", recycle_gate, DIRT_KINGDOM, False)
    want_alive("Dirt Kingdom    [chaos]", recycle_gate, DIRT_KINGDOM, True)
    want_alive("Dirt Kingdom    [recyc]", {DIRT_KINGDOM: 1, TOWER_SCHOLAR: 15, INERT_FILLER: 84},
               DIRT_KINGDOM, False)

    # THE v4.58 PAIR. Not a rule but a catalogue fact, so it is read off the
    # catalogue rather than pinned: a self-side gate is dead only while
    # nothing in the pool can hand that metric to the other player, and the
    # day such a card is printed this leg flips itself instead of going stale.
    #
    # RE-PINNED 2026-12-01, and the old version is the lesson. It asked
    # `effect in json.dumps(card)` -- the effect ANYWHERE on the card -- while
    # the verdict asks whether the effect can fire on YOUR turn, i.e. from a
    # passive or an on_death/on_leave/on_discard/each_opponent_turn trigger.
    # Three cards carry opponent_gain_honor and none of them carries it
    # reactively, so the label read "[3 opp]" for zero usable routes and the
    # leg demanded `want_alive` while castable.py correctly said dead. The
    # label was measuring one thing and the assertion another.
    #
    # Ryan settled the substance on 2026-11-24: the Gnoblin Collector and
    # Plantaxian Station edits that removed the reactive honor were both
    # INTENTIONAL, so Good Karma 1138 really is dead in a deck that cannot
    # gain honor itself. Main agrees (deck 159011). So this now reads the
    # COMPUTED set castable.py derives from the live catalogue -- the same
    # thing the verdict consults -- rather than a grep standing in for it.
    cat = castable.catalogue(catalog)

    def reactive_carriers(metric: str) -> list[int]:
        routes = set(castable.OPP_TALLY.get(metric, ()))
        return [cid for cid, f in cat["facts"].items() if f["reactive"] & routes]

    for metric, cid in (("honor_gained", GOOD_KARMA),
                        ("shields_gained", SHIELD_SOLDIER)):
        gate = {cid: 1, INERT_FILLER: 99}
        have = reactive_carriers(metric)
        usable = metric in cat["opp_tally"]
        assert bool(have) == usable, (metric, have, sorted(cat["opp_tally"]))
        label = f"{metric:14s} [{len(have)} opp]"
        if usable:
            want_alive(label, gate, cid, False)
        else:
            want_dead(label, gate, cid, False)

    # Nothing else in these decks may be called dead: the main app's detector
    # reports exactly one finding on each, and a port that finds more is
    # cutting live cards.
    for label, deck, chaos in (("Brazen Blight", BRAZEN_BLIGHT, True),
                               ("deck 102186", FLINT_102186, True),
                               ("deck 51580", ROOK_51580, False)):
        extra = {c: w for c, w in dead(deck, catalog, chaos).items() if c != MUCK_CRAWLER}
        if extra:
            fails.append(f"{label}: extra findings the main app does not have: "
                         + "; ".join(f"{catalog[c]['name']} ({w})" for c, w in extra.items()))
        else:
            print(f"  ok      {label}: no finding beyond Muck Crawler")

    for f in fails:
        print(f"  FAILED  {f}")
    print(f"{len(fails)} failure(s), catalogue {path.name} ({len(catalog)} cards)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
