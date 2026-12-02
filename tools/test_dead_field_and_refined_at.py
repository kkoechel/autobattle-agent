#!/usr/bin/env python3
"""Two fixes from 2026-12-02, both found by watching live cycles.

1. A dead plan field used to consume the whole cycle. plan_round returned
   False and cli's caller returns 0 regardless, so the odd tick measured
   nothing at all: pike lost its 01:33 round to energy_hold_scope, flint two
   of its last three. plan_round must now walk on to the next LIVE field.

2. health.check_explorer read only installed_at and held_at, and the refine
   and plan paths stamp neither unless they find a gain -- so an agent that
   measures its focus every cycle and honestly declines read as a stall after
   three hours. Five of ten were FAILing that way while all five worked.

Run: python3 tools/test_dead_field_and_refined_at.py
"""
import sys
import time
import types

sys.path.insert(0, ".")
from abagent import cli, health, plans  # noqa: E402

FAIL = 0
N = 0


def check(label, got, want):
    global FAIL, N
    N += 1
    ok = got == want
    if not ok:
        FAIL += 1
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}: {got!r}"
          + ("" if ok else f"  (wanted {want!r})"))


def hours_ago(h):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - h * 3600))


# ── 1. the dead-field walk ────────────────────────────────────────────────
class Score:
    def __init__(self, wins):
        self.wins = wins


class FlatHarness:
    """Every plan scores the same, so plan_round always reaches
    'nothing beat the current plan' -- which is the path that proves a field
    was actually MEASURED rather than skipped."""

    def __init__(self):
        self.calls = []

    def evaluate(self, batch, screen, block):
        self.calls.append([lbl for lbl, _c, _p in batch])
        return {lbl: Score(10.0) for lbl, _c, _p in batch}


def run_plan_round(plan, idx, live_fields=None):
    """live_fields=None means use the real is_live_field."""
    args = types.SimpleNamespace(rng_base=1, plan_seeds=3, plan_confirm_seeds=3,
                                 plan_rounds=True)
    state = {"plan_field_idx": idx}
    focus = {"name": "D", "cards": [1] * 100, "plan": dict(plan)}
    h = FlatHarness()
    logs = []
    real = plans.is_live_field
    if live_fields is not None:
        plans.is_live_field = lambda p, f, c, cat: f in live_fields
    try:
        got = cli.plan_round(h, None, args, state, focus, "S", {}, [],
                             lambda *a, **k: None, log=logs.append)
    finally:
        plans.is_live_field = real
    return got, state, logs, h


FIELDS = [f for f, _v in plans.SCALAR_FIELDS] + ["card_order"]

print("a dead field no longer eats the cycle:")
# idx 2 is energy_hold_scope, dead while energy_hold is 0 -- pike's exact case.
plan = {"play_priority": "card_order", "energy_hold": 0,
        "card_order": [1, 2, 3], "target_preference": "least_armor"}
check("energy_hold_scope is dead for pike's plan",
      plans.is_live_field(plan, "energy_hold_scope", [1] * 100, {}), False)
got, state, logs, h = run_plan_round(plan, 2)
check("the round still MEASURED (evaluate was called)", len(h.calls) >= 1, True)
check("it skipped at least one field", any("skipped" in m for m in logs), True)
check("the field it settled on is live",
      plans.is_live_field(plan, [m for m in logs if "--" in m][0].split()[1],
                          [1] * 100, {}), True)
check("index advanced past the dead field", state["plan_field_idx"] > 3, True)

print("the index still advances exactly one per field considered:")
got, state, logs, h = run_plan_round(plan, 0, live_fields=set(FIELDS))
check("nothing dead -> idx 0 becomes 1", state["plan_field_idx"], 1)
# Flat scores mean no candidate beats base, so plan_round stops after the
# screening call and never reaches the confirmation block: one call, not two.
check("and it measured once", len(h.calls), 1)
got, state, logs, h = run_plan_round(plan, 0, live_fields={FIELDS[3]})
check("three dead then field 3 -> idx becomes 4", state["plan_field_idx"], 4)
check("it named every field it skipped",
      all(f in logs[0] for f in FIELDS[:3]), True)

print("every SCALAR dead still measures, because card_order is exempt:")
# This is why the `field is None` backstop in plan_round cannot fire today:
# card_order is the last entry and has no liveness gate, so the walk always
# terminates on something. The branch stays as a guard against a future
# fields list that drops it.
got, state, logs, h = run_plan_round(plan, 5, live_fields=set())
check("it did not give up", len(h.calls), 1)
check("it walked to card_order", state["plan_field_idx"], 0)
check("and named all 13 scalars it passed",
      logs[0].count(",") + 1, len(FIELDS) - 1 - 5)
check("no 'every field is dead' claim",
      any("every field is dead" in m for m in logs), False)

print("card_order has no liveness gate and is always reachable:")
got, state, logs, h = run_plan_round(plan, FIELDS.index("card_order"),
                                     live_fields=set())
check("card_order is still measured when every scalar is dead",
      len(h.calls) >= 1, True)
check("and the index wrapped to 0", state["plan_field_idx"], 0)

# ── 2. refined_at counts as movement ──────────────────────────────────────
print()
print("health: measuring and declining is movement:")
BASE = {"tried": {"a": {}}, "best_screen": 20.0}


def first(st):
    return health.check_explorer.__wrapped__(st) if False else None


def explorer_msg(st, tmp=[0]):
    import json
    import os
    import tempfile
    d = tempfile.mkdtemp()
    json.dump(st, open(os.path.join(d, "explore.json"), "w"))
    return health.check_explorer(d)[0]


ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(5),
                        "held_at": hours_ago(5), "refined_at": hours_ago(0.4),
                        "focus": {"name": "Fury of the Tidal"}})
check("refining 0.4h ago passes", ok, True)
check("and says what it is doing", "refining 'Fury of the Tidal'" in msg, True)

ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(5),
                        "refined_at": hours_ago(4)})
check("refining 4h ago still FAILs", ok, False)

ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(0.5),
                        "refined_at": hours_ago(5)})
check("a fresh install wins over a stale refine",
      msg.startswith("slot last changed"), True)

ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(9),
                        "held_at": hours_ago(0.4), "refined_at": hours_ago(5)})
check("a fresh hold still reads as a hold",
      msg.startswith("slot deliberately held"), True)

# pike at 03:00 UTC: installed 4.5h ago, held 5.4h ago, refining every cycle.
ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(4.5),
                        "held_at": hours_ago(5.4), "refined_at": hours_ago(0.1),
                        "focus": {"name": "Fury of the Tidal"}})
check("pike's real 03:00 state now passes", ok, True)

print()
print("states written before this change behave exactly as they did:")
ok, msg = explorer_msg({**BASE, "installed_at": hours_ago(3.1)})
check("no refined_at, installed 3.1h ago -> FAIL", (ok, msg),
      (False, "slot last changed 3.1h ago"))
ok, msg = explorer_msg({**BASE})
check("no timestamps at all", (ok, msg), (False, "slot has never been changed"))

print()
print(f"{FAIL} failure(s) of {N}")
sys.exit(1 if FAIL else 0)
