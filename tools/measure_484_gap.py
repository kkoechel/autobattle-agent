#!/usr/bin/env python3
"""How far does engine 4.84 move each agent's stored screen number?

4.84 fixed fireTriggers dropping opPlan, which main measured at 2,730 of
31,122 stored-plan matches changing winner. Every agent's `best_screen` --
the number the rotation floor is computed from, `floor_frac * best_ever` --
was measured on 4.83 or earlier. The question is whether those stored numbers
can still be compared against a fresh screen.

The ONLY sound way to ask is the same deck, the same opponents and the same
seeds through both binaries. Re-screening against today's meta would answer a
different question: the field has moved for a month of reasons that have
nothing to do with the engine, and two screens taken at different times are
not comparable (this project has already paid for that lesson twice).

So: delta = new_wins - old_wins, with everything else held fixed. Any
difference is the engine and nothing else.

Run it under abagent-serialise so it takes one of the box's two slots and
leaves the other for the agents.
"""
import argparse
import glob
import json
import os
import sys

sys.path.insert(0, "/opt/abagent")
from abagent import harness  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True, help="path to the 4.83 binary")
    ap.add_argument("--new", required=True, help="path to the 4.84 binary")
    ap.add_argument("--seeds", type=int, default=11)
    ap.add_argument("--opponents", type=int, default=24)
    ap.add_argument("--rng-base", type=int, default=990_000)
    ap.add_argument("--workdir", default="/opt/abagent/var/gap484")
    ap.add_argument("--only", default="", help="comma-separated agent names")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    os.makedirs(args.workdir, exist_ok=True)
    seeds = [args.rng_base + k for k in range(args.seeds)]
    only = {s for s in args.only.split(",") if s}

    rows = []
    for d in sorted(glob.glob("/opt/abagent/var-*")):
        name = os.path.basename(d)[4:]
        if only and name not in only:
            continue
        sp = os.path.join(d, "explore.json")
        cp = os.path.join(d, "cards.json")
        metas = sorted(glob.glob(os.path.join(d, "meta_*.json")))
        if not (os.path.exists(sp) and os.path.exists(cp) and metas):
            rows.append({"agent": name, "skipped": "no state/catalogue/meta"})
            continue
        st = json.load(open(sp))
        bd = st.get("best_deck") or {}
        cards = bd.get("cards") or []
        if not cards:
            rows.append({"agent": name, "skipped": "no best_deck stored"})
            continue
        cat = json.load(open(cp))
        meta = json.load(open(metas[0]))
        opps = harness.opponents_from_meta(meta)[:args.opponents]
        if not opps:
            rows.append({"agent": name, "skipped": "no opponents in meta"})
            continue

        label = bd.get("name") or "best"
        cand = [(label, cards, bd.get("plan") or {})]
        got = {}
        err = None
        for tag, binary in (("old", args.old), ("new", args.new)):
            try:
                h = harness.Harness(binary, cat, workdir=args.workdir)
                sc = h.evaluate(cand, opps, seeds)
                got[tag] = sc[label]
            except Exception as e:                      # noqa: BLE001
                err = f"{tag}: {type(e).__name__}: {e}"
                break
        if err:
            rows.append({"agent": name, "skipped": err})
            continue

        o, n = got["old"].wins, got["new"].wins
        rows.append({
            "agent": name, "deck": label, "arena": os.path.basename(metas[0]),
            "stored_best_screen": st.get("best_screen"),
            "wins_483": round(o, 2), "wins_484": round(n, 2),
            "delta": round(n - o, 2),
            "sd_483": round(got["old"].wins_sd, 2),
            "sd_484": round(got["new"].wins_sd, 2),
            "n_opponents": len(opps), "n_seeds": len(seeds),
        })
        r = rows[-1]
        print(f"{name:<10} {label[:26]:<26} 4.83 {o:5.2f}W  4.84 {n:5.2f}W  "
              f"delta {n - o:+5.2f}  (sd {got['old'].wins_sd:.2f}/"
              f"{got['new'].wins_sd:.2f}, stored {st.get('best_screen')})",
              flush=True)

    done = [r for r in rows if "delta" in r]
    print()
    if done:
        ds = [r["delta"] for r in done]
        big = [r for r in done if abs(r["delta"]) >= 0.5]
        print(f"{len(done)} agent(s) measured, {args.opponents} opponents x "
              f"{args.seeds} seeds each, identical payloads")
        print(f"  delta: min {min(ds):+.2f}  max {max(ds):+.2f}  "
              f"mean {sum(ds) / len(ds):+.2f}")
        print(f"  |delta| >= 0.5W: {len(big)} of {len(done)}"
              + (" — " + ", ".join(f"{r['agent']} {r['delta']:+.2f}"
                                   for r in big) if big else ""))
        # The floor is floor_frac * best_ever, so what matters is the delta
        # against the STORED number, not against zero.
        print("  (a stored screen is only comparable to a fresh one where "
              "|delta| is small against that deck's own seed spread)")
    for r in rows:
        if "skipped" in r:
            print(f"  skipped {r['agent']}: {r['skipped']}")
    if args.out:
        json.dump(rows, open(args.out, "w"), indent=1)
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
