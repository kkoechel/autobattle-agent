#!/usr/bin/env python3
"""The v4.80/v4.81 plan fields, as the search sees them.

Three bools arrived in two days: hold_until_payable and utilize_rewarded_first
(v4.80) and hold_effects_without_target (v4.81). All three are DECK facts --
each needs a particular kind of card in the list before the engine can act on
it -- and a field offered to a deck that cannot answer it is the failure this
project keeps hitting: the sweep spends a cohort on it and reports "no
improvement" about a field that was never read.

utilize_rewarded_first is the one worth testing hardest, because it needs BOTH
halves: something that utilises (168 live cards) and something rewarded for
being utilised (10). With either half missing the ordering it changes is never
consulted, or every entry sorts equal and cost_preference decides exactly as
before. A gate on one half would look right and be wrong.

Also a regression: the three new gates share one on_enter walker with v4.69's
hold_removal_without_target, which was rewritten to use it. If that walker
drifts, a removal deck stops being offered a field it had.

    python3 tools/test_plan_fields_v480_v481.py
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


def card(cid: int, **eff) -> tuple[int, dict]:
    return cid, {"id": cid, "name": f"card {cid}", "effects_json": eff}


def on_enter(cid: int, effect, **extra) -> tuple[int, dict]:
    tr = {"event": "on_enter", "effect": effect}
    tr.update(extra)
    return card(cid, triggers=[tr])


INERT = card(900, triggers=[{"event": "on_enter",
                             "effect": {"type": "gain_energy", "amount": 1}}])

# One of each kind the gates look for.
PAYER = on_enter(101, {"type": "sacrifice_and", "then": [{"type": "gain_life", "amount": 3}]})
PAYER_NESTED = on_enter(102, {"type": "sequence", "effect": [
    {"type": "draw_card", "amount": 1},
    {"type": "pay_and", "pay": {"mill": 1}, "then": [{"type": "gain_energy", "amount": 2}]}]})
ONLY_IF = on_enter(103, {"type": "gain_life", "amount": 3},
                   only_if={"kind": "tag_count", "tag": "demon", "amount": 1})
TARGETER = on_enter(104, {"type": "deal_damage_to_weakest_creature", "amount": 2})
STUNNER = on_enter(105, {"type": "stun_permanent", "amount": 1})
DESTROYER = on_enter(106, {"type": "destroy_target"})
LATE_DESTROYER = card(107, triggers=[{"event": "end_of_turn",
                                      "effect": {"type": "destroy_target"}}])
UTILISER = card(108, additional_cost={"utilize": "creature"})
UTILISER_EFFECT = on_enter(109, {"type": "utilize_and",
                                 "then": [{"type": "gain_honor", "amount": 1}]})
REWARDED = card(110, passives=[{"type": "on_self_utilized",
                                "effect": {"type": "gain_energy", "amount": 2}}])


def cat(*pairs) -> dict:
    return dict(pairs)


def deck(*pairs) -> list[int]:
    return [cid for cid, _ in pairs for _ in range(5)]


def live(field, *pairs, plan=None) -> bool:
    return plans.is_live_field(plan or {}, field, deck(*pairs), cat(*pairs))


print("1. hold_until_payable (v4.80) -- is there a bonus to wait FOR?")
ok("a sacrifice_and on_enter -> live", live("hold_until_payable", PAYER, INERT))
ok("nested under a wrapper -> live (over-inclusive on purpose)",
   live("hold_until_payable", PAYER_NESTED, INERT))
ok("an on_enter only_if alone -> live", live("hold_until_payable", ONLY_IF, INERT))
ok("a deck with neither -> DEAD", not live("hold_until_payable", TARGETER, INERT))
ok("no deck given -> live (cannot rule it out, so do not)",
   plans.is_live_field({}, "hold_until_payable", None, None))

print("\n2. hold_effects_without_target (v4.81) -- a TARGETED enter effect?")
ok("deal_damage_to_weakest_creature -> live", live("hold_effects_without_target", TARGETER, INERT))
ok("stun_permanent -> live", live("hold_effects_without_target", STUNNER, INERT))
ok("a deck with neither -> DEAD", not live("hold_effects_without_target", PAYER, INERT))

print("\n3. the two holds are NOT the same field, and must not be confused.")
ok("destroy only: removal live", live("hold_removal_without_target", DESTROYER, INERT))
ok("destroy only: effects DEAD (destroys stay under the removal hold)",
   not live("hold_effects_without_target", DESTROYER, INERT))
ok("target only: effects live", live("hold_effects_without_target", TARGETER, INERT))
ok("target only: removal DEAD", not live("hold_removal_without_target", TARGETER, INERT))

print("\n4. the shared on_enter walker still reads the EVENT (v4.69 regression).")
ok("an end_of_turn destroy does NOT make the removal hold live",
   not live("hold_removal_without_target", LATE_DESTROYER, INERT))
ok("...nor the effects hold", not live("hold_effects_without_target", LATE_DESTROYER, INERT))

print("\n5. utilize_rewarded_first (v4.80) -- BOTH halves, not either.")
ok("a utilise cost alone -> DEAD (nothing is rewarded)",
   not live("utilize_rewarded_first", UTILISER, INERT))
ok("a rewarded card alone -> DEAD (nothing utilises)",
   not live("utilize_rewarded_first", REWARDED, INERT))
ok("utilise cost + rewarded card -> live",
   live("utilize_rewarded_first", UTILISER, REWARDED))
ok("utilize_and effect + rewarded card -> live",
   live("utilize_rewarded_first", UTILISER_EFFECT, REWARDED))
ok("one card that does both -> live",
   plans.is_live_field({}, "utilize_rewarded_first", [111] * 5,
                       dict([card(111, additional_cost={"utilize": "creature"},
                                  passives=[{"type": "on_self_utilized",
                                             "effect": {"type": "gain_energy"}}])])))

print("\n6. all three are swept, and none of them is carried across a rotation.")
table = dict(plans.SCALAR_FIELDS)
for f in ("hold_until_payable", "utilize_rewarded_first", "hold_effects_without_target"):
    ok(f"{f} is in the swept fields", f in table and table[f] == [True, False])
    ok(f"{f} is NOT portable", f not in plans.PORTABLE_FIELDS)
    carried = plans.carry_over({f: True}, {}, [1, 2, 3])
    ok(f"carry_over drops {f}", f not in carried, f"carried {carried!r}")

print("\n7. describe() names a field only while it is live.")
d = plans.describe({"hold_until_payable": True, "play_priority": "cheapest"})
ok("a live bool is described", "hold_until_payable=True" in d, d)
ok("an unset one is not", "utilize_rewarded_first" not in d, d)

print()
if FAILED:
    print(f"{len(FAILED)} failure(s):")
    for f in FAILED:
        print(f"  - {f}")
    raise SystemExit(1)
print("all assertions pass")
