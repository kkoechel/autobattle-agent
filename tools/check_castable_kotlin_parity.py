#!/usr/bin/env python3
"""Do the Kotlin port's tables still match abagent/castable.py, key for key?

check_castable_parity.py asks the same question one rung up the chain --
castable.py against the main app's inc/deck_castability.php -- and the reason
it exists applies here with more force. There are THREE copies of these
tables: the engine's, the PHP reference's, the Python port's and the Kotlin
port's, and the Kotlin one is the copy nobody can run: it needs a Gradle box,
so it drifted from v4.58 to v4.74 unnoticed while every Python check passed.

A missing producer is the dangerous direction. A verdict is reached by finding
NO producer in the deck, so a key the table has not learned turns a live card
into a "dead" one -- and Archetype.kt CUTS cards on that verdict, on the
phone, with no review.

So this diffs the tables mechanically instead of trusting a comment. Run it
from the repo root; it needs nothing but the two source files.

    python3 tools/check_castable_kotlin_parity.py

DELIBERATE DIVERGENCES, asserted here rather than left to be rediscovered:

  * No chaos tables. The main app must allow for a Chaos cohort roll
    poisoning or recycling for you; the agent league is a plain round-robin
    with no arenas, so Kotlin answers as castable.py does with chaos=False.
    CHAOS_EFFECTS is therefore expected to be absent, not matched.
  * No champion_melee. It is a parameter in Python that nothing in this repo
    passes, so its absence equals the default. The flag can only WITHHOLD a
    verdict, so lacking it makes Kotlin stricter than Python-with-the-flag and
    identical to Python as actually called.
  * No fixpoint. dead_cards() iterates; Archetype makes one pass on purpose
    (see its comment). deadReason() is the unit compared here.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from abagent import castable  # noqa: E402

KT = (Path(__file__).resolve().parent.parent / "android" / "app" / "src" / "main" / "java"
      / "online" / "autobattle" / "agent" / "engine" / "Castable.kt")

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name
          + (("  -- " + detail) if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def strip_comments(src: str) -> str:
    """Drop // and /* */ comments. No string in these tables contains either."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"//[^\n]*", "", src)


def balanced(src: str, start: int, open_ch: str = "(", close_ch: str = ")") -> str:
    """The text inside the brackets that open at src[start]."""
    depth, j = 1, start + 1
    while j < len(src) and depth:
        if src[j] == open_ch:
            depth += 1
        elif src[j] == close_ch:
            depth -= 1
        j += 1
    return src[start + 1:j - 1]


def table(src: str, name: str) -> str:
    m = re.search(r"val\s+" + name + r"\s*=\s*(mapOf|setOf|mapOf<[^>]*>)\s*\(", src)
    if not m:
        raise SystemExit(f"could not find {name} in {KT.name}")
    return balanced(src, m.end() - 1)


