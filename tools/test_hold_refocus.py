#!/usr/bin/env python3
"""Does a hold record itself, and leave something to develop?

THE FAILURE THIS PINS. There are two hold branches in cmd_explore, and until
2026-12-01 only one of them stamped `held_at` or left a focus behind. The other
-- "nothing novel cleared the floor", which is the branch an agent with a
STRONG incumbent takes every cycle -- did neither. Measured on the box that
day: pike had taken it 117 times since 11-25 and wren 101, so

  * the health check saw no decision for 134h and 77h and reported a stall,
    while both agents were screening 65-78 candidates every half hour, and
  * `focus` stayed None, and the plan sweep is gated on a focus, so
    plan_field_idx sat at 1 for both against 7 for flint, which had one.

283 of the 311 hold decisions those three agents made were invisible. sable
passed only because it happened to take the branch that stamped.

The trap was inverted, which is why it lasted: the OTHER way out of that
branch restores the best-known deck and focuses it, but only when the
incumbent is BELOW floor_frac * best_ever. So the better the deck in the slot,
the more completely its agent stopped developing it.

    python3 tools/test_hold_refocus.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from abagent import cli, health  # noqa: E402

FAILED: list[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name
          + (("  -- " + detail) if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


CARDS = [1] * 40 + [700] * 60
OTHER = [1] * 50 + [800] * 50
PLAN = {"play_priority": "cheapest"}


def hours_ago(h: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - h * 3600))


def hold(state: dict, tried: dict, cards=CARDS, keep_w=21.6, rebank=12.0) -> dict:
    cli.hold_and_refocus(state, tried, "Pike's Deck", cards, PLAN, keep_w,
                         rebank, "nothing novel cleared the 18.2W floor")
    return state


print("1. A hold is a DECISION and says so.")
st: dict = {}
hold(st, {})
ok("held_at is stamped", bool(st.get("held_at")), repr(st.get("held_at")))
ok("held_reason says what was decided",
   "18.2W floor" in (st.get("held_reason") or ""), repr(st.get("held_reason")))

print("\n2. A LIVE bank is obeyed: hold the deck, do not re-climb it.")
st = {"focus": {"name": "old", "cards": OTHER}}
tried = {"Pike's Deck": {"refined_to": 21.6, "banked_at": hours_ago(2)}}
hold(st, tried)
ok("focus is cleared", st.get("focus") is None, repr(st.get("focus")))
ok("the bank is left intact", tried["Pike's Deck"].get("refined_to") == 21.6)
ok("but the decision is still stamped", bool(st.get("held_at")))

print("\n3. An EXPIRED bank is re-opened, with a fresh patience budget.")
st = {}
tried = {"Pike's Deck": {"refined_to": 21.6, "banked_at": hours_ago(30)}}
hold(st, tried, rebank=12.0)
f = st.get("focus") or {}
ok("a focus is left behind", bool(f.get("cards")), repr(f))
ok("refined_to is cleared", "refined_to" not in tried["Pike's Deck"])
ok("banked_at is cleared", "banked_at" not in tried["Pike's Deck"])
ok("stale is reset, so it is not re-banked next cycle", f.get("stale") == 0)
ok("the screen is recorded", f.get("screen") == 21.6, repr(f.get("screen")))

print("\n4. A deck that was NEVER banked becomes the focus -- pike's own case.")
st = {}
hold(st, {})
f = st["focus"]
ok("focus carries the incumbent's cards", f["cards"] == CARDS)
ok("focus carries its plan", f["plan"] == PLAN)
ok("screens history starts", f["screens"] == [21.6], repr(f.get("screens")))

print("\n5. Re-measuring the SAME deck keeps its history and its patience.")
st = {"focus": {"name": "Pike's Deck", "cards": CARDS, "plan": PLAN,
                "stale": 2, "screens": [20.0, 21.0], "history": ["A"]}}
hold(st, {}, keep_w=21.6)
f = st["focus"]
ok("stale is NOT reset mid-life (refine_patience must stay reachable)",
   f["stale"] == 2, f"stale={f['stale']}")
ok("the screen is appended", f["screens"] == [20.0, 21.0, 21.6], repr(f["screens"]))
ok("history is kept", f["history"] == ["A"])

st = {"focus": {"name": "Pike's Deck", "cards": CARDS, "plan": PLAN,
                "stale": 1, "screens": [1.0] * 12}}
hold(st, {})
ok("screens are capped at 12", len(st["focus"]["screens"]) == 12,
   str(len(st["focus"]["screens"])))

print("\n6. A DIFFERENT deck replaces the focus rather than inheriting it.")
st = {"focus": {"name": "old", "cards": OTHER, "plan": {}, "stale": 5,
                "screens": [9.9]}}
hold(st, {}, cards=CARDS)
f = st["focus"]
ok("the focus is rebuilt for the new cards", f["cards"] == CARDS)
ok("the old deck's staleness does not carry", f["stale"] == 0, f"stale={f['stale']}")
ok("nor its screens", f["screens"] == [21.6], repr(f["screens"]))

print("\n7. END TO END: health.py now reads this state as MOVING.")
# pike's state as it stood: installed 134h ago, held 134h ago, nothing since.
base = {"installed_at": hours_ago(134), "held_at": hours_ago(134),
        "best_screen": 22.8, "tried_ids": ["a"] * 30, "tried": {"x": {}},
        "current": "Pike's Deck"}
with tempfile.TemporaryDirectory() as td:
    Path(td, "explore.json").write_text(json.dumps(base))
    before = health.check_explorer(td)
    stale_leg = next((m for good, m in before if not good and "slot" in m), None)
    ok("BEFORE: health reports the stall", stale_leg is not None, repr(before))

    after = dict(base)
    hold(after, {})
    Path(td, "explore.json").write_text(json.dumps(after))
    legs = health.check_explorer(td)
    slot_leg = next(((good, m) for good, m in legs if "slot" in m), None)
    ok("AFTER: the slot leg passes", bool(slot_leg and slot_leg[0]), repr(slot_leg))
    ok("...and it says the hold was deliberate",
       bool(slot_leg) and "deliberately held" in slot_leg[1], repr(slot_leg))

print("\n8. The plan sweep's gate is a focus, which is why leaving one matters.")
st = {}
hold(st, {})
ok("a held cycle now leaves a focus for plan_round to work on",
   bool((st.get("focus") or {}).get("cards")))

print("\n9. It SAYS it took the deck up -- and does not say it every cycle.")
import contextlib, io  # noqa: E402

def say(state, tried, cards=CARDS):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hold(state, tried, cards=cards)
    return buf.getvalue()

st = {}
out = say(st, {})
ok("a fresh takeup is logged", "taking" in out and "as the focus" in out, repr(out))
# The SECOND cycle re-measures the same focus. A line every half hour would
# bury the one that matters, and "held and developing" is already established.
out2 = say(st, {})
ok("re-measuring the same deck is silent", "taking" not in out2, repr(out2))
out3 = say(st, {}, cards=OTHER)
ok("a different deck is logged again", "taking" in out3, repr(out3))
out4 = say({}, {"Pike's Deck": {"refined_to": 21.6, "banked_at": hours_ago(2)}})
ok("a live bank logs its own reason instead", "was banked after refinement" in out4
   and "taking" not in out4, repr(out4))

print()
if FAILED:
    print(f"{len(FAILED)} failure(s):")
    for f_ in FAILED:
        print(f"  - {f_}")
    raise SystemExit(1)
print("all assertions pass")
