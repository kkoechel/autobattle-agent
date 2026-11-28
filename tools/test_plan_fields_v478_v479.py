#!/usr/bin/env python3
"""The v4.78 aps_first and v4.79 custom_order plan fields, as the search sees them.

Both fields can be WRONG in the direction this project keeps hitting: they can
be offered where the engine ignores them, and a sweep then reports "no
improvement" about a field that was never live. The dangerous one is
discard_priority="custom_order" with an empty discard_order -- the engine ranks
every unlisted card equal and falls through to its lowest-cost tiebreak, so the
run measures "cheapest" and files the result under a different name.

    python3 tools/test_plan_fields_v478_v479.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from abagent import plans  # noqa: E402

FAILED: list[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name
          + (("  -- " + detail) if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


APS = plans.APS_CARD_ID          # 1
DECK_APS = [APS] * 10 + [57] * 10 + [900] * 20
DECK_NO_APS = [57] * 10 + [900] * 30

print("1. aps_first is live only under card_order, and only with an APS in the deck")
ok("card_order + APS -> live",
   plans.is_live_field({"play_priority": "card_order"}, "aps_first", DECK_APS, {}))
ok("cheapest + APS -> DEAD (the lead is automatic since v4.77)",
   not plans.is_live_field({"play_priority": "cheapest"}, "aps_first", DECK_APS, {}))
ok("card_order, no APS -> DEAD",
   not plans.is_live_field({"play_priority": "card_order"}, "aps_first", DECK_NO_APS, {}))
ok("no deck given -> live (cannot rule it out, so do not)",
   plans.is_live_field({"play_priority": "card_order"}, "aps_first", None, None))
ok("it is in the swept fields", "aps_first" in dict(plans.SCALAR_FIELDS))
ok("and it does NOT carry across a rotation",
   "aps_first" not in plans.PORTABLE_FIELDS)

print()
print("2. custom_order is never offered without a discard_order")
cands = plans.neighbors({"discard_priority": "cheapest"}, "discard_priority",
                        dict(plans.SCALAR_FIELDS)["discard_priority"], DECK_APS, {})
customs = [c for c in cands if c.get("discard_priority") == "custom_order"]
ok("custom_order is among the candidates", len(customs) == 1,
   f"got {len(customs)}")
ok("and every one carries a non-empty discard_order",
   all(c.get("discard_order") for c in customs),
   repr([c.get("discard_order") for c in customs]))
ok("no OTHER value gets a discard_order it does not read",
   all(not c.get("discard_order") for c in cands
       if c.get("discard_priority") != "custom_order"))
# With no deck to seed from, offering it would measure "cheapest" under a
# second name -- so it must not be offered at all.
bare = plans.neighbors({"discard_priority": "cheapest"}, "discard_priority",
                       ["custom_order"], None, None)
ok("with no deck to seed from, custom_order is still offered unseeded ONLY "
   "because cards=None means 'unknown', not 'empty'",
   len(bare) == 1 and not bare[0].get("discard_order"))

print()
print("3. the seed is the mirror of card_order, not a copy of it")
deck = [5] * 9 + [7] * 3 + [9] * 1
ok("discard_order is fewest-copies FIRST (pitched first)",
   plans.discard_order_from_deck(deck) == [9, 7, 5],
   repr(plans.discard_order_from_deck(deck)))
ok("card_order is most-copies first (cast first)",
   plans.card_order_from_deck(deck) == [5, 7, 9],
   repr(plans.card_order_from_deck(deck)))
ok("every distinct deck id is listed, so nothing lands in the unlisted bucket",
   set(plans.discard_order_from_deck(deck)) == set(deck))

print()
print("4. discard_order is dead unless custom_order asked for it")
ok("custom_order -> live",
   plans.is_live_field({"discard_priority": "custom_order"}, "discard_order"))
ok("cheapest -> DEAD",
   not plans.is_live_field({"discard_priority": "cheapest"}, "discard_order"))
ok("unset -> DEAD", not plans.is_live_field({}, "discard_order"))

print()
print("5. a rotation cannot inherit custom_order without a list")
learned = {"discard_priority": "custom_order", "discard_order": [11, 12, 13]}
got = plans.carry_over(learned, {}, DECK_APS)
ok("with the new deck's cards, the order is RESEEDED from them",
   got.get("discard_priority") == "custom_order"
   and got.get("discard_order") == plans.discard_order_from_deck(DECK_APS),
   repr(got.get("discard_order")))
ok("and it is not the old deck's list",
   got.get("discard_order") != [11, 12, 13])
got2 = plans.carry_over(learned, {})
ok("with no cards, custom_order is DECLINED rather than carried empty",
   got2.get("discard_priority") != "custom_order", repr(got2))
got3 = plans.carry_over(learned, {"discard_priority": "costliest"})
ok("and the fresh plan's own value stands in that case",
   got3.get("discard_priority") == "costliest", repr(got3))
ok("a learned custom_order WITH a fresh list is left alone",
   plans.carry_over(learned, {"discard_order": [1, 2]}).get("discard_order") == [1, 2])

print()
print("6. describe() reports a field only while it is live")
ok("aps_first shown under card_order",
   "aps_first=True" in plans.describe({"play_priority": "card_order", "aps_first": True}))
ok("hidden under cheapest",
   "aps_first" not in plans.describe({"play_priority": "cheapest", "aps_first": True}))
ok("discard_order length shown under custom_order",
   "discard_order[3]" in plans.describe({"discard_priority": "custom_order",
                                         "discard_order": [1, 2, 3]}))
ok("hidden under cheapest",
   "discard_order" not in plans.describe({"discard_priority": "cheapest",
                                          "discard_order": [1, 2, 3]}))

print()
if FAILED:
    print(f"{len(FAILED)} FAILED: " + ", ".join(FAILED))
    sys.exit(1)
print("all assertions pass")