def entries(body: str) -> dict[str, str]:
    """Split a mapOf body into {'key': 'raw value'} at top level."""
    out, i = {}, 0
    while True:
        m = re.compile(r'"([^"]+)"\s+to\s+').search(body, i)
        if not m:
            return out
        j, depth = m.end(), 0
        while j < len(body):
            c = body[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c == "," and depth == 0:
                break
            j += 1
        out[m.group(1)] = body[m.end():j]
        i = j + 1


def quoted(body: str) -> set[str]:
    return set(re.findall(r'"([^"]*)"', body))


def arg(body: str, name: str) -> str | None:
    """The `name = setOf(...)` argument of a Spec(...) call, or None."""
    m = re.search(name + r"\s*=\s*setOf\s*\(", body)
    if m:
        return balanced(body, m.end() - 1)
    m = re.search(name + r'\s*=\s*"([^"]*)"', body)
    return m.group(1) if m else None


def spec_fields(body: str) -> dict:
    return {
        "effects": quoted(arg(body, "effects") or ""),
        "costs": quoted(arg(body, "costs") or ""),
        "passives": quoted(arg(body, "passives") or ""),
        "opp": quoted(arg(body, "opp") or ""),
        "requires_stat": arg(body, "requiresStat"),
    }


def main() -> int:
    src = strip_comments(KT.read_text())

    print(f"{KT.name} vs abagent/castable.py\n")

    print("SELF_TALLY -- what tallies a metric for the controller.")
    kt = {k: spec_fields(v) for k, v in entries(table(src, "SELF_TALLY")).items()}
    py = castable.SELF_TALLY
    check("the same metrics", set(kt) == set(py),
          f"kotlin-only {sorted(set(kt) - set(py))}, python-only {sorted(set(py) - set(kt))}")
    for m in sorted(set(kt) & set(py)):
        for field in ("effects", "costs", "passives"):
            want = set(py[m].get(field, ()))
            got = kt[m][field]
            check(f"SELF_TALLY[{m}].{field}", want == got,
                  f"missing {sorted(want - got)}, extra {sorted(got - want)}")
        check(f"SELF_TALLY[{m}].requires_stat",
              kt[m]["requires_stat"] == py[m].get("requires_stat"),
              f"kotlin {kt[m]['requires_stat']!r} vs python {py[m].get('requires_stat')!r}")

    print("\nOPP_TALLY -- how an opponent could open a self-side gate for you.")
    kt_opp = {k: quoted(v) for k, v in entries(table(src, "OPP_TALLY")).items()}
    py_opp = castable.OPP_TALLY
    check("the same metrics", set(kt_opp) == set(py_opp),
          f"kotlin-only {sorted(set(kt_opp) - set(py_opp))}, "
          f"python-only {sorted(set(py_opp) - set(kt_opp))}")
    for m in sorted(set(kt_opp) & set(py_opp)):
        want, got = set(py_opp[m]), kt_opp[m]
        check(f"OPP_TALLY[{m}]", want == got,
              f"missing {sorted(want - got)}, extra {sorted(got - want)}")

    print("\nSTAT_GAIN -- persistent Life/Honor/Shields/Poison.")
    kt_stat = {k: spec_fields(v) for k, v in entries(table(src, "STAT_GAIN")).items()}
    py_stat = castable.STAT_GAIN
    check("the same stats", set(kt_stat) == set(py_stat),
          f"kotlin-only {sorted(set(kt_stat) - set(py_stat))}, "
          f"python-only {sorted(set(py_stat) - set(kt_stat))}")
    for s in sorted(set(kt_stat) & set(py_stat)):
        for field in ("effects", "passives", "opp"):
            want = set(py_stat[s].get(field, ()))
            got = kt_stat[s][field]
            check(f"STAT_GAIN[{s}].{field}", want == got,
                  f"missing {sorted(want - got)}, extra {sorted(got - want)}")

    print("\nThe smaller constants.")
    for name, want in (("BASELINE_METRICS", castable.BASELINE_METRICS),
                       ("POST_PLAY_EVENTS", castable.POST_PLAY_EVENTS),
                       ("REACTIVE_EVENTS", castable.REACTIVE_EVENTS),
                       ("KNOWN_SECTIONS", castable._KNOWN_SECTIONS)):
        got = quoted(table(src, name))
        check(name, set(want) == got,
              f"missing {sorted(set(want) - got)}, extra {sorted(got - set(want))}")
    m = re.search(r"REACHABLE_ENERGY\s*=\s*(\d+)", src)
    check("REACHABLE_ENERGY", bool(m) and int(m.group(1)) == castable.REACHABLE_ENERGY,
          f"kotlin {m.group(1) if m else '?'} vs python {castable.REACHABLE_ENERGY}")
    start = {k: int(v) for k, v in re.findall(r'"(\w+)"\s+to\s+(\d+)', table(src, "START"))}
    check("START", start == castable.START, f"kotlin {start} vs python {castable.START}")

    print("\nThe gravecast `pay` as a second cost site (v4.74, not a table row).")
    check("facts() reads a gravecast pay into altCost",
          re.search(r'"gravecast"', src) is not None and re.search(r"altCost", src) is not None,
          "no altCost in the port: a pay carrying sacrifice or mill tallies nothing")
    check("producer() consults altCost", re.search(r"altCost\s*\?\.", src) is not None
          or re.search(r"f\.altCost", src) is not None)

    print("\nDeliberate divergences -- asserted, not assumed.")
    check("no chaos table (the agent league has no arenas)",
          "CHAOS_EFFECTS" not in src)
    check("no championMelee (nothing in this repo passes it)",
          "championMelee" not in src and "champion_melee" not in src)

    print()
    if FAILED:
        print(f"{len(FAILED)} difference(s) from abagent/castable.py:")
        for f in FAILED:
            print(f"  - {f}")
        return 1
    print("the Kotlin port matches castable.py on every table")
    return 0


raise SystemExit(main())
