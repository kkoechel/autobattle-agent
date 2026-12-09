"""abagent — offline deck/plan optimisation against the live AutoBattle meta."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import signal
import sys
import time
import urllib.request

from .api import Api, ApiError
from . import arenas, history, league, second
from .harness import Harness, Opponent, opponents_from_meta
from .plans import card_order_from_deck, describe
from .search import climb, counter_round, deepen, optimise

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Each agent instance gets its own var/: the two accounts have different
# decks, histories and pass expiries, and sharing a cache directory would
# have one silently overwriting the other's state.
VAR = os.environ.get("ABAGENT_VAR") or os.path.join(ROOT, "var")

# The interaction sweep's findings are SHARED, unlike everything else in VAR.
#
# Every other piece of state is per-agent by design -- different accounts,
# decks, histories. Measurements are not: what Enemy Hive is worth next to
# Rune Fortress does not depend on which agent asked, and one sweep costing
# 2 minutes a theme should serve all six agents rather than each repeating it.
#
# Keeping it in VAR was silently wrong rather than loudly: the sweep writes
# var-explore, so the four bot agents each looked in their own empty var- dir,
# found nothing, and quietly fell back to the weakest generator -- the tag
# archetypes that screen 4-10 of 24. No error, just worse decks.
COMBO_STORE = (os.environ.get("ABAGENT_COMBOS")
               or os.path.join(ROOT, "shared", "combos.json"))
BIN = os.path.join(ROOT, "bin")
VALIDATOR = os.path.join(BIN, "validate_linux_amd64")


def _p(name: str) -> str:
    return os.path.join(VAR, name)


def _load_or(name: str, default=None):
    try:
        return _load(name)
    except (FileNotFoundError, ValueError):
        return {} if default is None else default


def _load(name: str):
    with open(_p(name)) as fh:
        return json.load(fh)


# When this process started, for --deadline. Module import is a few
# milliseconds after exec, which is well inside the margin below.
_T0 = time.time()

# Callables that write the run's state to disk, run if we are killed. A run
# that is terminated has still DECIDED things, and until 2026-10-31 it threw
# all of them away: 42.7% of a one-core box went on runs killed at the wall
# with nothing saved.
_FLUSH: list = []


def _on_term(signum, _frame):
    """Save what a killed run measured, and say so honestly when there is none.

    The first version printed "flushed 0 state file(s)" whenever nothing had
    registered, which in the journal reads exactly like a successful save of
    an empty set. Measured over 26h on the box: all 12 kills landed on
    `cycle`, all 12 printed that line, and not one of them saved anything --
    the count was the length of an empty list.

    `cycle` has nothing to register, which is a fact about `cycle` and not an
    oversight to correct: Harness keeps no evaluation cache, and the state it
    does own (slowpath, history, plan, second) is written the moment each
    piece is computed. A truncated cycle loses only in-flight measurements,
    which were never anywhere to be saved from. So distinguish the two cases
    instead of inventing a store: a line that cannot tell "nothing to do"
    from "did nothing" is worse than no line, because it reads as the latter.
    """
    done = failed = 0
    for fn in list(_FLUSH):
        try:
            fn()
            done += 1
        except Exception as e:                       # never die inside a kill
            failed += 1
            print(f"term: flush failed ({e})")
    if not _FLUSH:
        what = ("nothing registered to flush — this command keeps no "
                "incremental state, so only in-flight measurements are lost")
    else:
        what = f"flushed {done} of {len(_FLUSH)} state file(s)"
        if failed:
            what += f" ({failed} failed)"
    print(f"term: signal {signum} after {time.time() - _T0:.0f}s — {what}")
    sys.stdout.flush()
    os._exit(143)                                     # 128 + SIGTERM


def deadline_left(deadline: float) -> float | None:
    """Seconds of wall clock left before the unit's wall, or None if unset."""
    if not deadline or deadline <= 0:
        return None
    return deadline - (time.time() - _T0)


def screen_cap(remaining: float | None, per_deck: float | None, want: int,
               floor: int = 6, margin: float = 0.2) -> tuple[int, str]:
    """How many candidates can be screened in the time that is left?

    The scan screens one batch in a single evaluate() call, so it cannot be
    interrupted part-way -- the only lever is how many decks go into it. This
    sizes the batch from the last batch's measured cost per deck instead of
    starting one that cannot finish: rook spent 23 minutes on a scan, was
    killed at 25, and saved nothing, thirteen times in twelve hours.

    Two refusals to be clever, both deliberate:

    An unknown cost does NOT cap. per_deck is None on an agent's first scan
    and after a VAR wipe, and guessing a cost there would either throttle a
    box that is coping or wave through one that is not.

    The cap never goes below `floor`. A self-calibrating limit that can reach
    zero locks the agent out of the only path that measures the cost it is
    calibrating from, and would do it silently -- the scan would simply stop
    happening. Below the floor the run screens a short batch and overruns,
    which is visible, rather than screening nothing, which is not.
    """
    if remaining is None or per_deck is None or per_deck <= 0:
        return want, ""
    fits = int((remaining * (1.0 - margin)) / per_deck)
    if fits >= want:
        return want, ""
    # min(want, ...) because the floor is a floor on the BATCH, not a demand
    # for decks that do not exist: with 3 candidates and a floor of 6 this
    # returned 6, and the caller would have logged "screening 6 of 3".
    n = min(want, max(floor, fits))
    return n, (f"{remaining:.0f}s left at {per_deck:.1f}s/deck fits {fits}"
               + (f", holding the floor at {n}" if n > fits else ""))


def _save(name: str, obj) -> None:
    os.makedirs(VAR, exist_ok=True)
    tmp = _p(name + ".tmp")
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, _p(name))


def expand(deck: dict) -> list[int]:
    """deck_cards rows -> the engine's flat card list, one entry per copy."""
    out: list[int] = []
    for c in deck["cards"]:
        out.extend([int(c["card_id"])] * int(c["quantity"]))
    return out


# --- commands ------------------------------------------------------------

def check_api(api: Api) -> None:
    """Notice when the server's API changes under us.

    Worth doing every cycle rather than never: the register endpoint gained an
    `arena` parameter in 1.9.0 that removed an entire class of workaround from
    this client, and nothing would have told us. New paths are reported by
    name so a capability we should be using does not sit unnoticed.
    """
    prev = _load_or("api_seen.json")
    try:
        doc, etag = api.spec(prev.get("etag"))
    except Exception as e:                      # never block a cycle on this
        print(f"api: version check failed ({e.__class__.__name__}), continuing")
        return
    if doc is None:                             # 304, nothing changed
        return
    version, paths = str(doc["info"]["version"]), set(doc["paths"])

    if prev.get("version") != version:
        print(f"api: version {prev.get('version', '(first run)')} -> {version}")
    added = paths - set(prev.get("paths") or [])
    removed = set(prev.get("paths") or []) - paths
    if prev and added:
        print(f"api: NEW endpoints: {', '.join(sorted(added))}")
    if prev and removed:
        print(f"api: REMOVED endpoints: {', '.join(sorted(removed))}")
    _save("api_seen.json", {"version": version, "paths": sorted(paths),
                            "etag": etag})


GAMEPLAY_FIELDS = ("cost", "deck_limit", "rarity", "supertype", "subtype",
                   "is_retired", "is_vip")


def card_fingerprints(catalog: list[dict]) -> dict[str, str]:
    """A hash per card over the fields that change how it PLAYS.

    Deliberately not the whole row: rules_text, flavour, art and ratings move
    without altering a single simulation, and a detector that fires on those
    is one nobody reads.
    """
    import hashlib
    out = {}
    for c in catalog:
        parts = [str(c.get(f)) for f in GAMEPLAY_FIELDS]
        parts.append(json.dumps(c.get("effects_json"), sort_keys=True))
        parts.append(json.dumps(c.get("stats_json"), sort_keys=True))
        parts.append(json.dumps(sorted(c.get("tags") or [])))
        out[str(c["id"])] = hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
    return out


def detect_card_changes(catalog: list[dict], our_cards: set[int], log=print) -> set[int]:
    """Cards whose rules moved since the last fetch. Returns the changed ids.

    This matters more than it looks. Every measurement the agent holds was
    taken under the rules in force at the time -- the tuned card_order, the
    census, the archetype scores, the historical standings. A balance change
    silently invalidates all of it, and nothing about it is visible to the
    search: it compares candidates against the incumbent, so a change that
    moves the whole format leaves every comparison looking normal while the
    absolute answer has shifted underneath.

    Observed: Warrior Bee went 2 -> 3 energy, fifteen copies of it in our
    deck, and the measured cost was -0.7W. Six other cards moved in the same
    edit, two of them fifteen-copy staples of the explorer's deck.
    """
    now = card_fingerprints(catalog)
    prev = _load_or("card_fingerprints.json")
    _save("card_fingerprints.json", now)
    if not prev:
        return set()

    changed = {int(cid) for cid, h in now.items()
               if cid in prev and prev[cid] != h}
    if not changed:
        return set()

    names = {int(c["id"]): c.get("name") for c in catalog}
    mine = changed & our_cards
    log(f"cards: {len(changed)} card(s) changed rules — "
        + ", ".join(f"{names.get(c, c)}" for c in sorted(changed)[:6]))
    if mine:
        log(f"cards: {len(mine)} of them are IN OUR DECK "
            f"({', '.join(str(names.get(c, c)) for c in sorted(mine))}) — "
            f"re-baselining rather than waiting for the hourly slot")
    return changed


def tolerate_outage(args, e: ApiError) -> int:
    """Swallow a brief upstream failure; surface a sustained one.

    A 503 from the game server killed a cycle outright. One blip should not,
    since the next cycle is ten minutes away and will simply retry -- but
    exiting 0 unconditionally would make a real outage invisible, which is the
    same failure as every other stall here: healthy-looking silence.

    So consecutive failures are counted in var/. Below the threshold this is a
    logged skip and a clean exit; at or above it the process exits non-zero so
    systemd marks the unit failed and `systemctl --failed` shows it.
    """
    st = _load_or("outage.json")
    n = int(st.get("consecutive") or 0) + 1
    st["consecutive"] = n
    st["last"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    _save("outage.json", st)
    if n < args.outage_tolerance:
        print(f"cycle: upstream unavailable ({e}); skipping this cycle "
              f"({n}/{args.outage_tolerance} consecutive)")
        return 0
    print(f"cycle: upstream unavailable {n} cycles running ({e}) — failing "
          f"loudly so this is visible", file=sys.stderr)
    return 1


def clear_outage() -> None:
    st = _load_or("outage.json")
    if st.get("consecutive"):
        _save("outage.json", {"consecutive": 0})


def cmd_fetch(args, api: Api) -> int:
    check_api(api)
    os.makedirs(BIN, exist_ok=True)
    vv = api.validator_version()
    want = vv["go"]["version"]
    have = None
    if os.path.exists(VALIDATOR):
        import subprocess
        have = subprocess.run([VALIDATOR, "-version"], capture_output=True,
                              text=True).stdout.strip().split()[-1].lstrip("v")
    if have != want:
        url = vv["go"]["urls"]["linux_amd64"]
        print(f"validator {have or 'absent'} -> v{want}, downloading {url}")
        with urllib.request.urlopen(url, timeout=180) as r:
            blob = r.read()
        with urllib.request.urlopen(url + ".sha256", timeout=60) as r:
            want_sum = r.read().decode().split()[0]
        got = hashlib.sha256(blob).hexdigest()
        if got != want_sum:
            print(f"FATAL sha256 mismatch: {got} != {want_sum}", file=sys.stderr)
            return 1
        # Write beside it and rename, never open the live path for writing.
        #
        # open(VALIDATOR, "wb") truncates the file in place, and Linux refuses
        # that with ETXTBSY while ANY process is executing it. With ten agents
        # on one box a version bump means several of them try to replace the
        # binary while the others are mid-simulation, and four units failed
        # that way on the v4.24 bump:
        #
        #   OSError: [Errno 26] Text file busy: bin/validate_linux_amd64
        #
        # os.replace() is an atomic rename onto the same filesystem: a process
        # already running the old binary keeps its inode and finishes
        # normally, and a process starting afterwards gets the new one. The
        # checksum is verified above, so whichever agent wins the race writes
        # identical bytes.
        tmp = VALIDATOR + f".new.{os.getpid()}"
        try:
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.chmod(tmp, 0o755)
            os.replace(tmp, VALIDATOR)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        print(f"validator v{want} verified ({len(blob)} bytes)")
    else:
        print(f"validator v{have} already current")

    # The FULL catalog: fields=slim/rules drop effects_json and stats_json,
    # which the engine needs, and playable=1 drops token cards -- a deck that
    # creates tokens silently no-ops if the token definitions are missing.
    cards = api.cards()
    prev_ids: set[int] = set()
    try:
        deck = api.deck(args.deck_id) if getattr(args, "deck_id", None) else None
        prev_ids = {int(c["card_id"]) for c in (deck or {}).get("cards", [])}
    except ApiError:
        pass
    changed = detect_card_changes(cards, prev_ids)
    _save("cards.json", cards)
    if changed:
        # Anything measured under the old rules is now an opinion. The
        # explored-seed list is cleared for the changed cards specifically, so
        # the explorer re-tests a card whose rules moved instead of skipping
        # it forever on the strength of a measurement that no longer applies.
        st = _load_or("explore.json")
        dirty = False
        if st.get("explored"):
            st["explored"] = sorted(set(st["explored"]) - changed)
            dirty = True
        # The same reasoning reaches the DECKS, not only the cards. A deck
        # banked as "stopped improving" was climbed against a catalogue that
        # no longer exists, and the card that would have improved it may be
        # the one that just moved. So the banked verdicts go too, and the
        # explorer may climb those decks again instead of holding them on a
        # measurement that no longer applies.
        reopened = 0
        for _e in (st.get("tried") or {}).values():
            if isinstance(_e, dict) and _e.pop("refined_to", None) is not None:
                _e.pop("banked_at", None)
                reopened += 1
        if reopened:
            print(f"cards: re-opened {reopened} banked deck(s); their climbs "
                  f"were measured under the old rules")
            dirty = True
        if dirty:
            _save("explore.json", st)
        sp = _load_or("slowpath.json")
        sp["last"] = 0          # force the slow path on this cycle
        _save("slowpath.json", sp)
    print(f"cards: {len(cards)} (full catalog, tokens included)")

    meta = api.meta(args.arena)
    _save(f"meta_{args.arena}.json", meta)
    print(f"meta {args.arena}: {len(meta['decks'])} decks from cohort "
          f"{meta['cohort_id']} finalized {meta['finalized_at']}")
    return 0


def card_info_map(catalog: list[dict]) -> dict[int, dict]:
    return {int(c["id"]): {"subtype": c.get("subtype"),
                           "supertype": c.get("supertype"),
                           "tags": c.get("tags") or []} for c in catalog}


def _setup(args, api: Api):
    cards_cat = _load("cards.json")
    meta = _load(f"meta_{args.arena}.json")
    deck = api.deck(args.deck_id)
    mine = expand(deck)
    opps = opponents_from_meta(meta, exclude_deck_ids={args.deck_id})
    h = Harness(VALIDATOR, cards_cat, workdir=VAR)
    return h, deck, mine, opps, card_info_map(cards_cat)


def cmd_baseline(args, api: Api) -> int:
    h, deck, mine, opps, _info = _setup(args, api)
    plan = deck.get("battle_plan") or {}
    print(f"deck {args.deck_id} '{deck['name']}' — {len(mine)} cards, "
          f"{len(set(mine))} distinct")
    print(f"plan: {describe(plan)}")
    print(f"field: {len(opps)} opponents from {args.arena}")
    seeds = [1_000_000 + i for i in range(args.seeds)]
    t = time.time()
    s = h.evaluate([("me", mine, plan)], opps, seeds)["me"]
    print(f"\n{s}")
    print(f"({len(opps) * args.seeds} matches in {time.time() - t:.1f}s)")
    return 0


def cmd_climb(args, api: Api) -> int:
    h, deck, mine, opps, info = _setup(args, api)
    start = dict(deck.get("battle_plan") or {})
    if args.seed_card_order and not start.get("card_order"):
        start["card_order"] = card_order_from_deck(mine)
    t = time.time()
    plan, score, hist = climb(h, mine, opps, start, card_info=info,
                              sweep_seeds=args.sweep_seeds,
                              confirm_seeds=args.confirm_seeds,
                              max_sweeps=args.sweeps, min_t=args.min_t,
                              confirm_top=args.confirm_top,
                              rng=random.Random(args.rng))
    print(f"\n{sum(1 for s in hist if s.confirmed)} confirmed of {len(hist)} "
          f"challengers, {time.time() - t:.0f}s")
    _save(f"plan_{args.deck_id}.json", plan)
    print(f"wrote var/plan_{args.deck_id}.json")
    if args.apply:
        api.update_deck(args.deck_id, battle_plan=plan)
        print(f"applied to deck {args.deck_id}")
        if args.register:
            r = api.register(args.deck_id)
            print(f"registered: {json.dumps(r)[:200]}")
    else:
        print("(not applied — pass --apply to write it to the deck)")
    return 0


def best_rebase(h, api, mine, plan, store, opps, seeds, catalog=None,
                meta_decks=None, own_ids=None, top_n=12, window=24, log=print):
    """A new list built on the strongest recent deck's core, measured head to head.

    Candidates come from a WINDOWED record, not one cohort's rank and not
    all-time. One cohort is a coin flip -- we adopted a deck on a single #1
    finish whose all-time mean rank was 14. All-time is no better, because
    deck_id survives a rewrite: that same deck stepped from ~33 wins to ~61
    inside one cohort when its owner rebuilt it.

    The net is deliberately wide (12, not 4). The top decks sit within about
    two wins of each other, which is well inside a single cohort's noise, so a
    deck sitting 8th on mean rank is not meaningfully worse than one sitting
    3rd -- and it is far more likely to be a DIFFERENT archetype, which is the
    entire point of re-basing. A narrow net just fetches another copy of the
    basin we are already in.

    Every candidate is scored in ONE batch against a common field with all
    candidates and ourselves removed, so nobody is credited for beating a copy
    of itself and every comparison sees identical opposition.

    What is scored is NOT the candidate's own list. Adopting that verbatim is
    copying, which `novelty` already forbids everywhere else in this package,
    and doing it here is how deck 40806 came to field another account's exact
    100 cards for four days. Each candidate is reduced to its core by
    `derive_from` and the rest of the deck is ours, so what gets measured is
    the list we would actually field -- the measurement and the write are the
    same deck, which is the only way the +3W gate means anything.
    """
    from .archetype import derive_from
    from . import novelty

    catalog = catalog or {}
    meta_decks = meta_decks or []
    recs = history.deck_records(store, min_appearances=3, window=window)[:top_n]
    cands = []
    for rec in recs:
        try:
            pub = api.public_deck(rec.deck_id)
        except Exception:
            continue
        ids = pub.get("card_ids") or []
        if not ids:
            for c in pub.get("cards") or []:
                ids.extend([int(c["card_id"])] * int(c["quantity"]))
        if len(ids) < 90:
            continue
        got = derive_from(ids, mine, catalog, meta_decks, own_ids, log=log)
        if not got:
            log(f"rebase: '{rec.name[:22]}' cannot be built on without "
                f"becoming a copy of it — skipped")
            continue
        dcards, dorder = got
        bp = dict(pub.get("battle_plan") or {})
        if bp.get("card_order"):
            # Their order names their cards, and half of them are no longer in
            # the deck. Re-order on what we actually field: their core first,
            # in their own quantity order, then ours.
            bp["card_order"] = dorder
        cands.append((rec, dcards, bp, ids))
    if not cands:
        return None

    drop = {c[0].deck_id for c in cands}
    field = [o for o in opps if o.deck_id not in drop]
    log(f"rebase: {len(cands)} candidates from the last {window} cohorts, "
        f"{len(field)} common opponents")

    batch = [("ours", mine, plan)]
    batch += [(f"c{i}", dcards, bp) for i, (_, dcards, bp, _) in enumerate(cands)]
    res = h.evaluate(batch, field, seeds)
    ours = res["ours"]

    best = None
    for i, (rec, dcards, bp, src) in enumerate(cands):
        sc = res[f"c{i}"]
        gain = sc.wins - ours.wins
        if sc.key > ours.key and (best is None or gain > best[1]):
            best = ({"deck_id": rec.deck_id, "deck_name": rec.name,
                     "rank": round(rec.mean_rank), "cards": dcards,
                     "battle_plan": bp,
                     "shared": novelty.overlap(dcards, src)}, gain)
    if best:
        log(f"rebase: best is a list built on {best[0]['deck_name'][:24]} "
            f"(mean rank {best[0]['rank']}, sharing {best[0]['shared']}/100) "
            f"at {best[1]:+.1f}W")
    return best


def cmd_adopt(args, api: Api) -> int:
    """Re-base our deck onto a list from the field, measured first.

    Hill climbing cannot cross a valley. Our deck sits ~19 wins behind the top
    of the field and the best single swap found so far is worth +1.5, so the
    incremental path stalls in its own basin long before #1. Every deck is
    public -- GET /meta returns each finalized cohort deck's full card list
    and battle plan -- so the cheap move is to start from a basin that is
    already good and search from there.

    Nothing is adopted unadopted-and-unmeasured: the candidate and the
    incumbent are scored head to head on shared seeds first, and a list that
    does not actually beat ours is refused however well it placed. A cohort
    rank is one seed per pairing; our own measurement is not.
    """
    h, deck, mine, opps, _info = _setup(args, api)
    meta = _load(f"meta_{args.arena}.json")
    src = next((d for d in meta["decks"] if d["rank"] == args.from_rank), None)
    if not src:
        print(f"no deck at rank {args.from_rank} in the cached {args.arena} meta")
        return 1

    # Score both against the same field, excluding the candidate itself so it
    # is not credited for beating a copy of itself.
    field = [o for o in opps if o.deck_id != src.get("deck_id")]
    seeds = [660000 + i for i in range(args.seeds)]
    plan = src.get("battle_plan") or {}
    res = h.evaluate([("ours", mine, deck.get("battle_plan") or {}),
                      ("theirs", src["cards"], plan)], field, seeds)
    ours, theirs = res["ours"], res["theirs"]
    print(f"ours            {ours}")
    print(f"rank {src['rank']} {src['deck_name'][:18]:18} {theirs}")

    if theirs.key <= ours.key:
        print(f"refusing: rank {src['rank']} does not beat our deck on {args.seeds} "
              f"shared seeds ({theirs.wins - ours.wins:+.1f}W)")
        return 0
    if not args.apply:
        print(f"would adopt ({theirs.wins - ours.wins:+.1f}W) — pass --apply")
        return 0

    counts: dict[int, int] = {}
    for cid in src["cards"]:
        counts[cid] = counts.get(cid, 0) + 1
    api.update_deck(args.deck_id,
                    cards=[{"card_id": c, "quantity": q} for c, q in sorted(counts.items())],
                    battle_plan=plan)
    print(f"adopted rank {src['rank']} '{src['deck_name']}' into deck "
          f"{args.deck_id}: {sum(counts.values())} cards, {len(counts)} distinct, "
          f"{theirs.wins - ours.wins:+.1f}W")
    print("the cycle will iterate from here")
    return 0


CKPT_PREFIX = "abagent ckpt"


def checkpoint(api: Api, cards: list[int], plan: dict, label: str,
               keep: int = 4, log=print) -> int | None:
    """Save the current list as its own deck before something changes it.

    Every gain here is measured offline against a snapshot of the field, and
    the live cohort is the thing that actually decides. A re-base or an
    accepted swap can therefore look right and still be worse in play, and
    without a copy the previous list is simply gone -- PUT /decks/{id}
    overwrites in place and keeps no history.

    Slots are finite (17 by default, from user_deck_limit), so the oldest
    checkpoints are pruned rather than accumulated. Only decks this agent
    named are ever deleted.
    """
    # Prune first: at the cap a create fails, and a prune that runs afterwards
    # never runs at all. The limit is enforced now, and since API 1.13.0
    # GET /decks reports slots.available directly, so this can be checked
    # rather than discovered as a 400.
    _prune_checkpoints(api, keep - 1, log)
    try:
        sl = api.slots()
        if sl.get("available") == 0 and not sl.get("admin_exempt"):
            log(f"checkpoint: no slots free ({sl.get('used')}/{sl.get('limit')}), "
                f"skipping the snapshot rather than failing the cycle")
            return None
    except ApiError:
        pass

    try:
        counts: dict[int, int] = {}
        for cid in cards:
            counts[cid] = counts.get(cid, 0) + 1
        made = api.create_deck(f"{CKPT_PREFIX} {label}"[:80])
        did = int(made["deck"]["id"] if "deck" in made else made["id"])
        api.update_deck(did, cards=[{"card_id": c, "quantity": q}
                                    for c, q in sorted(counts.items())],
                        battle_plan=plan)
        log(f"checkpoint: saved deck {did} '{CKPT_PREFIX} {label}'")
    except ApiError as e:
        log(f"checkpoint: could not save ({e}) — continuing unsaved")
        return None

    return did


def _prune_checkpoints(api: Api, keep: int, log=print) -> None:
    """Keep the newest `keep` agent checkpoints, delete the rest.

    Self-imposed rather than required: the website's user_deck_limit (17 plus
    purchased slots) lives in api/decks.php and the v1 path never consults it.
    But an account past that limit is awkward in the web UI -- api/decks.php
    carries a comment about the API and the UI having disagreed before, and
    "a 100th deck the UI insisted was over the limit" is exactly the mess this
    would recreate. Only decks this agent named are ever deleted.
    """
    try:
        mine = [d for d in api.decks()
                if str(d.get("name", "")).startswith(CKPT_PREFIX)]
        mine.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
        for old in mine[max(0, keep):]:
            api.delete_deck(int(old["id"]))
            log(f"checkpoint: pruned {old['id']} '{old['name']}'")
    except ApiError as e:
        log(f"checkpoint: prune skipped ({e})")


def cmd_ask(args, api: Api) -> int:
    """Write the proposal question to a file, or validate answers from one.

    Two halves of the same loop, usable with no Anthropic key at all:
      abagent ask            -> var/question.txt, hand it to any Claude session
      abagent ask --answers  -> read proposals back, measure them, apply a winner

    The measurement is identical either way. A proposal is a hypothesis
    whatever produced it, and the engine is what decides.
    """
    from . import propose as P
    from .moves import as_counter, package, swap, swap_ranks
    from .search import sweep_and_confirm

    h, deck, mine, opps, _info = _setup(args, api)
    catalog = {int(c["id"]): c for c in _load("cards.json")}
    plan = deck.get("battle_plan") or {}
    counts = dict(as_counter(mine))

    if not args.answers:
        seeds = [330000 + i for i in range(args.seeds)]
        sc = h.evaluate([("me", mine, plan)], opps, seeds)["me"]
        by = {o.slot_id: o for o in opps}
        focus = []
        for sid, (w, l, d) in sc.per_opponent.items():
            n = max(1, w + l + d)
            if w / n >= 0.98:
                continue
            focus.append({"name": by[sid].name, "win": 100 * w / n,
                          "draw": 100 * d / n, "loss": 100 * l / n,
                          "counts": dict(as_counter(by[sid].cards))})
        focus.sort(key=lambda f: -(f["loss"] + 0.5 * f["draw"]))
        text = P.build_question(counts, plan, focus[:args.focus], catalog, args.n)
        path = _p("question.txt")
        with open(path, "w") as fh:
            fh.write(text)
        print(f"wrote {path} ({len(text)} chars, ~{len(text)//4} tokens)")
        print(f"current: {sc}")
        print("answer it with any Claude session, save the JSON array, then:")
        print(f"  python3 -m abagent.cli --deck-id {args.deck_id} ask "
              f"--answers <file.json>")
        return 0

    rows = P.extract_json(open(args.answers).read())
    if not rows:
        print("no parseable proposals in that file")
        return 1
    print(f"{len(rows)} proposals; building candidates")

    ranks = swap_ranks(len(plan.get("card_order") or []))
    # `or 1` would turn a token's deck_limit of 0 into a legal 1-of. A card
    # with no limit recorded at all still defaults to 1; a card recorded as 0
    # stays 0, and swap() then refuses it.
    def _limit(d: dict) -> int:
        v = d.get("deck_limit")
        return int(v) if v is not None else 1
    limits = {int(cid): _limit(d) for cid, d in catalog.items()}
    cands, seen = [], []
    for r in rows:
        # A PACKAGE IS ONE CANDIDATE. Its pieces are measured standing
        # together, which is the only way a synergy can show a gain at all --
        # split into separate candidates, each piece is measured without its
        # partners and correctly found worthless.
        if r.get("swaps"):
            for base in ranks[:2]:
                out = package(mine, plan, r["swaps"], limits, base_rank=base)
                if out:
                    cands.append(out)
                    seen.append(r)
            continue
        limit = limits.get(r["add"], 1)
        for rank in ranks[:2]:
            out = swap(mine, plan, r["cut"], r["add"],
                       min(r["qty"], limit), limit, rank=rank)
            if out:
                cands.append(out)
                seen.append(r)
    if not cands:
        print("none of the proposals were legal swaps in this deck")
        return 1

    got = sweep_and_confirm(h, mine, plan, cands, opps, random.Random(5),
                            args.sweep_seeds, 21, args.min_t, 1,
                            args.validate_seeds)
    if not got:
        print("no proposal survived validation")
        return 0
    cards, newplan, gain, t = got
    idx = next(i for i, c in enumerate(cands) if c == (cards, newplan))
    r = seen[idx]
    nm = lambda c: catalog.get(c, {}).get("name", c)
    if r.get("swaps"):
        print(f"ACCEPTED package \"{r['package']}\"  {gain:+.1f}W t={t:.1f}")
        for sw in r["swaps"]:
            print(f"    -{sw['qty']} {nm(sw['cut'])}  +{sw['qty']} {nm(sw['add'])}")
    else:
        print(f"ACCEPTED -{r['qty']} {nm(r['cut'])} +{r['qty']} {nm(r['add'])}"
              f"  {gain:+.1f}W t={t:.1f}")
    print(f"  model's reason: {r['why']}")
    if args.apply:
        checkpoint(api, mine, plan, f"{time.strftime('%m-%d %H:%M')} pre-proposal")
        c2: dict[int, int] = {}
        for cid in cards:
            c2[cid] = c2.get(cid, 0) + 1
        api.update_deck(args.deck_id,
                        cards=[{"card_id": c, "quantity": q} for c, q in sorted(c2.items())],
                        battle_plan=newplan)
        print(f"applied to deck {args.deck_id}")
    else:
        print("(not applied — pass --apply)")
    return 0


def _theme_tags(args) -> set[str] | None:
    """The tags this agent may build around, or None for no constraint.

    Empty string means unconstrained rather than "no tags allowed" -- the
    flag is absent for most agents and an empty set would silently stop them
    composing anything at all.
    """
    raw = (getattr(args, "theme_tags", "") or "").strip()
    if not raw:
        return None
    return {t.strip() for t in raw.split(",") if t.strip()}


def enter_tournaments(api: Api, deck_id: int, log=print) -> int:
    """Enter every open tournament this deck is legal for.

    Tournaments do not carry a standing registration -- route_cohort_register
    sets $standing = empty($arena['is_tournament']), so user_arena_decks is
    never written and each daily instance must be entered on its own. Nothing
    warns you about this: a deck registered once simply stops appearing, and a
    deck registered long ago keeps appearing in instances nobody chose it for.
    Found exactly that: a month-old deck sitting in tonight's nightly
    tournament while the tuned one played only the 10-minute cohorts.

    Legality is left to the server. deck_meets_rules runs on registration with
    an explicit arena, so a Standard deck gets a clean 400 from the Pauper and
    Champion tournaments rather than silently entering a format it cannot win.

    Tournaments are also the format this whole approach suits best: ~77 matches
    per pairing instead of one, so the seed variance that dominates a single
    cohort is averaged away, and a deck that is genuinely better wins.
    """
    entered = 0
    try:
        cohorts = api.cohort().get("open_cohorts") or []
    except ApiError as e:
        log(f"tournaments: could not list cohorts ({e})")
        return 0

    for c in cohorts:
        slug = c.get("arena_slug") or ""
        if "tournament" not in slug:
            continue
        mine = c.get("my_deck") or {}
        if mine.get("deck_id") == deck_id:
            continue
        try:
            res = api.register(deck_id, arena=slug)
            log(f"tournaments: entered {slug} (closes {c['closes_at'][:16]})"
                + (f", replacing '{mine.get('name')}'" if mine else ""))
            entered += 1
        except ApiError as e:
            if e.status in (400, 403):      # illegal deck or gated arena
                continue
            log(f"tournaments: {slug} failed ({e})")
    return entered


def register_when_targetable(api: Api, arena: str, deck_id: int,
                             wait_limit: int = 240, poll: int = 5) -> bool:
    """Register only while `arena` is the cohort register() will actually hit.

    POST /cohort/register takes no arena: it enters whichever open cohort
    closes soonest, over all ~12 arenas, which rotate on ~53-second offsets.
    Calling at the wrong moment either 403s (the next arena is playtester-only)
    or -- far worse -- silently enters a DIFFERENT arena, where a deck tuned
    for Standard is either illegal or simply wrong, and nothing says so.

    So we wait for the target arena to reach the front of the queue. That
    window is about 50 seconds wide and comes round every 10 minutes.
    """
    # API >= 1.9.0 takes an explicit arena, which is durable (it writes
    # user_arena_decks) and validates the deck against that arena's rules.
    # That makes the whole timing dance below unnecessary -- it stays only as
    # a fallback for a server that predates the parameter.
    try:
        res = api.register(deck_id, arena=arena)
        print(f"register: {res.get('message') or 'entered ' + arena}"
              f"{' (standing)' if res.get('standing') else ''}")
        return True
    except ApiError as e:
        if e.status not in (400, 404, 422):
            raise
        print(f"register: server did not accept an explicit arena ({e.status}); "
              f"falling back to waiting for the rotation")

    end = time.time() + wait_limit
    while True:
        nxt = api.next_closing_cohort()
        if nxt and nxt.get("arena_slug") == arena:
            api.register(deck_id)
            print(f"register: entered {arena} cohort {nxt['cohort_key'][:12]} "
                  f"({nxt['seconds_remaining']}s before it closed)")
            return True
        if time.time() >= end:
            where = nxt.get("arena_slug") if nxt else "nothing"
            print(f"register: gave up after {wait_limit}s -- {where} kept the "
                  f"front of the queue, and registering there would not have "
                  f"been {arena}")
            return False
        if nxt:
            print(f"register: waiting for {arena}; {nxt['arena_slug']} closes "
                  f"first in {nxt['seconds_remaining']}s", flush=True)
        time.sleep(poll)


def cmd_league(args, api: Api) -> int:
    """Report -- or with --apply, act on -- every league we could be in.

    Read-only by default, because the two routes it needs do not exist yet
    (see api.leagues()). Against a deployed route this prints one line per
    league saying what it would do and why; --apply carries it out.

    The working deck is the SOURCE, never the entry: league.execute() writes
    the league's own scratch deck and then spends the day's one change to
    point the entry at it. See the module docstring in league.py for why one
    deck would quietly cheat.
    """
    src = api.deck(args.deck_id)
    catalog = {int(c["id"]): c for c in api.cards()}
    return 0 if _league_pass(api, catalog, expand(src),
                             src.get("battle_plan") or {},
                             apply=args.apply) is not None else 1


def _league_pass(api: Api, catalog: dict[int, dict], cards: list[int],
                 plan: dict, apply: bool, log=print) -> int | None:
    """Decide and (with apply) act on every league. Shared by `league` and
    `cycle`, so the unattended path and the one a human runs cannot drift."""
    leagues = league.fetch(api, log=log)
    if not leagues:
        return 0
    # The declare-and-check half of arenas.EXPANSIONS: a playable card filed
    # under no known expansion means a new expansion exists and every
    # restricted pool we build is missing it.
    unfiled = arenas.unfiled_playable(catalog)
    if unfiled:
        log(f"league: WARNING {len(unfiled)} playable card(s) carry no known "
            f"expansion tag (e.g. {unfiled[:5]}) — arenas.EXPANSIONS is "
            f"probably missing an expansion, so restricted pools are short")
    decks = api.decks()
    live = {lg.slug for lg in leagues}
    moved = 0
    for lg in leagues:
        want = league.deck_name_for(lg)
        have = {str(d.get("name") or ""): int(d["id"]) for d in decks}
        deck_id = have.get(want)
        # The league deck's OWN contents, which is the comparison gate 9
        # trusts instead of the server's deck_edited_since_entry.
        cur = None
        if deck_id:
            try:
                row = api.deck(deck_id)
                cur = (expand(row), row.get("battle_plan") or {})
            except ApiError as e:
                log(f"league: could not read deck {deck_id} ({e})")
        d = league.decide(lg, cards, catalog, deck_id,
                          league_deck=cur, working_plan=plan)
        # Only provision a deck for a league we can actually enter. Deciding
        # first costs nothing and saves a slot per league we hold on -- 2 of
        # 17 went this way on the first live run.
        if apply and d.need == "deck":
            deck_id = league.ensure_deck(api, lg, decks, live)
            if deck_id:
                decks = api.decks()
                d = league.decide(lg, cards, catalog, deck_id,
                                  working_plan=plan)
        log(f"{lg.slug}: day {lg.day}/{lg.days_total}"
              f"{' [' + ','.join(sorted(lg.expansions)) + ']' if lg.expansions else ''}"
              f"{' rarities=' + ','.join(sorted(lg.rarities)) if lg.rarities else ''}"
              f" -> {d.act.upper()}: {d.reason}"
              + (f" (cards {d.illegal[:5]})" if d.illegal else ""))
        if apply and d.act != "hold" and deck_id:
            moved += 1 if league.execute(api, lg, d, deck_id, cards, plan,
                                         log=log) else 0
    if not apply:
        log("league: read-only (pass --apply to act)")
    return moved


# Entries another loop already owns, as (account, league-slug prefix).
# league-refine must not touch these.
#
# MEASURED on 2026-11-19, not reasoned about. abagent.service's hourly `cycle`
# mirrors main's working arena deck into every league that deck is legal for,
# and the journal says exactly which that is -- one 16:06 run, all three
# leagues:
#
#   standard-league-nov-22  -> SUBMIT: the working cards has moved on
#   pauper-league-nov-22    -> HOLD: 8 card(s) this league forbids
#   expansion-...-nov-22    -> HOLD: 11 card(s) this league forbids
#
# So Standard is the single entry that two loops can both write, and `cycle`
# writes it hourly. A refinement there survives at most an hour; and once the
# week starts it would also spend main's ONE change for the day on a deck
# `cycle` is about to replace -- the worse of the two costs, because the
# change is gone whether or not the deck is.
#
# The other way round is safe, by the same measurement rather than by hope:
# the +0.6W card swap refinement submitted into main's EXPANSION entry at
# 01:37 was still in deck 206022 at 16:14, fourteen `cycle` runs later, because
# that deck is illegal there and `cycle` can only hold.
#
# A PREFIX, not a slug, because the slug carries the week
# ("standard-league-nov-22") and this collision is structural -- it returns
# with next week's league under a new name.
CYCLE_OWNED: tuple[tuple[str, str], ...] = (("abagent", "standard-league"),)


def cycle_owned(who: str, slug: str) -> bool:
    """Is this (account, league) entry written by abagent.service's cycle?"""
    return any(who == acct and slug.startswith(pre)
               for acct, pre in CYCLE_OWNED)


def _refine_accounts(paths: list[str], log=print) -> list[tuple[str, Api]]:
    """(who, Api) for each env file that holds a key. Keys are never printed.

    The caller lists the files explicitly, and that is the safety boundary
    rather than a convenience: this box also holds an env file for a REAL
    person's account (a human who happens to run an explorer on it), and a
    glob would have swept it in. Refinement could still never submit for it,
    because it only ever improves an entry that already exists and that
    account has none -- but "could not" is a better guarantee when it is two
    independent reasons rather than one.
    """
    out: list[tuple[str, Api]] = []
    for p in paths:
        who = os.path.basename(p).replace(".env", "")
        key = league.key_from(p)
        if not key:
            log(f"  {who}: no AB_API_KEY in {p}")
            continue
        out.append((who, Api(key)))
    return out


def cmd_league_refine(args, _api) -> int:
    """Improve the decks we already have entered, against the league's field.

    THE GAP THIS FILLS. `cycle` mirrors one account's working deck into every
    league it is legal for, which is nothing for a league in a format that
    account does not play. Measured 2026-11-18: of 27 entries across three
    leagues, 26 were frozen for the week -- the eight bot units run
    `explore --register`, which never touches a league at all, and the one
    account that does run `cycle` can only ever move its Standard entry.
    So an entry was whatever generated it, for five days.

    WHY IT IS AFFORDABLE, which was not obvious. optimise()'s expensive unit,
    sweep_and_confirm, was measured at ~982s against the pure arena's 108
    opponents. A league field is EIGHT. The cost is linear in opponents, so
    the same pass costs roughly a seventieth of a vCPU-hour here, and a
    search that cannot fit one pass into an hourly arena cycle fits several
    against a league. The 2h20m Pauper bootstrap was expensive for a
    different reason -- it screened 276 CANDIDATES -- and is the wrong tool
    from here on.

    WHAT IT DELIBERATELY DOES NOT DO:

      * It never enters a league and never creates a deck. It improves an
        entry that exists. See league.submittable().
      * It never touches an entry another loop writes. See CYCLE_OWNED: two
        loops editing one entry is not a race to be won, it is an entry that
        cannot be improved by either.
      * It does not checkpoint. bootstrap does, because it replaces a whole
        deck with a generated one and PUT keeps no history; this accepts ONE
        change at a time, already reported in the log, and the accounts are
        at or near their deck limits -- a checkpoint here would evict the
        arena agent's own checkpoints to insure a single confirmed swap.
      * It does not persist a candidate it cannot submit. That is why
        league.submittable() runs BEFORE the search rather than after: an
        improvement found outside the day's submission window is an
        improvement thrown away.

    THE HONEST LIMIT. The field is our own entries, so this is partly
    self-play: it measures "better than my siblings", not "better in the
    league". Once the house bots and real players are in, the field should
    come from the day's standings instead -- `--field-file` takes an
    externally built one for exactly that.
    """
    t0 = time.time()
    hard = t0 + args.max_seconds
    accounts = _refine_accounts(args.env)
    if not accounts:
        raise SystemExit("league-refine: no usable --env file")
    print(f"league-refine: {len(accounts)} account(s), "
          f"{args.budget}s per entry, {args.max_seconds}s in all")

    from .moves import is_playable

    cat_list = _load("cards.json")
    catalog = {int(c["id"]): c for c in cat_list}
    info = card_info_map(cat_list)
    h = Harness(VALIDATOR, cat_list, workdir=VAR)
    rng = random.Random(int(t0))

    # Which leagues. Read from the first account and filter, rather than
    # trusting a slug the operator typed: a misspelling would otherwise look
    # like a league nobody is entered in.
    first_who, first_api = accounts[0]
    slugs = [x.slug for x in league.fetch(first_api, log=lambda *_: None)]
    if args.league:
        unknown = [s for s in args.league if s not in slugs]
        if unknown:
            raise SystemExit(f"league-refine: no open league named "
                             f"{', '.join(unknown)} (open: {', '.join(slugs)})")
        slugs = [s for s in slugs if s in args.league]
    if not slugs:
        print("league-refine: no open leagues")
        return 0

    # Whatever --max-seconds cuts, it cuts off the END of both lists. 26
    # refinable entries at --budget 300 is 7800s against a submission window
    # of 7200, so a daily run always loses some entries -- and in a fixed
    # order it would lose the SAME league's and the same accounts' every
    # single day for the whole week. This does not buy more time; it decides
    # that the shortfall moves.
    #
    # Half-hourly rather than daily, because the free-window loop runs several
    # passes in one day and a day-of-year offset would hand them all the same
    # order, which is the fault it is here to avoid.
    if args.rotate:
        k = int(t0 // 1800)
        slugs = slugs[k % len(slugs):] + slugs[:k % len(slugs)]
        accounts = (accounts[k % len(accounts):]
                    + accounts[:k % len(accounts)])
        print(f"league-refine: rotated — {slugs[0]} leads, "
              f"{accounts[0][0]} goes first")

    # EVERY LEAGUE GETS ITS OWN SLICE of --max-seconds, on a fixed schedule
    # of boundaries. One shared deadline left the last league whatever the
    # first two happened not to spend, and on 2026-11-19 that was the whole
    # reason the operator script had to call this once per league with a
    # hand-written share each -- which in turn hard-coded three slugs that
    # change with next week's leagues.
    #
    # Boundaries rather than per-league budgets, so unspent time is still
    # inherited: a league that finishes early hands the next one an earlier
    # start against the same boundary. A league whose own entry overran can
    # eat the next slice, which is why the check below SKIPS a league rather
    # than ending the run -- a third league's slice may be untouched.
    #
    # Equal slices, though the leagues are not equally expensive: the
    # operator script gave pauper 2700s against 1800s each for the others,
    # because pauper's grindy common-only lists draw more and so play longer
    # games. --rotate is what keeps that from always costing the same league.
    share = args.max_seconds / len(slugs)
    submitted = held = failed = skipped = 0
    for i, slug in enumerate(slugs):
        lg_hard = min(hard, t0 + share * (i + 1))
        if time.time() > hard:
            print(f"league-refine: out of time before {slug}")
            break
        if time.time() > lg_hard:
            print(f"league-refine: {slug} skipped, its {share:.0f}s slice is "
                  f"already spent")
            continue
        print(f"\n=== {slug} ===")
        if args.field_file:
            with open(args.field_file) as fh:
                meta = json.load(fh)
            print(f"  field from {args.field_file}: {len(meta['decks'])} deck(s)")
        else:
            meta = league.field_from_entries(accounts, slug)
        if meta is None:
            print(f"  {slug}: no field could be built, skipping")
            continue
        print(f"  field: {len(meta['decks'])} of our own entries — this is "
              f"partly SELF-PLAY, see the docstring")

        for who, api in accounts:
            if time.time() > lg_hard:
                print(f"  {who}: {slug}'s slice is spent, stopping")
                break
            if cycle_owned(who, slug) and not args.ignore_cycle_owned:
                print(f"  {who}: SKIP — abagent.service's hourly cycle owns "
                      f"this entry and rewrites it (see CYCLE_OWNED)")
                skipped += 1
                continue
            rows = [x for x in league.fetch(api, log=lambda *_: None)
                    if x.slug == slug]
            if not rows:
                continue
            lg = rows[0]
            why = league.submittable(lg)
            if why:
                print(f"  {who}: hold — {why}")
                held += 1
                continue
            try:
                row = api.deck(lg.entered_deck_id)
            except ApiError as e:
                print(f"  {who}: cannot read entered deck "
                      f"{lg.entered_deck_id} ({e})")
                failed += 1
                continue
            # Only ever rewrite a deck this agent made FOR a league. The
            # entry names a deck id and nothing stops that being a deck
            # somebody built by hand -- a human who entered their own list and
            # happens to share this box would otherwise have it silently
            # optimised out from under them. league.ensure_deck() creates
            # these with the `[lg] ` prefix, so the prefix is the provenance.
            dname = str(row.get("name") or "")
            if not dname.startswith(league.LEAGUE_PREFIX):
                print(f"  {who}: the entry points at '{dname}', which this "
                      f"agent did not create for a league — refusing to "
                      f"rewrite it")
                failed += 1
                continue
            cards, plan = expand(row), dict(row.get("battle_plan") or {})
            if len(cards) != 100:
                print(f"  {who}: entered deck has {len(cards)} cards, skipping")
                failed += 1
                continue
            # Only legal cards may be proposed. Without this the swap pass
            # would spend its budget measuring cards the league forbids and
            # then have the result refused by decide()'s gate 4.
            pool = league.legal_pool(catalog, lg)
            # Report the PLAYABLE size, which is the number a human can check
            # against the league's stated pool. The raw pool also carries
            # supplements and tokens the generator needs for lookups, and
            # printing that total read as a pool four times too large -- it
            # sent me hunting a leak in the expansion filter that was not
            # there (570 raw vs 182 playable vs the 179 filed cards + 3
            # basics the server's own pool is).
            playable = sum(1 for c in pool.values() if is_playable(c))
            opps = opponents_from_meta(meta,
                                       exclude_deck_ids={lg.entered_deck_id})
            if not opps:
                print(f"  {who}: a field of one is itself, skipping")
                held += 1
                continue
            # MEASURED, 10 confirmed changes over three passes: 7 were
            # play ORDER and 3 were card swaps, and the four largest were all
            # order. The generator picks the order from a template and never
            # measures it, so that is the surface with the slack -- not the
            # card list, which is what I assumed first and was wrong about.
            budget = min(args.budget, max(0.0, lg_hard - time.time()))
            print(f"  {who}: deck {lg.entered_deck_id}, {len(set(cards))} "
                  f"distinct, {len(opps)} opponents, pool {playable} "
                  f"playable, "
                  f"{budget:.0f}s")
            new_cards, new_plan, changes = optimise(
                h, cards, opps, meta["decks"], pool, plan, card_info=info,
                sweep_seeds=args.sweep_seeds, confirm_seeds=args.confirm_seeds,
                validate_seeds=args.validate_seeds, min_t=args.min_t,
                min_gain=args.min_gain, rounds=args.rounds, first=args.first,
                order_samples=args.order_samples,
                swap_samples=args.swap_samples,
                rng=rng, deadline=time.time() + budget,
                log=lambda m: print(f"    {m}"))
            if not changes:
                print(f"  {who}: nothing confirmed")
                held += 1
                continue
            for c in changes:
                print(f"  {who}: CONFIRMED {c}")
            d = league.decide(lg, new_cards, catalog, lg.entered_deck_id,
                              league_deck=(cards, plan), working_plan=new_plan)
            if not args.apply:
                print(f"  {who}: DRY RUN, would {d.act} — {d.reason}")
                continue
            if league.execute(api, lg, d, lg.entered_deck_id,
                              new_cards, new_plan,
                              log=lambda m: print(f"  {who}: {m}")):
                submitted += 1
                # The field has moved: this account's entry is now a different
                # deck, and the next account must answer the field as it
                # stands. Rebuilding is nine deck reads and it is the whole
                # reason two accounts stopped installing the same hundred
                # cards. Skipped when the operator supplied a fixed field.
                if not args.field_file:
                    meta = league.field_from_entries(
                        accounts, slug, log=lambda *_: None) or meta
            else:
                held += 1 if d.act == "hold" else 0
                failed += 1 if d.act != "hold" else 0

    print(f"\nleague-refine: {submitted} submitted, {held} held, "
          f"{skipped} owned elsewhere, {failed} failed, "
          f"{time.time() - t0:.0f}s")
    return 0


def cmd_clone(args, api: Api) -> int:
    """Copy a deck into a new one for the agent to own.

    The agent gets its own deck rather than editing an existing one: a human's
    deck is not ours to overwrite, and keeping the original intact means
    re-registering it is the whole rollback.
    """
    src = api.deck(args.source)
    new = api.create_deck(args.name)
    deck_id = int(new["deck"]["id"] if "deck" in new else new["id"])
    cards = [{"card_id": int(c["card_id"]), "quantity": int(c["quantity"])}
             for c in src["cards"]]
    api.update_deck(deck_id, cards=cards, battle_plan=src.get("battle_plan") or {})
    total = sum(c["quantity"] for c in cards)
    print(f"created deck {deck_id} '{args.name}' from {args.source}: "
          f"{total} cards, {len(cards)} distinct")
    print(f"point the agent at it:  --deck-id {deck_id}")
    return 0


def maintain_second(args, api: Api, h, cards, plan, opps,
                    repick: bool | None = None, log=print) -> None:
    """Keep the pass alive and the second slot holding the right deck.

    Three things, cheapest first, because this runs every cycle:
      - renew the pass only when the remembered expiry is close (there is no
        endpoint to ask, and asking by buying costs 177 AG a time)
      - re-assert the standing second deck, which is idempotent and the only
        way to notice a slot that silently emptied
      - re-pick the complement, but only on the slow path

    The re-pick is slow-path on purpose. What the pass pays is E[max(primary,
    second)], and the right complement is the one that stumbles in DIFFERENT
    cohorts, not the strongest one -- a correlation of 0.88 turned a 63.7-win
    deck into +0.3 while a 62.0-win deck at 0.16 was worth +0.8. That ranking
    only changes when the metagame does, so checking it every ten minutes
    would burn the budget to re-learn the same answer.
    """
    if not args.second_deck_id:
        return
    state = _load_or("second.json")
    exp = second.ensure_pass(api, state.get("pass_expiry"),
                             min_days=args.pass_min_days, log=log)
    if exp != state.get("pass_expiry"):
        state["pass_expiry"] = exp
    second.assert_second(api, args.arena_type_id, args.second_deck_id, log=log)

    # DANGER, and the reason this is off by default.
    #
    # There is exactly ONE rental slot per account, and on ReviewAccount the
    # work is split: cycle asserts the slot and keeps the Double Entry Pass
    # alive (above), while abagent-discover.service writes that same deck's
    # CONTENTS with whatever it has discovered. Those two jobs are
    # complementary only while this branch stays shut. Turning it on makes
    # cycle overwrite the discoverer's deck every ten minutes, and the
    # symptom would be a discovery that silently reverts rather than an error.
    #
    # If the complement is ever wanted back, stop abagent-discover first.
    if args.repick_complement if repick is None else repick:
        store = _load_or(f"history_{args.arena}.json")
        recs = history.deck_records(store, min_appearances=3, window=24)[:6]
        cands = []
        for r in recs:
            if r.deck_id in (args.deck_id, args.second_deck_id):
                continue
            try:
                pub = api.public_deck(r.deck_id)
            except ApiError:
                continue
            ids = pub.get("card_ids") or []
            if not ids:
                for c in pub.get("cards") or []:
                    ids.extend([int(c["card_id"])] * int(c["quantity"]))
            if len(ids) >= 90:
                cands.append((r.name, ids, pub.get("battle_plan") or {}))
        if cands:
            log("second: re-picking the complement by E[max], not by strength")
            best = second.pick_complement(
                h, cards, plan, cands, opps,
                [args.rng_base + i for i in range(args.complement_seeds)], log=log)
            if best:
                name, bcards, bplan, em, gain = best
                counts: dict[int, int] = {}
                for cid in bcards:
                    counts[cid] = counts.get(cid, 0) + 1
                api.update_deck(args.second_deck_id,
                                cards=[{"card_id": c, "quantity": q}
                                       for c, q in sorted(counts.items())],
                                battle_plan=bplan)
                log(f"second: slot now holds {name} (E[max] {em:.1f}, {gain:+.1f})")
                state["complement"] = name
    _save("second.json", state)


def cmd_cycle(args, api: Api) -> int:
    """One unattended pass: refresh, climb within a budget, register if better.

    Timed to land between cohorts. Standard closes at :04:58 and finalizes
    ~43s later, so firing at :06 gets a freshly finalized field and leaves
    ~9 minutes before the next close.
    """
    t0 = time.time()
    t0_seed = int(t0) % 1_000_000
    try:
        cmd_fetch(args, api)
    except ApiError as e:
        return tolerate_outage(args, e)
    clear_outage()
    h, deck, mine, opps, info = _setup(args, api)
    start = dict(deck.get("battle_plan") or {})

    # Budget against the cohort we are actually trying to enter, not a fixed
    # number. Overshooting means registering after the close, which does not
    # error -- it silently enters the NEXT cohort instead, so the agent loses
    # a window and the log looks entirely normal.
    catalog = {int(c["id"]): c for c in _load("cards.json")}
    meta_decks = _load(f"meta_{args.arena}.json")["decks"]

    # LEAGUES FIRST, and outside the search budget. It is a handful of API
    # calls and no simulation, so it costs nothing worth measuring -- and it
    # must not be starved by a search that overshoots its deadline, which is
    # the normal case and the whole reason --first exists. The list it submits
    # is the deck as earlier cycles left it, which is the best MEASURED list
    # there is; today's search has not run yet and may confirm nothing.
    #
    # Wrapped, because a league is a side quest: a 500 from that route must
    # not cost the cycle its search.
    if not args.no_leagues:
        try:
            _league_pass(api, catalog, mine, start, apply=True)
        except Exception as e:
            print(f"league: step failed, continuing with the cycle ({e})")

    # Registration is now standing (POST /cohort/register with an arena writes
    # user_arena_decks), so missing a close no longer costs an entry -- the
    # deck is in every future cohort regardless. Landing an edit before the
    # close only decides whether it takes effect this cohort or the next one,
    # which makes the margin a preference rather than a correctness rule.
    budget = args.budget
    live = api.open_cohort_for(args.arena)
    if live:
        room = int(live["seconds_remaining"]) - args.margin
        if room < budget:
            print(f"cycle: {live['seconds_remaining']}s to close, trimming "
                  f"search budget {budget}s -> {max(room, 0)}s")
            budget = max(room, 0)
    if budget < args.min_budget:
        print(f"cycle: {budget}s is below the {args.min_budget}s floor — "
              f"a search this short cannot finish a single validation, "
              f"skipping rather than burning the box for nothing")
        return 0

    deadline = t0 + budget
    # A ceiling for the WHOLE cycle, not just the search. The search deadline
    # governs optimise/climb only, and everything after it -- counter round,
    # history fetch, re-base, complement re-pick -- is unbounded. Each is a
    # full-field evaluation costing 1-3 minutes, and raising min_gain to 0.4
    # made stalling the normal outcome, so what was designed as a rare
    # escalation now runs almost every cycle. Measured effect: a 260s search
    # inside a 7m33s-to-9m18s cycle, overrunning the 10-minute timer, which
    # then silently skips firings because systemd will not schedule a service
    # that is still active.
    hard = t0 + args.cycle_max
    # Every stall escalation is guarded by "now + stage_reserve < hard", so a
    # stage can only ever be entered before (cycle_max - stage_reserve)
    # seconds have elapsed -- while the search itself is allowed to run until
    # `budget`. If budget is not comfortably under that, the search finishes
    # too late to enter ANY escalation and the whole ladder is dead code.
    #
    # That is not hypothetical. With budget=260, cycle_max=420 and
    # stage_reserve=200 the window closed at 220s and the shortest cycle ever
    # observed was 260s: counter_round started ZERO times in 7 days across 504
    # cycles, and so did the re-base and the complement re-pick. The defaults
    # had the same defect (budget 420, cycle_max 420). Arithmetic that
    # silently disables three stages deserves to say so out loud.
    if args.budget + args.stage_reserve >= args.cycle_max:
        print(f"cycle: WARNING budget={args.budget} + stage_reserve="
              f"{args.stage_reserve} >= cycle_max={args.cycle_max} — no stall "
              f"escalation (deepen, counter round, re-base) can ever be "
              f"entered. Raise --cycle-max to at least "
              f"{args.budget + args.stage_reserve + 60}.")
    rng = random.Random(int(t0))

    # Play order and card list FIRST. The scalar surface is close to
    # exhausted -- the last full run confirmed 2 of 8 challengers and the
    # final sweep found nothing -- while an unbiased validation costs ~125s,
    # so leading with scalar sweeps would spend the whole budget confirming
    # nothing and hit the deadline before a single swap was tried.
    #
    # WHICH of optimise()'s two passes leads is now a choice, because only one
    # of them fits. sweep_and_confirm is a single uninterruptible unit costing
    # ~982s on this deck against --budget 260, so the deadline between the
    # passes is always long past when the first returns, and the second pass is
    # a pass that never runs. MEASURED over the five days to 2026-11-18 on
    # subgames-nyc1: "deadline reached after order" 100 times, the swap pass
    # reached once, zero swaps confirmed -- and the order pass it was yielding
    # to confirmed exactly ONE change in those same 100 rounds. That is not a
    # starved pass, it is an unmeasured one, which is the stronger reason to
    # spend on it: order has a hundred observations and the card list has
    # none.
    #
    # Alternating by the HOUR rather than by a stored counter is deliberate:
    # the timer is hourly, so consecutive cycles alternate, and a skipped or
    # doubled cycle shifts the phase without corrupting anything. There is no
    # file to go stale and nothing to reconcile after a restart.
    if args.first == "alternate":
        first = "swap" if (int(t0) // 3600) % 2 else "order"
    else:
        first = args.first
    print(f"cycle: {first} pass leads this round"
          + (" (alternating hourly)" if args.first == "alternate" else
             f" (--first {args.first})"))
    cards, plan, swaps = optimise(h, mine, opps, meta_decks, catalog, start,
                                  card_info=info, sweep_seeds=args.sweep_seeds,
                                  confirm_seeds=args.confirm_seeds,
                                  min_t=args.min_t, confirm_top=args.confirm_top,
                                  validate_seeds=args.validate_seeds,
                                  min_gain=args.min_gain, first=first,
                                  rounds=args.rounds, rng=rng, deadline=deadline)
    if args.tournaments:
        enter_tournaments(api, args.deck_id)
    maintain_second(args, api, h, mine, start, opps, repick=False)

    confirmed = list(swaps)

    # Then the standing instructions -- they can shift once the card list
    # moves under them.
    #
    # This used to pass `deadline`, the SAME object optimise() was given, and
    # optimise() runs first. That is not a share of the budget, it is the
    # leftovers, and measured over 25h on subgames-nyc1 there were never any:
    # optimise stopped at 342-630s against a 260s budget (it checks the clock
    # between rounds, and one unbiased validation costs ~125s, so overshoot is
    # structural, not a bug), and climb logged "no budget left, skipping" on
    # **24 of 24 cycles**. The plan went untouched for the entire window while
    # the unit spent 10.9% of the box's single core.
    #
    # So give climb an allowance measured from when it actually starts, which
    # is how deepen() below is already bounded. optimise()'s overshoot can
    # then delay climb but not cancel it.
    climb_deadline = min(hard, time.time() + args.climb_budget)
    climb_room = climb_deadline - time.time()
    if climb_room < args.climb_min:
        # A bare entry check is not enough. climb()'s own comment records that
        # "a 4-second budget still bought 86 seconds of scoring before the
        # first deadline check inside the sweep loop" -- the baseline is a full
        # evaluation and is paid before any clock is consulted. Handing it 30s
        # does not buy 30s of work, it buys a 90s baseline whose result is then
        # thrown away. Refuse out loud instead.
        print(f"climb: {climb_room:.0f}s to the cycle ceiling is under the "
              f"{args.climb_min}s floor — skipping rather than paying for a "
              f"baseline it has no time to act on")
        score, hist = None, []
    else:
        plan, score, hist = climb(h, cards, opps, plan, card_info=info,
                                  sweep_seeds=args.sweep_seeds,
                                  confirm_seeds=args.confirm_seeds,
                                  max_sweeps=args.sweeps, min_t=args.min_t,
                                  confirm_top=args.confirm_top,
                                  validate_seeds=args.validate_seeds,
                                  min_gain=args.min_gain,
                                  rng=rng, deadline=climb_deadline)
    confirmed += [f"{s.field}={s.after!r} {s.gain:+.1f}W" for s in hist if s.confirmed]

    # Entering a stage is not the same as finishing it: the counter round ends
    # in a 161-seed full-field validation that alone runs ~2.5 minutes, so it
    # needs room to COMPLETE, not merely to start. Checking only "is there time
    # left" is how a ceiling gets overshot by the length of its last stage.
    # Stalled, and the first thing to try is a STAIRCASE.
    #
    # optimise() above accepts a swap only when that one swap clears min_gain
    # and min_t, so a deck near a local optimum -- which rarely has a single
    # +0.4W move left, but often has several +0.1W ones -- reports "nothing
    # confirmed" forever. Golden Hive did exactly that for 458 of its last 502
    # searches while sitting unchanged for a week. deepen() walks several
    # cheap steps and then charges the WHOLE walk the ordinary gate on unseen
    # seeds, so the bar is unchanged and only the step size is.
    if (not confirmed and args.deepen_gens > 0
            and time.time() + args.stage_reserve < hard):
        stride = max(1, len(opps) // max(1, args.deepen_screen))
        dscreen = opps[::stride][:args.deepen_screen]
        got = deepen(h, cards, plan, opps, catalog, rng, screen=dscreen,
                     gens=args.deepen_gens, mutations=args.deepen_mutations,
                     screen_seeds=args.sweep_seeds,
                     validate_seeds=args.validate_seeds,
                     min_t=args.min_t, min_gain=args.min_gain,
                     deadline=min(hard - args.stage_reserve,
                                  time.time() + args.deepen_budget))
        if got:
            cards, plan, gain, t = got
            countsd: dict[int, int] = {}
            for cid in cards:
                countsd[cid] = countsd.get(cid, 0) + 1
            api.update_deck(args.deck_id,
                            cards=[{"card_id": c, "quantity": q}
                                   for c, q in sorted(countsd.items())],
                            battle_plan=plan)
            print(f"cycle: deepen accepted {gain:+.1f}W t={t:.1f}")
            register_when_targetable(api, args.arena, args.deck_id,
                                     wait_limit=args.register_wait)
            return 0

    # Why the escalation did or did not run, every time. The gates below are
    # two independent clocks, and when one of them shuts the stage is simply
    # not entered -- silently. counter_round started ZERO times in 504 cycles
    # and nothing in the log said so; it had to be inferred from a zero count
    # a week later. A skipped stage should announce itself.
    if not confirmed:
        el = time.time() - t0
        by_hard = el + args.stage_reserve >= args.cycle_max
        by_grace = time.time() >= deadline + args.rebase_grace
        if by_hard or by_grace:
            why = []
            if by_hard:
                why.append(f"cycle_max ({el:.0f}s + reserve {args.stage_reserve}"
                           f" >= {args.cycle_max})")
            if by_grace:
                why.append(f"rebase_grace ({el:.0f}s >= budget {args.budget}"
                           f" + grace {args.rebase_grace})")
            print(f"cycle: stalled, but the escalations are out of time — "
                  f"blocked by {' and '.join(why)}")

    if (not confirmed and time.time() + args.stage_reserve < hard
            and time.time() < deadline + args.rebase_grace):
        # Stalled. Before changing basin, try the cheaper thing: attack the
        # few matchups that still cost anything. Once most of the field is a
        # clean sweep, a fix worth a whole matchup is worth well under a win
        # overall, and the full-field search cannot see it through the
        # dilution. The counter round screens against those decks alone.
        got = counter_round(h, cards, plan, opps, catalog, rng,
                            validate_seeds=args.validate_seeds,
                            min_t=args.min_t, min_gain=args.min_gain,
                            focus_k=args.focus)
        if got:
            cards, plan, gain, t = got
            counts2: dict[int, int] = {}
            for cid in cards:
                counts2[cid] = counts2.get(cid, 0) + 1
            api.update_deck(args.deck_id,
                            cards=[{"card_id": c, "quantity": q}
                                   for c, q in sorted(counts2.items())],
                            battle_plan=plan)
            print(f"cycle: counter-tech accepted {gain:+.1f}W t={t:.1f}")
            register_when_targetable(api, args.arena, args.deck_id,
                                     wait_limit=args.register_wait)
            return 0

    if not confirmed:
        # Still stuck: consider a different basin. Incremental swaps cannot
        # cross a valley, and the goal is rank 1, not a local optimum.
        # Stalled: the complement is worth re-ranking now, before the more
        # expensive re-base. A shifted metagame changes which deck stumbles
        # in different cohorts from ours, which is the whole basis of the pick.
        # The expensive stall stages are rate-limited as well as time-boxed.
        # They answer questions that change with the metagame, not with the
        # cohort, so asking every ten minutes re-learns the same answer at
        # full price.
        slow = _load_or("slowpath.json")
        due = time.time() - float(slow.get("last") or 0) > args.slow_every
        # Honour the flag rather than forcing it. When the second slot is a
        # DISCOVERY slot, re-picking a complement into it would overwrite
        # whatever archetype is being measured -- the two uses of the slot are
        # mutually exclusive and the cycle must not assume the competing one.
        if due and args.second_deck_id and time.time() + args.stage_reserve < hard:
            maintain_second(args, api, h, cards, plan, opps,
                            repick=args.repick_complement)
        if due:
            slow["last"] = time.time()
            _save("slowpath.json", slow)
        if (args.rebase and due and time.time() + args.stage_reserve < hard
                and time.time() < deadline + args.rebase_grace):
            try:
                store = history.fetch(api, args.arena, args.history_cohorts,
                                      _load_or("history_%s.json" % args.arena),
                                      keep=args.history_keep)
                _save(f"history_{args.arena}.json", store)
            except Exception as e:
                print(f"cycle: history unavailable ({e.__class__.__name__})")
                store = {}
            own_ids = {int(i) for i in (args.deck_id, args.second_deck_id) if i}
            cand = best_rebase(h, api, cards, plan, store, opps,
                               [t0_seed + i for i in range(args.rebase_seeds)],
                               catalog=catalog, meta_decks=meta_decks,
                               own_ids=own_ids,
                               top_n=args.rebase_top) if store else None
            if cand and cand[1] >= args.rebase_min:
                from . import novelty
                d, gain = cand
                # The guard belongs at the WRITE, not only at the proposal.
                # derive_from already holds the list under MAX_OVERLAP, and
                # this check is still worth its two lines: the defect it exists
                # for was a write that nothing checked at all, and the next
                # person to add a path into update_deck will find the rule
                # enforced here rather than documented elsewhere.
                if (not novelty.is_novel(d["cards"], meta_decks, own_ids)
                        or d["shared"] > novelty.MAX_OVERLAP):
                    print(f"cycle: refusing to write a list sharing "
                          f"{d['shared']}/100 with '{d['deck_name'][:22]}' "
                          f"and {novelty.describe(d['cards'], meta_decks, own_ids)}")
                    return 0
                checkpoint(api, cards, plan,
                           f"{time.strftime('%m-%d %H:%M')} pre-rebase")
                counts: dict[int, int] = {}
                for cid in d["cards"]:
                    counts[cid] = counts.get(cid, 0) + 1
                api.update_deck(args.deck_id,
                                cards=[{"card_id": c, "quantity": q}
                                       for c, q in sorted(counts.items())],
                                battle_plan=d.get("battle_plan") or {})
                print(f"cycle: search stalled — built a new list on rank "
                      f"{d['rank']} '{d['deck_name'][:28]}'s core, sharing "
                      f"{d['shared']}/100 with it ({gain:+.1f}W)")
                register_when_targetable(api, args.arena, args.deck_id,
                                         wait_limit=args.register_wait)
                return 0
            print(f"cycle: search stalled and no list built on a field deck "
                  f"beats ours by {args.rebase_min}W — holding")
            return 0
        print(f"cycle: no confirmed improvement in {time.time() - t0:.0f}s, "
              f"leaving deck {args.deck_id} as-is")
        return 0

    deck_cards = None
    if cards != mine:
        counts: dict[int, int] = {}
        for cid in cards:
            counts[cid] = counts.get(cid, 0) + 1
        deck_cards = [{"card_id": c, "quantity": q} for c, q in sorted(counts.items())]
    api.update_deck(args.deck_id, cards=deck_cards, battle_plan=plan)
    _save(f"plan_{args.deck_id}.json", plan)
    print(f"cycle: applied {len(confirmed)} change(s) to deck {args.deck_id} "
          f"— {describe(plan)}")
    # climb returns no score when it skipped. That used to be the NORMAL
    # outcome -- it shared one deadline with the joint search, which ran first
    # and spent all of it, 24 cycles out of 24 -- and this comment used to say
    # so, which is how a defect gets read as a design. climb now has its own
    # --climb-budget, so no score here means the cycle ceiling was genuinely
    # close, and that is worth noticing rather than expecting.
    if score is not None:
        print(f"cycle: projected {score}")

    try:
        ok = register_when_targetable(api, args.arena, args.deck_id,
                                      wait_limit=args.register_wait)
    except ApiError as e:
        # The plan is already saved on the deck, so a failed registration
        # costs this window, not the work.
        print(f"cycle: registration refused ({e}) — plan is saved, "
              f"next cycle will try again")
        return 0
    if not ok:
        print("cycle: plan saved but not registered this window")
    return 0



def plan_round(h, api, args, state, focus, slot_id, catalog, screen, install,
               log=print) -> bool:
    """Tune ONE battle-plan field per cycle, rotating through the surface.

    The explorers never touched the plan. Six of eight agent decks carried a
    byte-identical hardcoded default -- card_order / energy_hold 0 /
    least_armor -- while the two decks the competitor tunes ran ten fields.
    Measured on one of them, a single field was worth +2.78 wins (t=6.44) and
    two together +3.84 (t=6.97), validated on a fresh 161-cohort block.

    One field a cycle, because the whole surface is ~31 variants and that is
    ~650s of a single shared core. One field is ~45s.

    Screen, then confirm on seeds nothing was selected on. Taking the best of
    a dozen variants and reporting its screen number is the winner's curse,
    which this project has already paid for once: a swap that "confirmed" at
    +3.8W was worth +1.48W.
    """
    import random as _random
    from . import plans
    from .search import MIN_GAIN, paired_t

    cards = focus.get("cards") or []
    plan = dict(focus.get("plan") or {})
    if not cards:
        return False

    fields = [f for f, _v in plans.SCALAR_FIELDS]
    fields.append("card_order")                      # the order itself
    # Walk on to the next LIVE field rather than spending the cycle on a dead
    # one. A dead field used to `return False`, and the caller returns 0
    # whatever plan_round says, so the whole odd tick measured nothing: pike
    # lost its 01:33 round to energy_hold_scope (dead while energy_hold is 0,
    # which the round before had just confirmed was best) and flint two of its
    # last three. The index still advances one per field CONSIDERED, so the
    # sweep order and its coverage are unchanged -- only the waiting goes.
    i = int(state.get("plan_field_idx") or 0) % len(fields)
    field, skipped = None, []
    for _ in range(len(fields)):
        here = fields[i]
        i = (i + 1) % len(fields)
        # card_order has no liveness gate; every scalar field does.
        if here == "card_order" or plans.is_live_field(plan, here, cards,
                                                       catalog):
            field = here
            break
        skipped.append(here)
    state["plan_field_idx"] = i
    if skipped:
        log(f"plan: skipped {len(skipped)} dead field(s) "
            f"({', '.join(skipped)})")
    if field is None:
        log("plan: every field is dead given the rest of the plan")
        return False

    rng = _random.Random(int(time.time()))
    if field == "card_order":
        cands = plans.promote_moves(plan, n=6, rng=rng)
        cands += [plans.shuffle_card_order(plan, rng, swaps=2) for _ in range(3)]
    else:
        values = dict(plans.SCALAR_FIELDS)[field]
        cands = plans.neighbors(plan, field, values, cards, catalog)
    if not cands:
        return False

    block = [args.rng_base + 700_000 + k for k in range(args.plan_seeds)]
    batch = [("base", cards, plan)]
    batch += [(f"v{k}", cards, p) for k, p in enumerate(cands)]
    sc = h.evaluate(batch, screen, block)
    mark_refined(state)
    base_w = sc["base"].wins
    best_k, best_w = None, base_w
    for k in range(len(cands)):
        if sc[f"v{k}"].wins > best_w:
            best_k, best_w = k, sc[f"v{k}"].wins
    if best_k is None:
        log(f"plan: {field} -- nothing beat the current plan on the screen")
        return False

    # Confirm on a block nothing was selected on.
    conf = [args.rng_base + 800_000 + k for k in range(args.plan_confirm_seeds)]
    cand = cands[best_k]
    cs = h.evaluate([("base", cards, plan), ("cand", cards, cand)], screen, conf)
    gain, t = paired_t(cs["cand"], cs["base"])
    if not (gain >= MIN_GAIN and t >= 2.0):
        log(f"plan: {field} -> {plans.describe(cand)[:40]} screened "
            f"{best_w - base_w:+.1f} but confirmed {gain:+.2f} (t={t:+.2f}); keeping")
        return False

    focus["plan"] = cand
    # Remembered beyond this deck: these fields were validated on unselected
    # seeds and are the best prior the next rotation has.
    state["best_plan"] = {k: v for k, v in cand.items()
                          if k in plans.PORTABLE_FIELDS}
    install(slot_id, focus.get("name") or "deck", cards, cand)
    log(f"plan: {field} -> {plans.describe(cand)[:48]}  {gain:+.2f} wins, t={t:+.2f}")
    return True


def cmd_tournaments(args, api: Api) -> int:
    """Enter this agent's deck into every daily tournament it is legal for.

    Tournaments are the one arena family where registration is NOT standing:

        $standing = empty($arena['is_tournament']);      api/v1/index.php

    A tournament registration writes cohort_deck_entries for the open cohort
    and nothing durable, so one call buys one event and this has to run again
    for the next one. Each tournament has a 24h presubmission window, so there
    is always exactly one open cohort, and re-entering the same deck only moves
    registered_at. That makes a plain repeating timer the whole mechanism --
    no state, nothing to reconcile.

    Entry is free: no autogold is spent in POST /cohort/register or in
    api/cohort.php's own path. These accounts hold 0 AG and could not pay one.
    """
    from . import arenas

    catalog = {int(c["id"]): c for c in _load("cards.json")}
    deck = api.deck(args.deck_id)
    cards = expand(deck)
    name = deck.get("name") or f"deck {args.deck_id}"
    print(f"tournaments: '{name}' (deck {args.deck_id}, {len(cards)} cards)")

    entered, skipped, refused = 0, 0, 0
    for slug in arenas.TOURNAMENTS:
        if not arenas.deck_fits(cards, catalog, slug):
            allow = ",".join(sorted(arenas.tournament_rarities(slug) or []))
            print(f"  skip  {slug} — deck is not {allow}")
            skipped += 1
            continue
        if not args.apply:
            print(f"  would enter {slug}")
            continue
        try:
            r = api.register(args.deck_id, arena=slug)
            when = r.get("closes_at") or "?"
            print(f"  enter {slug} — cohort {r.get('cohort_id')} closes {when}")
            entered += 1
        except ApiError as e:
            # A 400 here is the site's deck_meets_rules disagreeing with our
            # declaration, which is information worth reading, not noise.
            print(f"  REFUSED {slug} — {e}")
            refused += 1
    for slug, why in arenas.TOURNAMENTS_SKIPPED.items():
        print(f"  skip  {slug} — {why}")
    if not args.apply:
        print("tournaments: DRY RUN (pass --apply)")
        return 0
    print(f"tournaments: entered {entered}, skipped {skipped}, refused {refused}")
    return 1 if refused else 0


def cmd_bootstrap(args, api: Api) -> int:
    """Install the best legal deck this arena allows, once, as a starting point.

    An arena agent cannot start from what the provisioner gave it. The seeded
    deck is a clone of a Standard list, which in Pauper or Journeyman is
    illegal -- and abagent now withholds the arena registration while the
    installed deck is illegal, so without this the agent would sit forever
    refusing to enter a cohort. Explore's own rotation cannot do the job
    either: it compares candidates against the incumbent, and the incumbent
    would be a deck that cannot legally play.

    So: build from every legal seed, screen them against the real field, and
    install the winner. One shot, then the agent takes over.
    """
    import collections
    from . import arenas
    from .archetype import (build, ensure_tutor_targets, name_for,
                            prune_dead_clauses)
    from .moves import is_playable

    cat_list = _load("cards.json")
    catalog = {int(c["id"]): c for c in cat_list}
    # Keep the unfiltered map for the legality assertions below. Checking
    # against the FILTERED catalogue would be vacuous: a disallowed card is
    # absent from it, illegal_cards() treats an absent card as unknown rather
    # than illegal, and the check would then pass for every deck forever.
    full_catalog = catalog

    # LEAGUE MODE. A league is not an arena: its rules come from the server
    # (format_rules plus an expansion list) rather than from ARENA_RARITIES,
    # and the deck goes to the league's own deck instead of the live arena
    # slot. Everything between here and the install is unchanged, which is the
    # point of filtering the catalogue rather than teaching each generator.
    #
    # --arena still chooses the FIELD to screen against, and that choice is
    # the operator's because no league has a field of its own yet. For a
    # pauper league `--arena pauper` screens against real pauper decks and is
    # representative. For an expansion league nothing is representative: the
    # opponents there will be restricted to the same pool and today there are
    # none, so the arena field measures general strength and not the matchup.
    # Said out loud below rather than hidden in a number.
    lg = None
    if args.league:
        found = [x for x in league.fetch(api) if x.slug == args.league]
        if not found:
            raise SystemExit(f"bootstrap: no league '{args.league}' is open")
        lg = found[0]
        if lg.unmapped_expansions:
            raise SystemExit(f"bootstrap: {lg.slug} allows "
                             f"{', '.join(lg.unmapped_expansions)}, which is "
                             f"not mapped to a card tag — see "
                             f"league.EXPANSION_NAME_TO_SLUG")
    elif args.arena in arenas.NOT_BUILDABLE:
        raise SystemExit(f"bootstrap: '{args.arena}' decks are not freely built")

    # The field to screen against. --field-file overrides the arena's meta,
    # which is how a league gets screened against ITS OWN opponents instead of
    # a proxy: in a restricted league every opponent draws from the same pool,
    # so "beats the Standard field" is not the question being asked. The file
    # is meta-shaped -- {"decks": [{cards, battle_plan, deck_name, deck_id}]}
    # -- because that is all opponents_from_meta() reads.
    if args.field_file:
        with open(args.field_file) as fh:
            meta = json.load(fh)
        print(f"bootstrap: field from {args.field_file}, "
              f"{len(meta['decks'])} deck(s)")
    else:
        meta = _load(f"meta_{args.arena}.json")
    if lg is None:
        arenas.check_against_field(meta["decks"], catalog, args.arena)
        catalog = arenas.legal_catalog(catalog, args.arena)
        bad_of = lambda cs: arenas.illegal_cards(cs, full_catalog, args.arena)
    else:
        catalog = league.legal_pool(catalog, lg)
        bad_of = lambda cs: league.deck_blockers(cs, full_catalog, lg)
        print(f"bootstrap: league {lg.slug} — rarities="
              f"{','.join(sorted(lg.rarities)) if lg.rarities else 'any'}, "
              f"expansions={','.join(sorted(lg.expansions)) or 'any'}; "
              f"screening against the {args.arena} field, which is a "
              f"STRENGTH proxy and not this league's matchups")
    seeds = sorted(i for i, c in catalog.items() if is_playable(c)
                   and (c.get("rules_text") or "").strip())
    # Honour the same seed partition the agent will run with. Two agents in one
    # arena would otherwise bootstrap to the identical deck -- they screen the
    # same candidates against the same field and pick the same winner -- and
    # start life as twins, which is the exact convergence the partition and the
    # novelty cap exist to prevent.
    if args.seed_mod > 1:
        seeds = [i for i in seeds if i % args.seed_mod == args.seed_rem]
    print(f"bootstrap: {lg.slug if lg else args.arena}, {len(seeds)} legal "
          f"seeds, {len(meta['decks'])} decks in field")

    cands, archs = [], {}
    for sd in seeds:
        a = build(sd, catalog, meta["decks"])
        if not a or len(a.cards) != 100:
            continue
        bad = bad_of(a.cards)
        if bad:
            print(f"  seed {sd}: generator produced illegal cards {bad[:4]}")
            continue
        archs[f"A{sd}"] = a
        cands.append((f"A{sd}", a.cards, a.plan))
    if not cands:
        raise SystemExit("bootstrap: no legal 100-card shell could be built")

    # Never install a generated deck that happens to be somebody else's.
    # The generator mines the field for staples, so convergence is a live
    # possibility rather than a remote one, and a fresh start that lands on a
    # copy is not a fresh start. Done before any simulation: it is pure
    # arithmetic and it removes candidates we would otherwise pay to score.
    from . import novelty
    own_ids = {int(i) for i in (args.deck_id,
                                getattr(args, "second_deck_id", None)) if i}
    # In league mode the deck being replaced is the LEAGUE deck, and with
    # --field-file it is usually IN the field (the field is our own entries).
    # Without this the novelty gate rejects every candidate that resembles the
    # deck we are trying to improve, which is the one deck resemblance is not
    # evidence against.
    if lg is not None:
        want_name = league.deck_name_for(lg)
        try:
            own_ids |= {int(d["id"]) for d in api.decks()
                        if str(d.get("name") or "") == want_name}
        except ApiError as e:
            print(f"bootstrap: could not list decks for the novelty gate ({e})")
    kept = []
    for lab, cs, pl in cands:
        n, who = novelty.nearest(cs, meta["decks"], own_ids)
        if n <= novelty.MAX_OVERLAP:
            kept.append((lab, cs, pl))
    if len(kept) != len(cands):
        print(f"bootstrap: dropped {len(cands) - len(kept)} candidate(s) that "
              f"were copies of a field deck")
    cands = kept
    if not cands:
        raise SystemExit("bootstrap: every candidate was a copy of a field deck")

    h = Harness(VALIDATOR, cat_list, workdir=VAR)
    opps = opponents_from_meta(meta, exclude_deck_ids={args.deck_id})
    block = [args.seed0 + i for i in range(args.seeds)]

    # Measured 2026-11-11 on subgames-nyc1: 14.69s per deck at 7 seeds against
    # 108 opponents, so screening all 982 buildable seeds in one pass costs
    # 241 minutes of a vCPU the league also needs. Two stages cost about a
    # quarter of that AND pick better, because a single pass takes the maximum
    # of 982 measurements whose standard error is ~3.7 wins -- the winner's
    # curse, picking noise as often as merit.
    screen = opps
    final_field, final_seeds = len(opps), args.seeds
    if args.screen_field and args.screen_field < len(opps):
        # By rank, not at random: meta arrives rank-ordered, and a deck that
        # cannot handle the top of the field is not the one we would install.
        screen = opps[:args.screen_field]
        final_field = len(screen)
        print(f"bootstrap: stage one, {len(cands)} decks x {args.seeds} seeds "
              f"x the top {len(screen)} of the field")
    scores = h.evaluate(cands, screen, block)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1].wins)

    if args.shortlist and (len(ranked) > args.shortlist or screen is not opps):
        short = [lab for lab, _ in ranked[:args.shortlist]]
        print(f"bootstrap: stage two, the best {len(short)} against all "
              f"{len(opps)} opponents at {args.confirm_seeds} seeds")
        block2 = [args.seed0 + 1000 + i for i in range(args.confirm_seeds)]
        by_lab = {lab: (lab, cs, pl) for lab, cs, pl in cands}
        scores = h.evaluate([by_lab[lab] for lab in short], opps, block2)
        final_field, final_seeds = len(opps), args.confirm_seeds
        # The pick comes from THIS batch alone. Carrying a stage-one number
        # into the comparison would rank two measurements taken against
        # different fields and seed blocks, which is the mistake
        # keep_over_rotate's docstring exists to record.
        ranked = sorted(scores.items(), key=lambda kv: -kv[1].wins)

    for lab, sc in ranked[:5]:
        a = archs[lab]
        print(f"  {sc.wins:5.1f}W {sc.losses:5.1f}L {sc.draws:5.1f}D  "
              f"{a.seed_name[:30]:30} theme={','.join(a.theme[:3])}")
    best, sc = archs[ranked[0][0]], ranked[0][1]

    cards, plan = prune_dead_clauses(best.cards, best.plan, catalog, log=print)
    cards, plan = ensure_tutor_targets(cards, plan, catalog, log=print)
    taken = {(d.get("deck_name") or "").strip().lower() for d in meta["decks"]}
    name = name_for(best.theme, best.seed_name, cards, taken)
    illegal = bad_of(cards)
    if illegal:
        raise SystemExit(f"bootstrap: refusing, {len(illegal)} illegal card(s)")
    if len(cards) != 100:
        raise SystemExit(f"bootstrap: refusing, {len(cards)} cards after repair")
    # Re-checked AFTER the repairs, not only before the screen.
    # prune_dead_clauses and ensure_tutor_targets both change the card list,
    # so the list that was cleared for novelty is not the list about to be
    # written -- the same gap that let the re-base measure one deck and field
    # another.
    if not novelty.is_novel(cards, meta["decks"], own_ids):
        raise SystemExit(f"bootstrap: refusing, the repaired list "
                         f"{novelty.describe(cards, meta['decks'], own_ids)}")

    # Name the screen this number came from. The first version printed
    # args.seeds and len(opps) unconditionally, so a two-stage run reported
    # its 21-seed full-field result as "82.3W of 108 over 3 seeds" -- the
    # stage-one flags attached to the stage-two measurement. A number
    # labelled with the wrong evidence is worse than an unlabelled one.
    print(f"bootstrap: '{name}' — {sc.wins:.1f}W of {final_field} "
          f"over {final_seeds} seeds")
    print(f"           {best.summary(catalog)}")
    if not args.apply:
        print("bootstrap: DRY RUN, nothing written (pass --apply)")
        return 0
    if lg is not None:
        return _bootstrap_install_league(args, api, lg, cards, plan, name)

    # Snapshot first. This overwrites a live slot in place -- PUT /decks/{id}
    # keeps no history -- and "one shot, then the agent takes over" is also
    # one shot with nothing to go back to if the generated deck plays worse
    # than the measurement promised. The agent's own stall stages checkpoint
    # before they change a thing; the command that replaces the WHOLE deck
    # was the one path that did not.
    try:
        existing = api.deck(args.deck_id)
        prior = [int(c["card_id"]) for c in (existing.get("cards") or [])
                 for _ in range(int(c["quantity"]))]
        if prior:
            checkpoint(api, prior, existing.get("battle_plan") or {},
                       f"{time.strftime('%m-%d %H:%M')} pre-bootstrap")
    except ApiError as e:
        print(f"bootstrap: could not snapshot the current deck ({e}) — "
              f"refusing to overwrite it blind")
        return 1

    counts = collections.Counter(cards)
    api.update_deck(args.deck_id, name=name[:80],
                    cards=[{"card_id": k, "quantity": v}
                           for k, v in sorted(counts.items())],
                    battle_plan=plan)
    print(f"bootstrap: wrote deck {args.deck_id}. The agent registers on its "
          f"next cycle, now that the installed deck is legal.")
    return 0


def _bootstrap_install_league(args, api: Api, lg, cards: list[int],
                              plan: dict, name: str) -> int:
    """Put a generated deck into a league's own deck and submit it.

    Deliberately does NOT rename the deck: league.ensure_deck() finds it by
    the name `[lg] <slug>`, so renaming it to the generated archetype name
    would orphan it and create a second one next run. The name is logged
    instead.
    """
    decks = api.decks()
    live = {x.slug for x in league.fetch(api, log=lambda *_: None)}
    deck_id = league.ensure_deck(api, lg, decks, live)
    if not deck_id:
        return 1
    # Snapshot whatever is in there first, for the same reason the arena path
    # does: PUT /decks/{id} keeps no history. A brand-new league deck is
    # empty, and checkpointing nothing is skipped.
    try:
        existing = api.deck(deck_id)
        prior = [int(c["card_id"]) for c in (existing.get("cards") or [])
                 for _ in range(int(c["quantity"]))]
        if prior:
            checkpoint(api, prior, existing.get("battle_plan") or {},
                       f"{time.strftime('%m-%d %H:%M')} pre-bootstrap {lg.slug}")
    except ApiError as e:
        print(f"bootstrap: could not snapshot league deck {deck_id} ({e}) — "
              f"refusing to overwrite it blind")
        return 1
    d = league.Decision("enter" if not lg.entered else "submit",
                        f"bootstrap '{name}'", deck_id=deck_id)
    return 0 if league.execute(api, lg, d, deck_id, cards, plan) else 1


def keep_over_rotate(cand_w: float, inc_w: float | None,
                     inc_is_copy: bool,
                     best_w: float | None) -> tuple[float | None, str]:
    """Should the live slot keep a deck we already have, or take the candidate?

    All three numbers must come from the SAME screen. Comparing a candidate
    against a stored best_screen compares two measurements taken against
    different meta snapshots and seed blocks, which is the winner's curse --
    the caller screens the held deck alongside the candidates for exactly this
    reason.

    Returns (None, "") to rotate, or (wins, which) naming the deck to keep.
    A tie rotates: equal screens mean the measurement cannot tell them apart,
    and the new deck is the one that has not yet been played against the live
    field.

    An incumbent that is a copy gets no vote. It is a deck we are not allowed
    to keep, so it is not a standard to measure against -- the same rule the
    rotation floor already applies.
    """
    keepable: list[tuple[float, str]] = []
    if inc_w is not None and not inc_is_copy:
        keepable.append((float(inc_w), "incumbent"))
    if best_w is not None:
        keepable.append((float(best_w), "held best"))
    if not keepable:
        return None, ""
    keep_w, which = max(keepable, key=lambda t: t[0])
    return (None, "") if cand_w >= keep_w else (keep_w, which)


def bank_is_live(entry: dict | None, rebank_after_h: float,
                 now: float | None = None) -> tuple[bool, str]:
    """Does a banked "this deck stopped improving" verdict still stand?

    `refine_patience` banks a deck when its climb stops paying, and the hold
    branch below used to read that as permanent: the deck stayed in the slot
    and the agent did nothing afterwards but re-scan. Four agents reached that
    state within a day of the rotation guard shipping -- quill, rook, sable and
    wren all sat at focus=None holding a banked deck, sable with 15 of the 17
    decks it had ever tried marked banked, wren 30 of 36 -- and between them
    they climbed twice in sixteen hours. Holding the good deck was right;
    never touching it again was not, and the scan they repeated instead is the
    most expensive path there is (rook: 23 minutes for one rejected candidate).

    A verdict expires because what it was measured against moves. Cards land
    (two Khaos cards changed or arrived inside one 20-minute check), and the
    field edits its own decks. Expiry is on AGE rather than on the cohort id,
    which was the first idea and a bad one: the id changes every half hour and
    the field behind it does not. Measured over the snapshots on the box, 0 of
    102 distinct lists in the Standard field differed across 20 minutes, so a
    cohort-id trigger would have fired every cycle on a field that had not
    moved -- which is not an expiry rule, it is deleting the bank.

    No `banked_at` means the verdict predates this rule, and a verdict of
    unknown age is not evidence: it expires. That is deliberate rather than
    incidental, because the agents this is meant to free are exactly the ones
    whose banks were written before the timestamp existed.
    """
    import calendar
    if not entry or entry.get("refined_to") is None:
        return False, "not banked"
    ts = entry.get("banked_at")
    if not ts:
        return False, "banked before this rule existed, so age unknown"
    try:
        then = calendar.timegm(time.strptime(str(ts), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return False, f"unreadable banked_at {ts!r}"
    age_h = ((time.time() if now is None else now) - then) / 3600.0
    if age_h >= rebank_after_h:
        return False, (f"banked {age_h:.1f}h ago, past the "
                       f"{rebank_after_h:g}h cap")
    return True, f"banked {age_h:.1f}h ago"


def mark_refined(state: dict) -> None:
    """Record that this cycle did measured work on the focus.

    health.check_explorer asks "is this agent still choosing?" and had only
    installed_at and held_at to read it from. The refine and plan paths stamp
    NEITHER unless they find an improvement, so an agent that screens its
    focus every cycle and honestly finds nothing read as idle after three
    hours: on 2026-12-02 five of ten agents were FAILing that way and all five
    were working. Measuring and declining is the job, not the absence of it.

    A third timestamp rather than touching installed_at, deliberately:
    installed_at means "the live deck changed" and several other things read
    it as exactly that.
    """
    state["refined_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def hold_and_refocus(state: dict, tried: dict, name: str, cards: list,
                     plan: dict, keep_w: float, rebank_after: float,
                     reason: str) -> None:
    """Hold a deck, RECORD that holding was a decision, and leave a focus.

    Both hold branches end up here, and until 2026-12-01 only one of them did
    the two things below -- which is why pike went 134h and wren 77h without
    either, while running a full scan every half hour.

    RECORD IT. The health check asks whether the agent is still choosing, and
    it has only `installed_at` and `held_at` to go on. Holding a good deck is
    the whole purpose of these branches, so an unstamped hold reads as a
    stall: 283 of the 311 hold decisions pike, wren and sable made between
    2026-11-25 and 2026-12-01 were invisible to it, and sable passed only
    because it happened to take the one branch that stamped.

    LEAVE A FOCUS. Keeping a deck in the slot and DEVELOPING it are separate
    decisions, and a deck freshly banked by refine_patience has just finished
    its climb -- re-focusing that walks back into a loop the agent left. But
    the bank is a MEASUREMENT and it ages, so an expired one is re-opened
    rather than obeyed. Without this, a hold leaves focus=None, and the plan
    sweep is gated on a focus: pike and wren sat at plan_field_idx 1 with zero
    plan rounds in three days while flint, which had a focus, was at 7.

    The trap it closes is inverted, which is why it survived so long: the
    restore-and-focus branch fires only when the incumbent is BELOW
    floor_frac * best_ever, so the better the deck in the slot, the more
    completely its agent stopped developing it.
    """
    state["held_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    state["held_reason"] = reason

    live, why = bank_is_live(tried.get(name), rebank_after)
    if live:
        print(f"explore: '{name}' was banked after refinement ({why}); "
              f"holding it to play and scanning again next cycle")
        state["focus"] = None
        return

    # An EXPIRED bank is re-opened, and says so. The deck is already in the
    # slot and already the best thing this agent has; the only question is
    # whether it is allowed to get better.
    reopened = (tried.get(name) or {}).get("refined_to")
    if reopened is not None:
        print(f"explore: '{name}' was banked at {reopened}W but the verdict "
              f"expired ({why}); climbing it again")
        tried[name].pop("refined_to", None)
        tried[name].pop("banked_at", None)
        state["tried"] = tried

    # cli.py imports collections only inside the functions that use it, so
    # this does the same rather than adding a module import for one line.
    import collections as _collections
    ctr = lambda a: sorted(_collections.Counter(a or []).items())
    f = state.get("focus") or {}
    new_focus = not f.get("cards") or ctr(f.get("cards")) != ctr(cards)
    if new_focus:
        f = {"name": name, "cards": cards, "plan": plan,
             "history": [], "screens": [], "stale": 0}
    # stale is NOT reset for a focus we are only re-measuring: refine_patience
    # is what eventually banks a deck that has stopped improving, and zeroing
    # it here puts that out of reach.
    f.update({"screen": round(keep_w, 1),
              "screens": ((f.get("screens") or []) + [round(keep_w, 1)])[-12:]})
    if reopened is not None:
        # A re-opened bank gets a fresh patience budget. It was banked AT the
        # patience limit, so carrying `stale` over would re-bank it on the
        # very next cycle and the expiry would buy exactly one climb. This is
        # the one case where zeroing it is right.
        f["stale"] = 0
    f.setdefault("stale", 0)
    # SAY SO. A deck that was never banked takes the two branches above
    # silently, and that is the common case -- pike's own. The previous
    # version of this behaviour was invisible for five days precisely because
    # nothing in the journal said whether a held cycle had left anything to
    # work on, so the one line that distinguishes "held and developing" from
    # "held and idle" is worth a line.
    if reopened is None and new_focus:
        print(f"explore: taking '{name}' up as the focus at {keep_w:.1f}W — "
              f"next cycles will refine it")
    state["focus"] = f


def cmd_explore(args, api: Api) -> int:
    """Generate archetypes and rotate the best into the Double Entry slot.

    This agent never touches the account's primary deck. That deck belongs to
    a person, it holds the placement, and the whole reason the rental slot is
    usable for experiments is that only the better-placing entry is paid -- a
    failed experiment costs nothing precisely because the primary is still
    there. Writing to it would spend the thing that makes exploring free.

    Seeds are taken a slice at a time and the offset advances each run, so a
    cycle stays inside its budget and successive cycles cover the space.
    """
    import collections
    import hashlib
    import statistics

    from .archetype import (ensure_tutor_targets, generate, name_for,
                            prune_dead_clauses, theme_of)
    from .archetype import recent_seeds
    from .archetype import recent_seeds as archetype_recent

    try:
        cmd_fetch(args, api)
    except ApiError as e:
        return tolerate_outage(args, e)
    clear_outage()
    cat_list = _load("cards.json")
    catalog = {int(c["id"]): c for c in cat_list}

    # Restrict GENERATION to what this arena will accept. Pauper is
    # common+infinite, Journeyman is everything except common -- and a deck
    # the site refuses is not a bad deck, it is an agent that quietly enters
    # no cohorts at all. The harness keeps cat_list, the FULL catalogue,
    # because opponents play cards we may not and filtering their definitions
    # out of the payload would make their decks inert and every number here a
    # fiction.
    from . import arenas
    # Imported here, not 100 lines down where it used to be: the log line below
    # needs it, and a function-local import makes the name local to the WHOLE
    # function, so reading it earlier is an unbound local rather than a
    # fallback to the module scope.
    from .moves import is_playable
    if args.arena in arenas.NOT_BUILDABLE:
        print(f"explore: '{args.arena}' decks are not freely built; nothing to do")
        return 0
    full_catalog = catalog
    catalog = arenas.legal_catalog(catalog, args.arena)
    if arenas.allowed_rarities(args.arena):
        print(f"explore: {args.arena} — generating from "
              f"{sum(1 for c in catalog.values() if is_playable(c))} legal cards")

    # Which deck this explorer writes.
    #
    # The original agents write a RENTAL slot and never touch the account's
    # primary, because that primary belongs to a person and holds the
    # placement -- and the placement is what makes a failed experiment free,
    # since the Double Entry Pass pays only the better-placing entry.
    #
    # The bot agents are the opposite case: the account exists only to run the
    # experiment, owns exactly one deck, and has no pass. There is nothing to
    # protect and nothing to pay for, so the experiment IS the primary deck.
    slot_id = args.second_deck_id or args.deck_id
    owns_primary = not args.second_deck_id

    def install(deck_id: int, name: str, cards: list[int], plan: dict):
        """Write a deck, closing its tutors first. Returns what was written.

        Every write goes through here, because closing only the ROTATION
        candidates was not enough and the gap was invisible. Refinement adds
        cards too -- ember's log reads "refined Thrifty Bargain 730c 18.2W ->
        18.9W (+the Eye of Ay)", which added a tutor whose target was then
        never included, reproducing the exact bug one cycle after it was
        fixed.

        It also repairs the worse half of that fix. Targets are placed LAST in
        the play order so an 18-energy card is never cast off the top -- and
        cuts are taken from the back of the play order, so the next
        refinement removed the target again. Closing at the write point means
        a deck is correct whenever it is shipped, whatever the last step did
        to it.
        """
        # Prune first, then close: pruning changes which tags are present, and
        # a tutor target must survive the prune rather than be added before it.
        cards, plan = prune_dead_clauses(cards, plan, catalog, log=print)
        cards, plan = ensure_tutor_targets(cards, plan, catalog, log=print)
        # Last gate before the write. Every generator is handed the
        # arena-filtered catalogue, so an illegal card here means a generator
        # sourced an id from somewhere else -- the shared combo store, a
        # carried-over state file, a hand-seeded deck. Refuse rather than
        # repair: silently dropping cards would ship a deck nobody measured,
        # and the site's own answer to an illegal deck is to unregister it,
        # which looks exactly like a healthy agent entering no cohorts.
        illegal = arenas.illegal_cards(cards, full_catalog, args.arena)
        if illegal:
            nm = lambda c: (full_catalog.get(c, {}).get("name") or f"#{c}")
            raise SystemExit(
                f"install: REFUSING to write {len(illegal)} card(s) illegal in "
                f"{args.arena}: " + ", ".join(f"{nm(c)} ({c})" for c in illegal[:8]))
        counts = collections.Counter(cards)
        api.update_deck(deck_id, name=name[:80],
                        cards=[{"card_id": k, "quantity": v}
                               for k, v in sorted(counts.items())],
                        battle_plan=plan)
        return cards, plan

    # Registration is standing -- one POST puts the deck in every future
    # cohort -- but the provisioner deliberately did not register these
    # accounts, so that a placeholder deck would never reach a live cohort
    # before the agent had written anything. That makes the FIRST write the
    # right moment, and re-asserting it is cheap and idempotent.
    def assert_registered():
        """Claim the standing arena registration, but never for an illegal deck.

        Registration is standing -- one POST puts the deck in every future
        cohort -- and it used to run here, at the top of the cycle. In `pure`
        that is harmless because the provisioner's placeholder clone is legal.
        In an arena with a rarity rule it is not: the placeholder enters a live
        cohort minutes before the first write, the site revalidates it and
        unregisters it, and the agent spends its life looking busy while
        entering nothing. shell/repair_illegal_bot_decks.php exists because
        this has already happened once.
        """
        if not (owns_primary and args.register):
            return
        here = expand(api.deck(slot_id))
        bad = arenas.illegal_cards(here, full_catalog, args.arena)
        if bad:
            nm = lambda c: (full_catalog.get(c, {}).get("name") or f"#{c}")
            print(f"explore: NOT registering {args.deck_id} in {args.arena} — "
                  f"the installed deck is illegal there "
                  f"({', '.join(nm(c) for c in bad[:4])}). Install a legal deck "
                  f"first; the agent will register on the cycle after that.")
            return
        try:
            r = api.register(args.deck_id, arena=args.arena)
            print(f"explore: standing registration for {args.deck_id} "
                  f"in {args.arena} -> {json.dumps(r)[:120]}")
        except ApiError as e:
            print(f"explore: could not register ({e})")
    meta = _load(f"meta_{args.arena}.json")
    # Checked here, not next to legal_catalog above: meta is not loaded yet at
    # that point. The declared rule is compared against what the arena's live
    # field actually plays, so a rules change on the site surfaces as a log
    # line rather than as decks the site quietly refuses.
    arenas.check_against_field(meta["decks"], full_catalog, args.arena)
    h = Harness(VALIDATOR, cat_list, workdir=VAR)

    played = set()
    for d in meta["decks"]:
        played |= set(d["cards"])
    seeds_all = sorted(i for i, c in catalog.items()
                       if i not in played and is_playable(c)
                       and (c.get("rules_text") or "").strip())
    # Two explorers share one catalogue. Partitioning by card id keeps them off
    # each other's archetypes -- without it both would rank the same generated
    # decks the same way and spend twice the CPU to learn the same thing.
    if args.seed_mod > 1:
        seeds_all = [i for i in seeds_all if i % args.seed_mod == args.seed_rem]
    state = _load_or("explore.json")
    # Advance the cycle counter HERE, before anything that can return.
    #
    # It used to be incremented between the contend branch and the plan
    # branch, and contend returns 0 whether or not it finds a counter -- so
    # the moment tick % 3 == 2 came up, the tick stopped advancing and the
    # agent ran a counter round every cycle forever, never refining and never
    # rotating. ember sat at tick=317 for 23.6 hours doing nothing but
    # counter rounds against a matchup nothing beats, and I first read that as
    # a patient contender holding a good deck. pike was locked the same way
    # within two cycles of being created.
    #
    # Every early return in this function now advances it, which is what a
    # cycle counter has to mean for "one cycle in three" to be true.
    state["tick"] = int(state.get("tick") or 0) + 1
    done = set(state.get("explored") or [])

    # New cards jump the queue. One that shipped this morning has never been
    # built around by anyone, which is a stronger claim than "unplayed" -- an
    # old unplayed card may simply have been tried and found wanting.
    fresh = [c for c in recent_seeds(catalog, args.new_days)
             if c not in done and (args.seed_mod <= 1
                                   or c % args.seed_mod == args.seed_rem)]
    if fresh:
        names = ", ".join(catalog[c]["name"] for c in fresh[:4])
        print(f"explore: {len(fresh)} card(s) added in the last {args.new_days}d "
              f"take priority — {names}")

    if args.only_new:
        # A dedicated new-card agent. Seeds come only from cards added
        # recently, with no rotation fill, because the point is to find out
        # what a card that shipped this week can do -- not to rediscover the
        # same established pool the other five agents already sweep.
        slice_ = fresh[:args.slice]
        if not slice_:
            # Every recent card has been seeded once. Go round again rather
            # than stop: a card tried in one shell has not been tried in
            # every shell, the field it is screened against moves every ten
            # minutes, and the alternative is an agent that does nothing at
            # all between card releases -- including refining the new-card
            # deck it already found.
            # Rotate the window rather than re-screening the same head of the
            # list every cycle: the point of going round again is a different
            # combination, and screening 40 archetypes a run cost ~3 minutes
            # of a single core that is already busy.
            allrecent = archetype_recent(catalog, args.new_days)
            if allrecent:
                off = int(state.get("new_offset") or 0) % len(allrecent)
                recycled = (allrecent + allrecent)[off:off + args.slice]
                state["new_offset"] = (off + args.slice) % len(allrecent)
            else:
                recycled = []
            if not recycled:
                print(f"explore: nothing added in the last {args.new_days}d; "
                      f"holding rather than falling back to old cards")
                _save("explore.json", state)
                return 0
            slice_ = recycled
            print(f"explore: all {len(recycled)} recent cards already seeded "
                  f"once; going round again")
        state["explored"] = sorted(set(state.get("explored") or []) | set(slice_))
        print(f"explore: {len(slice_)} NEW seeds only "
              + ", ".join(catalog[c]["name"] for c in slice_[:4]))
    room = max(0, args.slice - len(fresh))
    # Wrap, the way the --only-new path already does. A plain
    # seeds_all[off:off+room] TRUNCATES at the end of the list instead of
    # continuing from the front, so an agent whose offset lands near the end
    # screens a sliver: vane logged "2 seeds (0 new, rotation at 40 of 42)"
    # where it had asked for 40, and after the novelty gate dropped 6 of those
    # candidates as copies it had nothing left to try at all. The offset also
    # advanced by `room` rather than by what was actually taken, so the
    # bookkeeping drifted away from the reality every time it happened.
    n_seeds = max(1, len(seeds_all))
    off = int(state.get("offset") or 0) % n_seeds
    take = min(room, len(seeds_all))
    rotating = (seeds_all + seeds_all)[off:off + take]
    state["offset"] = (off + take) % n_seeds
    if not args.only_new:
        slice_ = (fresh + [c for c in rotating if c not in fresh])[:args.slice]
    state["explored"] = sorted(done | set(slice_))
    if not args.only_new:
        print(f"explore: {len(slice_)} seeds ({len(fresh)} new, "
              f"rotation at {off} of {len(seeds_all)})")

    # Candidates come from two places, and the second matters more.
    #
    # Tag archetypes build a deck from scratch around a seed. They are
    # coherent and they are weak: 12-16 wins against a field of 60-win decks,
    # because a consistent theme is not the same as a working deck.
    #
    # Mutations take a list that demonstrably works -- the top of the recent
    # standings -- and substitute in cards the metagame has never played. The
    # shell supplies the engine, the curve and the play order; the unplayed
    # pool supplies the surprise. An unorthodox deck that also FUNCTIONS is
    # far likelier to be one swap from a 60-win deck than ten swaps from a
    # blank sheet.
    archs, seen = [], set()
    for a in generate(slice_, catalog, meta["decks"]):
        key = tuple(sorted(collections.Counter(a.cards).items()))
        if key not in seen:
            seen.add(key)
            archs.append(a)

    mutants = []
    if args.mutate:
        from .archetype import Archetype, mutate
        # Shells come from the meta we already fetched this cycle, not from
        # the history store. Only cmd_cycle populates that store, so the
        # explorers never had one -- and the symptom was silent: "0 mutations
        # of the top 0 decks", printed every run while the best candidate
        # source produced nothing at all and the tag archetypes carried the
        # whole search. GET /meta already returns each deck's full card list
        # ordered by finishing rank, which is exactly what a shell needs.
        top = sorted(meta["decks"], key=lambda d: d.get("rank", 999))[:args.mutate_from]
        rng = random.Random(int(time.time()))
        pool = [c for c in seeds_all]          # unplayed, already partitioned
        for rec in top:
            ids = rec.get("cards") or []
            if len(ids) < 90:
                continue
            pub = {"card_ids": ids, "battle_plan": rec.get("battle_plan") or {}}
            rec = type("R", (), {"name": rec.get("deck_name", "?"),
                                 "deck_id": rec.get("deck_id")})()
            for _ in range(args.mutate_each):
                m = mutate(ids, pub.get("battle_plan") or {}, catalog, pool,
                           rng, swaps=args.mutate_swaps)
                if not m:
                    continue
                mcards, mplan, mlog = m
                key = tuple(sorted(collections.Counter(mcards).items()))
                if key in seen:
                    continue
                seen.add(key)
                nm = catalog.get(mlog[0][1], {}).get("name", "?")
                mutants.append(Archetype(
                    # The added card's name, not "Shell+Card" -- a plus sign
                    # in a deck name is the same kind of tell as a hex suffix.
                    seed=mlog[0][1], seed_name=nm,
                    cards=mcards, plan=mplan,
                    theme=theme_of(mlog[0][1], catalog),
                    members=sorted(collections.Counter(mcards).items(),
                                   key=lambda kv: -kv[1])))
        print(f"explore: {len(mutants)} mutations of the top "
              f"{len(top)} decks, {len(archs)} tag archetypes")
        archs = mutants + archs
    # Decks composed from MEASURED card value, one per theme the combo sweep
    # has covered. This is the generator meant to produce something new:
    # archetype.affinity() ranks by tag overlap, a lexical proxy that made
    # decks screening 4-10 of 24, while these rank by what each card actually
    # measured against a blank in that theme's own shell.
    try:
        if args.only_new:
            raise RuntimeError("new-card agent: measured archetypes suppressed")
        from . import combo as _combo
        cstore = _combo.load(COMBO_STORE)
        measured = _combo.measured_archetypes(cstore, catalog, meta["decks"],
                                              mod=args.theme_mod,
                                              rem=args.theme_rem,
                                              only=_theme_tags(args))
        # Decks built AROUND a confirmed combo, which is the one thing neither
        # other generator can do: affinity() sees a shared word, compose()
        # sees what a card is worth alone, and only the pair sweep can see
        # that two cards need each other.
        combos = _combo.combo_archetypes(cstore, catalog, meta["decks"],
                                         mod=args.theme_mod, rem=args.theme_rem,
                                         only=_theme_tags(args))
        if combos:
            # seed_name is the hub CARD's name now, not "combo <name>" --
            # the old [6:] slice stripped six real characters and logged
            # "ist's Pillar" and "ized Combinoid".
            print(f"explore: {len(combos)} combo archetypes — "
                  + ", ".join(a.seed_name[:24] for a in combos[:4]))
        measured = combos + measured
        added = 0
        for a in measured:
            key = tuple(sorted(collections.Counter(a.cards).items()))
            if key in seen:
                continue
            seen.add(key)
            archs.append(a)
            added += 1
        if added:
            print(f"explore: {added} measured archetypes from "
                  f"{len(cstore.get('themes') or {})} swept themes")
    except Exception as e:                       # a missing store is normal
        print(f"explore: no measured archetypes ({e})")

    # ── tutor closure ─────────────────────────────────────────────────────
    # Applied to EVERY generator at one point, rather than inside each: tag
    # archetypes, measured archetypes, combo clusters and mutations can all
    # pick up a tutor, and none of them reads effects_json. Runs before the
    # novelty gate because it changes the card list, and overlap has to be
    # measured on the deck we would actually ship.
    fixed = 0
    for a in archs:
        c2, p2 = ensure_tutor_targets(a.cards, a.plan, catalog)
        if c2 is not a.cards:
            a.cards, a.plan = c2, p2
            a.members = sorted(collections.Counter(c2).items(), key=lambda kv: -kv[1])
            fixed += 1
    if fixed:
        print(f"explore: tutor closure filled targets in {fixed} deck(s)")

    # ── novelty gate ──────────────────────────────────────────────────────
    # A high rank reached by cloning the deck above it is not worth having.
    # Candidates too close to a deck we do not own are dropped BEFORE they are
    # screened, which also saves the simulation. Our own decks are excluded
    # from the comparison on purpose: mutating a stranger's list is copying,
    # mutating our own is iterating, and only the first is the problem.
    if args.max_overlap > 0:
        from . import novelty
        ours = {args.deck_id, slot_id}
        # NOT `fresh` -- that name already holds the new-card seed ids a few
        # dozen lines up, and shadowing it handed the refine step a list of
        # Archetype objects where card ids were expected. The only symptom was
        # "TypeError: unhashable type: 'Archetype'" from deep inside mutate().
        novel, copies = [], []
        for a in archs:
            n, who = novelty.nearest(a.cards, meta["decks"], ours)
            if n <= args.max_overlap:
                novel.append(a)
            else:
                copies.append((n, a, who))
        if copies:
            worst = max(copies, key=lambda c: c[0])
            print(f"explore: dropped {len(copies)} candidate(s) as copies "
                  f"(worst {worst[0]}/100 vs "
                  f"'{str((worst[2] or {}).get('deck_name'))[:22]}')")
        archs = novel

    if not archs:
        print("explore: no archetypes from this slice")
        _save("explore.json", state)
        return 0

    # Record how the deck currently in the slot actually did, before anything
    # replaces it. Live results are the only check on the offline screen.
    tried = dict(state.get("tried") or {})
    cur = state.get("current")
    if cur:
        try:
            # The slot keeps one deck_id while its CONTENTS rotate, so
            # GET /results returns the id's whole history regardless of what
            # is in it now. Without the install time every new deck inherits
            # its predecessors' record -- three different decks in a row all
            # reported an identical "48.3W, rank 13.9", which is what finally
            # gave it away.
            since = str(state.get("installed_at") or "")
            rows = [r for r in api.results(arena=args.arena,
                                           deck_id=slot_id,
                                           limit=12)["results"]
                    if not since or r["closes_at"] > since]
            if rows:
                w = statistics.fmean(r["wins"] for r in rows)
                rk = statistics.fmean(r["placement"] for r in rows)
                tried.setdefault(cur, {}).update(
                    {"live_wins": round(w, 1), "live_rank": round(rk, 1),
                     "cohorts": len(rows)})
                print(f"explore: {cur} played {len(rows)} live cohorts — "
                      f"{w:.1f}W, mean rank {rk:.1f}")
            else:
                print(f"explore: {cur} has no finished cohorts yet")
        except ApiError:
            pass

    incumbent = api.deck(slot_id)

    # Repair whatever is already installed, before anything else looks at it.
    #
    # install() closes tutors on the way out, so a deck is correct whenever it
    # is written -- but a cycle that neither refines nor rotates writes
    # nothing, and a deck broken before this code existed stays broken for as
    # long as it keeps being good enough to hold its slot. Two of six agent
    # decks were in exactly that state. Checking the incumbent here costs one
    # comparison and makes the invariant continuous rather than eventual.
    _inc_cards = expand(incumbent)
    _inc_plan = incumbent.get("battle_plan") or {}

    # An incumbent that cannot legally play this arena is not a deck to repair,
    # it is a deck to replace. A new arena agent starts on the provisioner's
    # Standard clone, and `bootstrap` is the intended way past that -- but if
    # it has not been run, repairing here would call install(), hit its
    # legality guard and kill the cycle BEFORE rotation got the chance to put a
    # legal deck in the slot. That is a wedge, not a safeguard. So: skip the
    # repair, clear the floor that rotation has to clear, and let this cycle's
    # own candidates take an empty slot.
    _inc_illegal = arenas.illegal_cards(_inc_cards, full_catalog, args.arena)
    if _inc_illegal:
        nm = lambda c: (full_catalog.get(c, {}).get("name") or f"#{c}")
        print(f"explore: the installed deck is illegal in {args.arena} "
              f"({len(_inc_illegal)} card(s), e.g. "
              f"{', '.join(nm(c) for c in _inc_illegal[:3])}) — treating the "
              f"slot as empty so this cycle can replace it")
        state["focus"] = None
        state["best_screen"] = 0
        state["tried"] = {}
        state["tried_ids"] = []

    _fixed_cards, _fixed_plan = prune_dead_clauses(_inc_cards, _inc_plan, catalog)
    _fixed_cards, _fixed_plan = ensure_tutor_targets(_fixed_cards, _fixed_plan, catalog)
    if _fixed_cards != _inc_cards and not _inc_illegal:
        print("explore: repairing the installed deck")
        install(slot_id, incumbent.get("name") or "deck", _fixed_cards, _fixed_plan)
        incumbent = api.deck(slot_id)
        f = state.get("focus")
        if f and f.get("cards"):
            f["cards"], f["plan"] = _fixed_cards, _fixed_plan
    inc_cards, inc_plan = expand(incumbent), (incumbent.get("battle_plan") or {})
    assert_registered()
    allopp = opponents_from_meta(meta, exclude_deck_ids={args.deck_id, slot_id})
    # A stratified stride spans the field's whole strength range, which is
    # what a novelty search wants: a deck has to be broadly good, not good
    # against one tier.
    #
    # A CONTENDER wants the opposite. Rank is total wins, and everyone beats
    # the bottom of the field -- what separates rank 1 from rank 9 is the
    # handful of hard matchups at the top. GET /meta returns decks in
    # finishing order, so the head of the list IS the top. Screening there
    # optimises the difference rather than the average, and it is why a
    # single-card counter kept measuring +0.3: the candidates were being
    # ranked on a field where the decisive matchups are one slot in twenty.
    if args.contend:
        screen = allopp[:24]
        print(f"contend: screening against the top {len(screen)} decks, "
              f"not a stratified sample")
    else:
        screen = allopp[::max(1, len(allopp) // 24)][:24]
    # --- REFINE ---------------------------------------------------------
    # Scanning alone finds interesting decks and throws them away: rotate,
    # measure once, mark tried, never return. The point of finding a good
    # starting point is to iterate on it, so a deck that screens well becomes
    # the FOCUS and the next cycles mutate the focus itself rather than moving
    # on. Small swaps this time -- the deck already works, so the question is
    # what improves it, not what replaces it.
    # Evict a focus that is itself a copy.
    #
    # The gate above stops NEW copies entering; it says nothing about one that
    # is already installed, and the incumbent is exactly where a copy does its
    # damage -- it holds the slot, it screens well because it inherited a
    # tuned list, and nothing novel out-screens it for a long time. Iron Fury
    # sat at rank 1 sharing 97 of 100 cards with the deck at rank 2. Holding
    # that is the outcome we decided was not worth having, so it goes even
    # though it is winning.
    focus = state.get("focus")
    from . import novelty
    ours = {args.deck_id, slot_id}
    if focus and args.max_overlap > 0 and focus.get("cards"):
        n, who = novelty.nearest(focus["cards"], meta["decks"], ours)
        if n > args.max_overlap:
            print(f"explore: evicting focus '{focus.get('name')}' -- {n}/100 "
                  f"shared with '{str((who or {}).get('deck_name'))[:22]}'. "
                  f"A rank held by copying is not worth holding.")
            state["focus"] = None
            focus = None
            # Forget the copy era entirely, not just the deck.
            #
            # The rotation floor is max(every tried screen_wins, best_screen,
            # incumbent) * floor_frac, and those numbers were earned by
            # inheriting tuned lists: 22.4 against novel decks that screen
            # 16-20. Evicting the deck while keeping its score left a floor
            # nothing legal could clear, so the explorer refined one deck for
            # hours and rotated to none of the nine archetypes it was building
            # every run. Discovery stopped and looked exactly like progress.
            state["best_screen"] = 0
            state["tried"] = {}
            state["tried_ids"] = []
            # The LOCAL copy as well, not just the stored one. `tried` is read
            # out of state ~100 lines above this, so clearing only state[] was
            # undone at the end of the very same cycle when the local was
            # written back -- and the floor it was supposed to drop never
            # moved. vane printed "cleared the copy-era floor and history" and
            # then sat on a 15.0W floor derived from 'Golden Ruin 880d', a
            # name from the hex-suffix era, for four hours. A success message
            # covering for the exact failure it claims to fix.
            tried.clear()
            bd = state.get("best_deck") or {}
            if bd.get("cards") and not novelty.is_novel(
                    bd["cards"], meta["decks"], ours, args.max_overlap):
                state["best_deck"] = None
            print("explore: cleared the copy-era floor and history")

    # The same clearing, for an agent already past the eviction.
    #
    # The block above needs a focus, so once it has set focus=None it can
    # never fire again -- and if its clearing did not take effect (it did not:
    # the local `tried` was written back over it), nothing ever retried. The
    # state that leaves behind is specific and recognisable: no focus, an
    # installed deck that is somebody else's, and a history still holding the
    # scores that deck earned. Recognise it and finish the job.
    if (not focus and args.max_overlap > 0 and inc_cards
            and (state.get("tried") or state.get("best_screen"))
            and not novelty.is_novel(inc_cards, meta["decks"], ours,
                                     args.max_overlap)):
        n2, who2 = novelty.nearest(inc_cards, meta["decks"], ours)
        print(f"explore: no focus, and the installed deck still shares "
              f"{n2}/100 with '{str((who2 or {}).get('deck_name'))[:22]}' — "
              f"clearing the copy-era floor so anything novel can take the slot")
        state["best_screen"] = 0
        state["tried"] = {}
        state["tried_ids"] = []
        state["best_deck"] = None
        tried.clear()

    # Heal a legacy name before anything writes it again. The deck was renamed
    # through the API once; the agent's own stored name was not, so the next
    # install() put the hex back. Cleaning the STORED name is what makes it
    # stick.
    if focus and focus.get("cards"):
        from .archetype import clean_name
        _tags = collections.Counter(
            t for c in set(focus["cards"])
            for t in (catalog.get(c, {}).get("tags") or []))
        _taken = {str(d.get("deck_name") or "") for d in meta["decks"]}
        _new = clean_name(focus.get("name") or "", [t for t, _ in _tags.most_common(12)],
                          focus["cards"], _taken)
        if _new and _new != focus.get("name"):
            print(f"explore: renaming '{focus.get('name')}' -> '{_new}'")
            focus["name"] = _new
            state["focus"] = focus
            install(slot_id, _new, focus["cards"], focus.get("plan") or {})

    block = [args.rng_base + i for i in range(21)]

    # A CONTENDER agent spends one cycle in three hunting its worst matchups.
    #
    # The other agents maximise mean wins over the whole field, which is the
    # right objective for finding novel decks and the wrong one for reaching
    # rank 1. Once a deck beats most of the field its remaining upside sits in
    # a few opponents, and against 81 of them that upside is diluted 81:1 --
    # ember loses 94 of 121 to Novice Rabble 93 and the field average barely
    # registers it. counter_round screens against those matchups ALONE, where
    # the effect is undiluted, and still accepts only on total wins against
    # the full field: a counter that wins a matchup and loses the tournament
    # is not a counter.
    if focus and args.contend and focus.get("cards") and state["tick"] % 3 == 2:
        try:
            from .search import counter_round
            rng_c = random.Random(int(time.time()))
            got = counter_round(h, focus["cards"], focus.get("plan") or {},
                                allopp, catalog, rng_c,
                                screen_seeds=args.contend_screen_seeds,
                                validate_seeds=args.contend_validate_seeds,
                                samples=args.contend_samples,
                                extra_pool=seeds_all)
            mark_refined(state)
            if got:
                c2, p2, gain, t = got
                focus["cards"], focus["plan"] = c2, p2
                install(slot_id, focus.get("name") or "deck", c2, p2)
                state["focus"] = focus
                state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                      time.gmtime())
                print(f"contend: adopted a counter, {gain:+.2f} wins t={t:+.2f}")
            else:
                print("contend: nothing beat the deck on its worst matchups")
            _save("explore.json", state)
            return 0
        except Exception as e:
            print(f"contend: round failed ({e}); falling through")

    # Alternate card refinement with plan tuning. Both pay, and one shared
    # core cannot afford both every cycle: a card refine is ~30-60s and a plan
    # round ~45s. Plans measured +3.84 wins on the one deck tested, the same
    # order as a good card swap, so they get equal time rather than leftovers.
    if focus and args.plan_rounds and state["tick"] % 2 == 1:
        try:
            if plan_round(h, api, args, state, focus, slot_id, catalog,
                          screen, install):
                state["focus"] = focus
                state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                      time.gmtime())
            _save("explore.json", state)
            return 0
        except Exception as e:
            print(f"plan: round failed ({e}); falling through to cards")

    # What we are HOLDING, if anything, and whether we are allowed to install
    # it. Computed once here because both paths below need it: the refine path
    # to notice its focus has fallen behind, the scan path to stop a rotation
    # that would make things worse.
    #
    # Placed after the eviction blocks, which can set best_deck to None -- a
    # deck we had to evict for being a copy is not one to restore.
    # From here on a kill saves the state rather than discarding it.
    _FLUSH.append(lambda: _save("explore.json", state))

    _ctr = lambda a: sorted(collections.Counter(a).items())
    _bd = state.get("best_deck") or {}
    _bd_cards = list(_bd.get("cards") or [])
    _bd_is_copy = bool(
        args.max_overlap > 0 and _bd_cards
        and not novelty.is_novel(_bd_cards, meta["decks"], ours,
                                 args.max_overlap))
    _hold_cards = [] if (not _bd_cards or _bd_is_copy) else _bd_cards
    _hold_plan = _bd.get("plan") or {}

    if focus:
        from .archetype import mutate
        rng = random.Random(int(time.time()))
        # A new-card agent refines with NEW cards too. Drawing from the
        # general unplayed pool would quietly dilute the thing it exists to
        # test: its first run refined a new-card deck by adding an old card,
        # and after enough cycles the deck stops being about new cards at all.
        pool = list(fresh) if args.only_new else [c for c in seeds_all]
        # Climb for as many generations as the budget allows, not one.
        #
        # A successful refine used to `return 0` immediately, so a cycle could
        # buy at most ONE improvement and a twelve-generation climb took
        # twelve cycles -- twelve hours for an hourly agent. Measured in
        # Pauper on 2026-10-14: a dedicated climb went 17.1W -> 21.1W over
        # sixteen generations (confirmed 20.7W on 121 unseen seeds) and
        # plateaued at generation twelve, against 19.4W for the best deck
        # built cold. The DEPTH was the whole difference, and the agents had
        # no way to reach it. refine_gens defaults to 1, so nothing changes
        # for an agent that is not asked to climb.
        t_climb = time.time()
        gen, first_w, best_w = 0, None, None
        cur_c, cur_p = focus["cards"], focus["plan"]
        added: list[str] = []
        stop = ""
        while gen < max(1, args.refine_gens):
            kids = []
            for _ in range(args.refine_tries):
                m = mutate(cur_c, cur_p, catalog, pool, rng, swaps=1)
                if m:
                    kids.append(m)
            if not kids:
                stop = "no mutation available"
                break
            b = [("__focus__", cur_c, cur_p)]
            # Measure what we are holding against the focus, once, on the
            # focus's own screen. The rotation guard stops a BAD deck becoming
            # the focus, but a deck that was already the focus when that guard
            # arrived -- or one that degraded under a changing meta -- keeps
            # the live slot for refine_patience cycles while it fails to
            # improve, which is three hours for an agent on patience 6.
            #
            # Both sides are screened here for the reason the first attempt at
            # this got the sign wrong: rook's stored numbers said the held
            # deck (17.2W) beat the focus (16.0W), and on one screen it was
            # focus 14.9W against held 13.7W -- the focus ahead, not behind.
            if gen == 0 and _hold_cards and _ctr(_hold_cards) != _ctr(cur_c):
                b.append(("__best__", _hold_cards, _hold_plan))
            elif gen == 0:
                print("explore: nothing held to compare the focus against ("
                      + ("no best_deck" if not _bd_cards else
                         "best_deck is a copy" if _bd_is_copy else
                         "best_deck IS the focus") + ")")
            b += [(f"k{i}", c, p) for i, (c, p, _) in enumerate(kids)]
            sc = h.evaluate(b, screen, block, drop_crashers=True, log=print)
            if "__focus__" not in sc:
                raise SystemExit("explore: the INSTALLED deck crashes the "
                                 "engine; refusing to guess around that")
            base = sc.pop("__focus__")
            _held = sc.pop("__best__", None)
            # Same predicate as the rotation guard, with no incumbent in play:
            # the focus IS what is installed, so the only question is whether
            # the deck we are holding beats it on this screen.
            _keep_w, _ = keep_over_rotate(
                base.wins, None, False,
                None if _held is None else _held.wins)
            # LOG THE COMPARISON, not just the action it leads to.
            #
            # An `if` that is false leaves no trace, and a guard that declines
            # silently is indistinguishable from a guard that never ran. On
            # ember's tick 1126 this check fired, declined, and left nothing
            # behind -- so whether __best__ had even reached the batch could
            # not be told from the log. The numbers also matter on their own:
            # a deck recorded at 21.1W on a stratified screen can score a
            # handful on a --contend top-24 screen, and the whole point of
            # measuring both here is that only the same-screen pair is
            # comparable.
            if gen == 0 and _held is not None:
                # "ahead" and "level" are different facts, and the tie is
                # the common case -- two decks screened together land on the
                # same number often. Saying "still ahead" when they are equal
                # is the same sloppiness that produced a wrong survey of these
                # agents in the first place; the log is the instrument now, so
                # it says which of the two actually happened.
                print(f"explore: focus {base.wins:.1f}W vs held "
                      f"'{_bd.get('name')}' {_held.wins:.1f}W on this screen"
                      + ("" if _keep_w is not None
                         else " — level, keeping the focus"
                         if base.wins == _held.wins else " — focus ahead"))
            if gen == 0 and _keep_w is not None:
                print(f"explore: focus '{focus['name']}' screens "
                      f"{base.wins:.1f}W against {_held.wins:.1f}W for the "
                      f"held '{_bd.get('name')}' on the same screen — "
                      f"abandoning it and refining the better deck instead")
                _bd["cards"], _bd["plan"] = install(
                    slot_id, _bd["name"], _bd["cards"], _bd["plan"])
                state["current"] = _bd["name"]
                state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                      time.gmtime())
                _ab = tried.setdefault(focus["name"], {})
                _ab["refined_to"] = focus.get("screen")
                _ab["banked_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.gmtime())
                state["focus"] = {
                    "name": _bd["name"], "cards": _bd["cards"],
                    "plan": _bd["plan"], "screen": round(_held.wins, 1),
                    "screens": [round(_held.wins, 1)], "stale": 0,
                    "history": []}
                state["tried"] = tried
                _save("explore.json", state)
                return 0
            if first_w is None:
                first_w = base.wins
            pick_i, pick_w = None, base.wins
            for i in range(len(kids)):
                if f"k{i}" in sc and sc[f"k{i}"].wins > pick_w:
                    pick_i, pick_w = i, sc[f"k{i}"].wins
            if pick_i is None:
                stop = "no improvement"
                break
            cur_c, cur_p, lg = kids[pick_i]
            best_w = pick_w
            added.append(catalog.get(lg[0][1], {}).get("name", "?"))
            gen += 1
            if args.refine_gens > 1:
                print(f"explore: climb gen {gen}: {base.wins:.1f}W -> "
                      f"{pick_w:.1f}W (+{added[-1]})")
            if time.time() - t_climb > args.refine_budget:
                stop = f"budget ({args.refine_budget}s)"
                break
            # The generation that has just finished is banked by the code
            # below; one more might not be. Stopping here keeps the gain.
            _left = deadline_left(args.deadline)
            if _left is not None and _left < (time.time() - t_climb) / gen:
                stop = f"deadline ({_left:.0f}s left)"
                break

        if gen > 0:
            # A refined deck KEEPS its name: it is the same deck getting
            # better, not a different one. Renaming on every refinement was
            # how the hex suffix earned its keep, and the suffix is what told
            # every player on the gallery that a bot was playing. Iteration
            # shows up in the journal and the screen numbers; it does not need
            # to show up in the name.
            focus.update({"cards": cur_c, "plan": cur_p,
                          "screen": round(best_w, 1), "stale": 0,
                          # Its own screen history, so health compares a run
                          # against comparable runs rather than an all-time
                          # maximum.
                          "screens": ((focus.get("screens") or [])
                                      + [round(best_w, 1)])[-12:],
                          "history": (focus.get("history") or []) + added})
            # Installed once, at the end. The intermediate decks are steps,
            # not decisions, and every install is an API write against a deck
            # that is in live cohorts.
            cur_c, cur_p = install(slot_id, focus["name"], cur_c, cur_p)
            focus["cards"], focus["plan"] = cur_c, cur_p
            if best_w > float(state.get("best_screen") or 0):
                state["best_screen"] = round(best_w, 1)
                state["best_deck"] = {"name": focus["name"], "cards": cur_c,
                                      "plan": cur_p, "screen": round(best_w, 1)}
            print(f"explore: refined {focus['name']} {first_w:.1f}W -> "
                  f"{best_w:.1f}W over {gen} generation(s) "
                  f"(+{', '.join(added)})"
                  + (f"; stopped on {stop}" if stop else ""))
            state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                  time.gmtime())
            mark_refined(state)
            state["focus"] = focus
            state["tried"] = tried
            _save("explore.json", state)
            return 0

        focus["stale"] = int(focus.get("stale") or 0) + 1
        print(f"explore: {focus['name']} not improved "
              f"({focus['stale']}/{args.refine_patience}), best "
              f"{focus.get('screen')}W")
        if focus["stale"] < args.refine_patience:
            mark_refined(state)
            state["focus"] = focus
            state["tried"] = tried
            _save("explore.json", state)
            return 0
        print(f"explore: banking {focus['name']} at {focus.get('screen')}W "
              f"after {len(focus.get('history') or [])} refinements; scanning again")
        _ab = tried.setdefault(focus["name"], {})
        _ab["refined_to"] = focus.get("screen")
        # WHEN it was banked, not just that it was: bank_is_live() needs an
        # age, and without one the verdict has to be treated as expired.
        _ab["banked_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        state["focus"] = None

    # --- SCAN -----------------------------------------------------------
    batch = [("__inc__", inc_cards, inc_plan)]

    # Screen the deck we are HOLDING alongside the candidates.
    #
    # state["best_screen"] is an all-time maximum over screens drawn against
    # different meta snapshots and seed blocks, so comparing this cycle's
    # candidate against it compares two different measurements -- the winner's
    # curse, and the same reason the health check was moved onto a deck's own
    # recent median. Re-screening best_deck here costs one more deck in a
    # batch of 14-41 and turns "is this candidate better than what we already
    # have?" into a question about one screen rather than two.
    #
    # Skipped when best_deck IS the incumbent, since __inc__ already measures
    # it, and when it is a copy: the existing rule is that a deck we are not
    # allowed to keep is not a deck to measure against.
    if _hold_cards and _ctr(_hold_cards) != _ctr(inc_cards):
        batch.append(("__best__", _hold_cards, _hold_plan))

    # Size the batch to the time that is left, from what the last batch cost.
    _cap, _why = screen_cap(deadline_left(args.deadline),
                            state.get("screen_secs_per_deck"), len(archs))
    if _cap < len(archs):
        print(f"explore: screening {_cap} of {len(archs)} candidates — {_why}")
        archs = archs[:_cap]
    batch += [(f"a{i}", a.cards, a.plan) for i, a in enumerate(archs)]
    # drop_crashers: one generated deck that panics the engine used to take the
    # entire cycle with it, and the agent then did nothing until a human
    # noticed. The offender is bisected out, named in the log and skipped.
    _t_scan = time.time()
    sc = h.evaluate(batch, screen, block, drop_crashers=True, log=print)
    # Measured, not assumed, and from THIS agent: the arenas differ in field
    # size and the agents differ in seed block, so one global number would be
    # wrong for all of them. Smoothed so a single contended run does not
    # halve the next scan.
    _per = (time.time() - _t_scan) / max(1, len(batch))
    _prev = state.get("screen_secs_per_deck")
    state["screen_secs_per_deck"] = round(
        _per if _prev is None else 0.5 * _per + 0.5 * float(_prev), 2)
    if "__inc__" not in sc:
        raise SystemExit("explore: the INSTALLED deck crashes the engine; "
                         "refusing to score anything against it")
    inc = sc.pop("__inc__")
    # None when there is no separate held deck, and also when the held deck
    # crashed the engine and drop_crashers took it out of the batch.
    best_held = sc.pop("__best__", None)

    # The floor is anchored to the BEST deck ever screened, not to the
    # incumbent. Anchoring it to the incumbent made it a ratchet with no
    # bottom: every slightly-worse pick lowered the bar for the next one, and
    # over a day the screens fell from 16-20 wins to 4-9 while the live
    # results sank to rank 30.
    # Anchored only on things that can be CHECKED and cleared.
    #
    # tried[name]["screen_wins"] used to be in this max() too, and it is a bare
    # number with no card list attached -- so there is no way to ask whether
    # the deck that earned it was a copy, and no way for an eviction to
    # invalidate it. vane's floor was still being set by 'Golden Ruin 880d', a
    # deck from the hex-suffix era that no longer exists in any form, and
    # nothing could ever retire it. best_screen and best_deck carry a card
    # list, are novelty-checked, and are cleared on eviction; the incumbent is
    # right there to re-measure. Those are the legitimate anchors. `tried`
    # keeps its real job, which is the already-tried blacklist in tried_ids.
    anchors = [float(state.get("best_screen") or 0)]
    # ...but NOT to an incumbent that is itself a copy.
    #
    # Eviction clears best_screen and the tried history precisely so the copy
    # era stops setting the bar -- and then the bar was set anyway, by the
    # evicted deck, because it is still the installed deck and inc.wins is the
    # third input to this max(). vane evicted a deck for sharing 40/100 with
    # another player's, cleared everything, and was then told to find
    # something scoring 75% of that same deck before it could replace it.
    # It held the copy for four hours instead.
    #
    # A deck we are not allowed to keep is not a standard to measure against,
    # so it does not get a vote here. Derived from the deck rather than from a
    # flag, so it heals itself the moment a legitimate deck is installed.
    inc_is_copy = bool(
        args.max_overlap > 0 and inc_cards
        and not novelty.is_novel(inc_cards, meta["decks"],
                                 {args.deck_id, slot_id}, args.max_overlap))
    if not inc_is_copy:
        anchors.append(inc.wins)
    elif not any(a > 0 for a in anchors):
        print("explore: the installed deck is a copy, so it does not set the "
              "floor — anything novel this cycle beats holding it")
    best_ever = max(anchors)
    floor = best_ever * args.floor_frac

    # Identity is the CARD LIST, not the name. name_for() draws on ~34 tag
    # words, so genuinely different decks collide on a name constantly -- and
    # keying `tried` by name meant the first "Ember Fury" blackballed every
    # later deck that happened to be called one. 26 names had excluded most of
    # the space, including every good deck found so far.
    def ident(a):
        return hashlib.sha256(
            repr(sorted(collections.Counter(a.cards).items())).encode()
        ).hexdigest()[:16]

    # Names already on the board -- every deck in the field, ours included.
    # A collision resolved against reality beats one hoped away, and it is
    # also what stops two agents landing on the same name in the same hour.
    taken_names = {str(d.get("deck_name") or "") for d in meta["decks"]}
    taken_names |= {str((state.get("focus") or {}).get("name") or "")}

    seen_ids = set(state.get("tried_ids") or [])
    ranked = sorted(((sc[f"a{i}"].wins, i) for i in range(len(archs))
                     if f"a{i}" in sc), reverse=True)
    if h.engine_failures:
        print(f"explore: {len(h.engine_failures)} candidate(s) crashed the "
              f"engine and were skipped: "
              + "; ".join(f"{lab} {msg}" for lab, msg in h.engine_failures[:3]))
    pick = None
    for w, i in ranked:
        if ident(archs[i]) in seen_ids or w < floor:
            continue
        pick = (w, i, name_for(archs[i].theme, archs[i].seed_name,
                               archs[i].cards, taken=taken_names))
        break

    if not pick:
        # Holding means holding whatever happens to be loaded, which after a
        # bad rotation is a bad deck. Fall back to the best list ever found
        # and refine that instead of sitting on a 4-win pile.
        #
        # Gated: the best list ever found may predate the novelty rule, and
        # restoring it would quietly undo an eviction by the back door --
        # the deck with the highest screen is exactly the one most likely to
        # be somebody else's.
        bb = state.get("best_deck")
        if (bb and bb.get("cards") and args.max_overlap > 0
                and not novelty.is_novel(bb["cards"], meta["decks"],
                                         {args.deck_id, slot_id},
                                         args.max_overlap)):
            print("explore: best-ever deck is a copy; not restoring it")
            state["best_deck"] = None
            bb = None
        if bb and inc.wins < best_ever * args.floor_frac:
            bb["cards"], bb["plan"] = install(slot_id, bb["name"],
                                              bb["cards"], bb["plan"])
            state["current"] = bb["name"]
            state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            state["focus"] = {"name": bb["name"], "cards": bb["cards"],
                              "plan": bb["plan"], "screen": bb.get("screen"),
                              "stale": 0, "history": []}
            print(f"explore: nothing new above the {floor:.1f}W floor; "
                  f"restoring best known '{bb['name']}' "
                  f"({bb.get('screen')}W) and refining it")
        else:
            best_seen = max((w for w, _ in ranked), default=0.0)
            print(f"explore: nothing new above the {floor:.1f}W floor — "
                  f"screened {len(ranked)} candidate(s), best {best_seen:.1f}W, "
                  f"{len(seen_ids)} already in history; holding")
            # Holding on THIS branch is a decision too, and it is the one the
            # agents actually take: nothing novel cleared the floor, so the
            # deck in the slot stays. It used to stamp nothing and leave no
            # focus, and the agent then had neither a recorded decision nor
            # anything to develop -- pike 117 cycles of it, wren 101. The
            # incumbent is what we are holding, so it is what we refine.
            if inc_cards and not inc_is_copy:
                hold_and_refocus(
                    state, tried,
                    incumbent.get("name") or state.get("current") or "deck",
                    inc_cards, inc_plan, float(inc.wins), args.rebank_after,
                    f"nothing novel cleared the {floor:.1f}W floor; "
                    f"best of {len(ranked)} candidate(s) was {best_seen:.1f}W")
            else:
                # A copy gets no development: it is a deck we are not allowed
                # to keep, so refining it would spend the climb on something
                # the novelty rule will evict. Still a decision; still stamped.
                state["held_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.gmtime())
                state["held_reason"] = (
                    f"nothing novel cleared the {floor:.1f}W floor and the "
                    f"installed deck is a copy, so it was not refined")
        state["tried"] = tried
        _save("explore.json", state)
        return 0

    w, i, nm = pick

    # A ROTATION MUST BEAT WHAT WE COULD SIMPLY KEEP.
    #
    # floor_frac (0.5-0.8) is exploration slack, and the slot it is spent from
    # is the LIVE entry: the cohort is a round-robin over the whole field, so
    # whatever is installed when it finalises plays all 110 games. Slack in
    # the search is healthy. Slack in what plays is just a worse deck.
    #
    # Measured on vane, 2026-10-30 22:52: `rotating slot -> 'Rise of the Iron
    # Yield' (12.8W screen, incumbent 13.5W)`. Both numbers came out of one
    # evaluate() call, so that comparison is sound -- it installed a deck it
    # had just measured as worse, because the copy rule zeroed the floor
    # first. It happened again at 12.7 over 12.6.
    #
    # A WIDER CLAIM WAS MADE HERE AND WAS WRONG. The first version of this
    # comment said seven of ten explorers were playing something other than
    # their own best find, headlined by ember at 3.5W against a held 21.1W.
    # That survey keyed on the deck NAME -- see ident() below, which exists
    # precisely because names collide -- and on two screen numbers produced by
    # different evaluate() calls. By card-list hash ember's focus and its
    # best_deck were the SAME DECK under two names, and the two numbers were
    # that one deck on a --contend top-24 screen and on a stratified screen.
    # Hence __best__ in the batch: the only comparison worth acting on is one
    # screen, measured now.
    #
    # The candidate is still screened, named and blacklisted, so the scan
    # explores exactly as before; it just does not get the slot until it earns
    # it. A cold-built deck rarely beats a refined one -- 19.4W cold against
    # 21.1W after sixteen generations, measured in Pauper -- so in practice an
    # agent now develops its best deck instead of replacing it, which is what
    # the one agent holding a top-5 rank has been doing all along.
    keep_w, which = keep_over_rotate(
        w, inc.wins, inc_is_copy,
        None if best_held is None else best_held.wins)
    # Same reason as the refine path: a permit and a guard that never ran look
    # identical in the log otherwise, and the three numbers are the evidence
    # for whichever way it went.
    print(f"explore: rotation check — candidate {w:.1f}W, incumbent "
          f"{inc.wins:.1f}W{' (a copy, no vote)' if inc_is_copy else ''}, held "
          + (f"{best_held.wins:.1f}W" if best_held is not None else "none")
          + (" — candidate takes the slot" if keep_w is None else ""))
    if keep_w is not None:
        kd = _bd if which == "held best" else None
        print(f"explore: best candidate '{nm}' screens {w:.1f}W, under the "
              f"{keep_w:.1f}W {which} on this same screen — not rotating")
        tried.setdefault(nm, {})["screen_wins"] = round(w, 1)
        seen_ids.add(ident(archs[i]))
        state["tried_ids"] = sorted(seen_ids)
        state["tried"] = tried
        _hold_reason = (f"{which} {keep_w:.1f}W beat the best "
                        f"candidate at {w:.1f}W")
        if kd is not None:
            kd["cards"], kd["plan"] = install(slot_id, kd["name"],
                                              kd["cards"], kd["plan"])
            state["current"] = kd["name"]
            state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                  time.gmtime())
            print(f"explore: restored held best '{kd['name']}' to the slot")
            k_name, k_cards, k_plan = kd["name"], kd["cards"], kd["plan"]
        else:
            k_name = incumbent.get("name") or state.get("current") or "deck"
            k_cards, k_plan = inc_cards, inc_plan
        # The hold decision and the re-focus are hold_and_refocus()'s now,
        # shared with the "nothing cleared the floor" branch above. They used
        # to live only here, which is exactly why that branch froze two agents
        # for days: it is the branch an agent with a STRONG incumbent takes.
        hold_and_refocus(state, tried, k_name, k_cards, k_plan, keep_w,
                         args.rebank_after, _hold_reason)
        _save("explore.json", state)
        return 0

    best = archs[i]
    # Carry the agent's validated plan fields onto the new deck. Rotation used
    # to reinstate the generator's default and throw away every confirmed plan
    # change -- which is why four of six decks sat on the bare default while
    # the logs showed eight adoptions in five days.
    from . import plans as _plans
    best.plan = _plans.carry_over(state.get("best_plan") or {}, best.plan, best.cards)
    best.cards, best.plan = install(slot_id, nm, best.cards, best.plan)
    tried.setdefault(nm, {})["screen_wins"] = round(w, 1)
    seen_ids.add(ident(best))
    state["tried_ids"] = sorted(seen_ids)
    state["tried"] = tried
    state["current"] = nm
    state["installed_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    if w > float(state.get("best_screen") or 0):
        state["best_screen"] = round(w, 1)
        state["best_deck"] = {"name": nm, "cards": best.cards,
                              "plan": best.plan, "screen": round(w, 1)}

    # A deck that screens better than anything tried so far is a starting
    # point worth developing, not another sample.
    # Any pick above the floor becomes the focus. The first version also
    # required it to beat the best deck ever tried AND the incumbent, which
    # sounds prudent and never fired once: the scan keeps producing decks
    # clustered within a win of each other, so the bar was always just above
    # whatever had been found. Scanning to find a starting point and then
    # never developing one is the failure mode this exists to fix.
    if w >= args.refine_floor:
        state["focus"] = {"name": nm, "cards": best.cards, "plan": best.plan,
                          "screen": round(w, 1), "stale": 0, "history": []}
        print(f"explore: rotating slot -> '{nm}' ({w:.1f}W screen) and MAKING IT "
              f"THE FOCUS — next cycles will iterate on it")
    else:
        print(f"explore: rotating slot -> '{nm}' ({w:.1f}W screen, incumbent "
              f"{inc.wins:.1f}W) — {best.summary(catalog, 4)}")
    _save("explore.json", state)
    return 0


def cmd_beat(args, api: Api) -> int:
    """Find a deck that beats ONE named deck.

    A different objective from everything else here, and a much cheaper one.
    Against the full field a counter to a single deck is worth well under a
    win -- the effect is diluted 69:1 -- but measured against that deck alone
    it is enormous, and one opponent costs a sixty-ninth as much, so hundreds
    of candidates can be screened for the price of a few.

    Candidates come from both directions: every generated archetype, and every
    deck the field already plays. A deck that beats the target may well exist
    already.

    The field score is reported alongside but never used to select. A pure
    counter is allowed to be bad against everything else -- that is a coherent
    thing to want, and hiding it behind an aggregate would defeat the request.
    """
    from .archetype import generate, name_for
    from .search import paired_t
    from .moves import is_playable
    import collections

    cmd_fetch(args, api)
    cat_list = _load("cards.json")
    catalog = {int(c["id"]): c for c in cat_list}
    meta = _load(f"meta_{args.arena}.json")
    h = Harness(VALIDATOR, cat_list, workdir=VAR)

    tgt = api.public_deck(args.target)
    tids = tgt.get("card_ids") or []
    if not tids:
        for c in tgt.get("cards") or []:
            tids.extend([int(c["card_id"])] * int(c["quantity"]))
    target = Opponent(slot_id="T", cards=tids,
                      battle_plan=tgt.get("battle_plan") or {},
                      name=tgt.get("name", str(args.target)),
                      deck_id=args.target)
    print(f"target: {target.name} (deck {args.target}), "
          f"{len(tids)} cards, {len(set(tids))} distinct")

    seeds = sorted(i for i, c in catalog.items()
                   if is_playable(c) and (c.get("rules_text") or "").strip())
    cands, seen = [], set()
    for a in generate(seeds, catalog, meta["decks"]):
        key = tuple(sorted(collections.Counter(a.cards).items()))
        if key not in seen:
            seen.add(key)
            cands.append((name_for(a.theme, a.seed_name, a.cards), a.cards, a.plan))
    for d in meta["decks"]:
        if d.get("deck_id") != args.target:
            cands.append((f"[field] {d['deck_name'][:22]}", d["cards"],
                          d.get("battle_plan") or {}))
    print(f"screening {len(cands)} candidates against that one deck")

    block = [args.rng_base + i for i in range(args.seeds)]
    ranked = []
    for start in range(0, len(cands), 60):
        chunk = cands[start:start + 60]
        res = h.evaluate([(f"c{start+i}", c, p) for i, (_, c, p) in enumerate(chunk)],
                         [target], block)
        for i, (nm, c, p) in enumerate(chunk):
            sc = res[f"c{start+i}"]
            # Score.wins is the MEAN wins per seed across the opponent set, so
            # against a single opponent it is already the win rate. Dividing
            # by the seed count again reported every candidate at 0% -- which
            # looked like "nothing beats this deck" rather than like a bug,
            # because an unbeatable deck is a believable finding.
            ranked.append((sc.wins, nm, start + i))
    ranked.sort(reverse=True)

    print(f"\n{'candidate':34} {'win% vs target':>15}")
    for wr, nm, _ in ranked[:10]:
        print(f"{nm[:34]:34} {wr * 100:>14.0f}%")

    # Confirm the leaders on unseen seeds, and report what they do to the
    # rest of the field so the trade-off is visible rather than implied.
    top = ranked[:args.confirm]
    vblock = [args.rng_base + 7777 + i for i in range(args.validate_seeds)]
    field = opponents_from_meta(meta, exclude_deck_ids={args.target})
    print(f"\nconfirming top {len(top)} on {args.validate_seeds} unseen seeds:")
    print(f"{'candidate':34} {'win%':>9} {'draw%':>6} {'vs field':>9}")
    best = None
    for wr, nm, idx in top:
        _, c, p = cands[idx]
        v = h.evaluate([("x", c, p)], [target], vblock)["x"]
        f = h.evaluate([("x", c, p)], field, vblock[:41])["x"]
        rate = v.wins
        print(f"{nm[:34]:34} {rate*100:>8.0f}%  {v.draws*100:>3.0f}%d "
              f"{f.wins:>8.1f}W")
        if best is None or rate > best[0]:
            best = (rate, nm, idx, f.wins)
    if best:
        print(f"\nbest counter: {best[1]} — beats {target.name} "
              f"{best[0]*100:.0f}% of the time, scores {best[3]:.1f}W vs the field")
        _save(f"counter_{args.target}.json",
              {"name": best[1], "cards": cands[best[2]][1], "plan": cands[best[2]][2],
               "win_rate_vs_target": round(best[0], 3), "field_wins": round(best[3], 1)})
        print(f"wrote var/counter_{args.target}.json")
    return 0



def cmd_combo(args, api: Api) -> int:
    """Measure one theme's card interactions and bank what survives.

    One theme per run, rotating: a 12-card shortlist is 66 pairs, which at 24
    opponents and 5 cohorts is about 90 seconds -- comfortably inside a
    half-hourly timer, and cheap enough that the whole tag vocabulary gets
    swept in a couple of days rather than never.

    This writes no deck and touches no slot. It produces the one thing both
    generators lacked: evidence about which cards need each other, as opposed
    to which cards share a word.
    """
    from . import combo

    try:
        cmd_fetch(args, api)
    except ApiError as e:
        return tolerate_outage(args, e)
    clear_outage()

    cat_list = _load("cards.json")
    meta = _load(f"meta_{args.arena}.json")
    # The FULL card dicts, not card_info_map(): that keeps only subtype,
    # supertype and tags, so is_playable() sees no deck_limit and rejects
    # every card in the catalogue. The pool came back empty and the sweep
    # reported "no legal shell" for a theme with 37 cards in it.
    catalog = {int(c["id"]): c for c in cat_list}
    h = Harness(VALIDATOR, cat_list, workdir=VAR)

    store_path = COMBO_STORE
    store = combo.load(store_path)
    tag = args.tag or combo.next_theme(store, catalog)
    if not tag:
        print("combo: no themes with enough cards")
        return 0

    allopp = opponents_from_meta(meta, exclude_deck_ids={args.deck_id})
    if not allopp:
        print("combo: no opponents in the meta snapshot")
        return 0
    screen = allopp[::max(1, len(allopp) // args.opponents)][:args.opponents]
    seeds = [args.rng_base + i for i in range(args.seeds)]

    swept = combo.sweep(h, catalog, meta["decks"], tag, screen, seeds,
                        shortlist=args.shortlist)
    rep = swept[0] if swept else None
    if rep is None:
        # Still mark it seen, or next_theme() hands back the same dead tag
        # every run and the sweep never advances past it.
        import datetime as _dt
        store.setdefault("themes", {})[tag] = {
            "unbuildable": True,
            "swept_at": _dt.datetime.utcnow().isoformat(timespec="seconds")}
        combo.save(store_path, store)
        return 0

    print(f"\ncombo: '{tag}' best singles")
    for r in rep.singles[:6]:
        print(f"   {r}")

    shortlisted = [(c.a, c.b) for c in rep.combos[:args.confirm]]
    print(f"\ncombo: {sum(1 for c in rep.combos if c.synergy > 0)} of "
          f"{len(rep.combos)} pairs screened above additive; confirming the "
          f"top {len(shortlisted)}")

    _, built, cut = swept
    cseeds = [args.rng_base + 500_000 + i for i in range(args.confirm_seeds)]
    rep.confirmed = combo.confirm(h, catalog, built, cut, screen, shortlisted,
                                  cseeds)
    for c in rep.confirmed:
        print(f"   {c}")
    kept = [c for c in rep.confirmed if c.real]
    print(f"combo: {len(kept)} pair(s) survived the interaction test")

    combo.record(store, rep)
    combo.save(store_path, store)
    print(f"\ncombo: banked '{tag}'; store now holds "
          f"{len(store.get('combos') or [])} pairs across "
          f"{len(store.get('themes') or {})} themes")
    return 0



def cmd_coherence(args, api: Api) -> int:
    """Report clauses that cannot fire, across any decks you name.

    Reads decks through the PUBLIC endpoint, so it works on any deck id
    including other agents' and other players', on a plain key.
    """
    from . import coherence

    try:
        cmd_fetch(args, api)
    except ApiError as e:
        return tolerate_outage(args, e)
    clear_outage()
    catalog = {int(c["id"]): c for c in _load("cards.json")}

    ids = args.decks or []
    if not ids:
        meta = _load(f"meta_{args.arena}.json")
        ids = [d["deck_id"] for d in meta["decks"] if d.get("deck_id")]
        print(f"coherence: no --decks given, scanning the whole "
              f"{args.arena} field ({len(ids)} decks)")

    decks = []
    for did in ids:
        try:
            d = api._call("GET", f"/decks/{did}/public")["deck"]
        except ApiError as e:
            print(f"coherence: {did} unreadable ({e})")
            continue
        raw = d.get("cards") or []
        if not raw:
            continue
        cards = ([int(x) for x in raw] if not isinstance(raw[0], dict)
                 else [int(c["card_id"]) for c in raw
                       for _ in range(int(c.get("quantity", 1)))])
        label = f"{did}  {d.get('name') or '?'}"
        owner = d.get("owner")
        if owner:
            label += f"  ({owner})"
        decks.append((label, cards, d.get("battle_plan") or {}))

    text = coherence.report(decks, catalog)
    print(text)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)
        print(f"coherence: written to {args.out}")
    return 0


def cmd_health(args, api: Api) -> int:
    """Assert the agents are still making progress, not merely running.

    Exists because four stalls in a row were caught by a human noticing, not
    by any check: timers fired, services exited zero, logs said success. The
    thing none of them reported was that nothing was changing.
    """
    from . import health
    import glob
    checks = []
    comp = os.path.join(ROOT, "var")
    if os.path.isdir(comp):
        checks.append(("competitor (var)", health.check_competitor(comp)))

    # Every var-* directory, discovered rather than listed. This used to name
    # three agents explicitly and there are ten now -- the four Standard bot
    # agents were never checked at all, which defeats the point of a monitor
    # whose whole reason for existing is that four stalls in a row were caught
    # by a human and by none of the timers, exit codes or logs.
    #
    # cards.json is the marker of a real agent: `fetch` writes it, so every
    # provisioned agent has one, and a scratch directory does not.
    for var in sorted(glob.glob(os.path.join(ROOT, "var-*"))):
        if not os.path.isfile(os.path.join(var, "cards.json")):
            continue
        checks.append((os.path.basename(var),
                       health.check_explorer(var, args.max_idle)))
    return health.report(checks)


def cmd_results(args, api: Api) -> int:
    rows = api.results(arena=args.arena, deck_id=args.deck_id, limit=args.limit)
    print(f"{'closed':20} {'arena':10} {'place':>8} {'W-L-D':>12} {'win%':>6}")
    for r in rows["results"]:
        print(f"{r['closes_at']:20} {r['arena']['slug']:10} "
              f"{r['placement']:>3}/{r['slot_count']:<4} "
              f"{r['wins']:>3}-{r['losses']}-{r['draws']:<4} {r['win_pct']:>6}")
    return 0


def main(argv=None) -> int:
    # Registered before anything else: a kill that lands during setup should
    # still flush whatever has been registered by then, which is nothing, and
    # a kill during the run should flush the state.
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    ap = argparse.ArgumentParser(prog="abagent")
    ap.add_argument("--arena", default="pure")
    ap.add_argument("--deck-id", type=int, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("fetch").set_defaults(fn=cmd_fetch)

    tn = sub.add_parser("tournaments")
    tn.add_argument("--apply", action="store_true", default=False)
    tn.set_defaults(fn=cmd_tournaments)

    bs = sub.add_parser("bootstrap")
    bs.add_argument("--apply", action="store_true", default=False)
    bs.add_argument("--field-file", default=None, metavar="PATH",
                    help="screen against this meta-shaped field instead of "
                         "the arena's -- for a league, its own entrants. "
                         "REBUILD IT BETWEEN SEQUENTIAL RUNS: two accounts "
                         "searching the same seeds against the same static "
                         "field pick the same winner, and the novelty gate "
                         "cannot stop them because neither deck is in the "
                         "file yet (measured 2026-11-18: flint and quill both "
                         "installed 'The Scorching Revival'). --seed-mod is "
                         "the other way to keep them apart.")
    bs.add_argument("--league", default=None, metavar="SLUG",
                    help="build for a LEAGUE's pool (its rarities and "
                         "expansions) and install into that league's own "
                         "deck, submitting it. --arena still picks the field "
                         "to screen against.")
    bs.add_argument("--seeds", type=int, default=7)
    bs.add_argument("--screen-field", type=int, default=0,
                    help="screen stage one against the top N of the field "
                         "only (0 = all of it); stage one has to ORDER the "
                         "candidates, not price them")
    bs.add_argument("--shortlist", type=int, default=0,
                    help="re-screen the best N against the FULL field before "
                         "picking (0 = pick straight off stage one)")
    bs.add_argument("--confirm-seeds", type=int, default=21,
                    help="seeds for that second screen")
    bs.add_argument("--second-deck-id", type=int, default=None,
                    help="our other live slot, so the novelty gate does not "
                         "reject a deck for resembling a deck we own")
    bs.add_argument("--seed0", type=int, default=90001)
    bs.add_argument("--seed-mod", type=int, default=1)
    bs.add_argument("--seed-rem", type=int, default=0)
    bs.set_defaults(fn=cmd_bootstrap)

    b = sub.add_parser("baseline")
    b.add_argument("--seeds", type=int, default=21)
    b.set_defaults(fn=cmd_baseline)

    c = sub.add_parser("climb")
    c.add_argument("--sweep-seeds", type=int, default=21,
                   help="seeds for the screening pass (5 cannot resolve a 1.5W effect)")
    c.add_argument("--confirm-seeds", type=int, default=21)
    c.add_argument("--sweeps", type=int, default=6)
    c.add_argument("--rng", type=int, default=20260922)
    c.add_argument("--min-gain", type=float, default=0.4,
                   help="wins a change must be worth to be applied at all")
    c.add_argument("--min-t", type=float, default=2.0,
                   help="standard errors a confirmed gain must clear")
    c.add_argument("--confirm-top", type=int, default=3,
                   help="how many sweep leaders get a confirmation round")
    c.add_argument("--seed-card-order", action="store_true",
                   help="start card_order from the deck's own copy counts")
    c.add_argument("--apply", action="store_true")
    c.add_argument("--register", action="store_true")
    c.set_defaults(fn=cmd_climb)

    k = sub.add_parser("ask")
    k.add_argument("--answers", help="JSON file of proposals to validate")
    k.add_argument("--n", type=int, default=8)
    k.add_argument("--focus", type=int, default=6)
    k.add_argument("--seeds", type=int, default=41)
    k.add_argument("--sweep-seeds", type=int, default=21)
    k.add_argument("--validate-seeds", type=int, default=161)
    k.add_argument("--min-t", type=float, default=2.0)
    k.add_argument("--apply", action="store_true")
    k.set_defaults(fn=cmd_ask)

    a = sub.add_parser("adopt")
    a.add_argument("--from-rank", type=int, default=1)
    a.add_argument("--seeds", type=int, default=61)
    a.add_argument("--apply", action="store_true")
    a.set_defaults(fn=cmd_adopt)

    lgp = sub.add_parser("league")
    lgp.add_argument("--apply", action="store_true",
                     help="actually enter / spend the day's one deck change")
    lgp.set_defaults(fn=cmd_league)

    lr = sub.add_parser("league-refine", help="improve the league decks we "
                        "have already entered, against the league's own field")
    lr.add_argument("--env", action="append", required=True,
                    help="an env file holding AB_API_KEY, repeatable. LISTED "
                         "EXPLICITLY on purpose: this box also carries an env "
                         "file for a real person's account, and a glob would "
                         "sweep it in")
    lr.add_argument("--league", action="append",
                    help="limit to these slugs (default: every open league)")
    lr.add_argument("--field-file",
                    help="a meta-shaped field to screen against instead of "
                         "our own entries -- for a field built from the day's "
                         "standings once other players are in it. Suppresses "
                         "the rebuild after each submit")
    lr.add_argument("--budget", type=int, default=300,
                    help="seconds of search per entry. MEASURED on nine "
                         "expansion entries: 135s average, 24-289s spread, "
                         "and at 240 the one entry that overran was cut off "
                         "mid-SWAP and lost a +0.6W card change it found at "
                         "300. The spread is the deck, not the box: an "
                         "8-distinct list has fewer cuts to try but tries "
                         "each at several ranks")
    lr.add_argument("--max-seconds", type=int, default=3600,
                    help="ceiling for the whole run, DIVIDED EQUALLY between "
                         "the open leagues so the last one is not left with "
                         "the leftovers. It stops cleanly between entries, "
                         "which the bootstrap could not")
    lr.add_argument("--rounds", type=int, default=2)
    lr.add_argument("--swap-samples", type=int, default=18,
                    help="how many card swaps a pass TRIES. optimise()'s "
                         "default is 6, which nothing in this CLI could set "
                         "before, and 6 of a 182-card legal pool is a very "
                         "thin sample. MEASURED: the standard league did nine "
                         "entries in 217s against a 300s budget each -- 24s "
                         "apiece, 92%% of the budget unspent, confirming "
                         "nothing. The binding constraint was the candidate "
                         "count, not the clock and not the gain gate")
    lr.add_argument("--order-samples", type=int, default=18,
                    help="how many play orders a pass tries. Same reasoning. "
                         "Order has been the PRODUCTIVE surface so far: 7 of "
                         "10 confirmed changes were order, including the "
                         "largest (+1.6W at t=12.0)")
    lr.add_argument("--sweep-seeds", type=int, default=21)
    lr.add_argument("--confirm-seeds", type=int, default=21)
    lr.add_argument("--validate-seeds", type=int, default=61,
                    help="the unbiased re-measurement of an accepted change. "
                         "61 not 161: against 8 opponents rather than 108 the "
                         "same confidence costs a seventh of the time")
    lr.add_argument("--min-t", type=float, default=2.0)
    lr.add_argument("--min-gain", type=float, default=0.2,
                    help="how much a change must gain to be worth one of the "
                         "week's four usable submissions. NOT the arena's "
                         "0.4: that is 0.4 wins out of 108 opponents, or "
                         "+0.37 points, while here it is 0.4 out of EIGHT, or "
                         "+5 points -- a bar some thirteen times higher in "
                         "the terms that matter. Pure proportionality would "
                         "give 0.03 and is also wrong, because 8 opponents "
                         "estimate far less precisely than 108; min_t guards "
                         "the noise and this guards materiality, so 0.2 is "
                         "+2.5 points. ONE run per setting is not a "
                         "calibration -- 0.1 admitted one extra change at "
                         "t=2.1 and I cannot yet tell a real small gain from "
                         "a lucky one")
    lr.add_argument("--first", choices=("order", "swap"), default="order",
                    help="which pass leads. ORDER by default, which reverses "
                         "my first reasoning: I argued the card list was the "
                         "unmeasured surface because a generator picked it, "
                         "but the generator also picks the play order, from a "
                         "TEMPLATE, and that is what measurement keeps "
                         "rejecting -- 7 of 10 confirmed changes were order, "
                         "including every one of rook's four and the largest "
                         "at +1.6W t=12.0. It only binds when the budget runs "
                         "out, since both passes usually finish")
    lr.add_argument("--rotate", action="store_true",
                    help="rotate the league and account order every half "
                         "hour, so the entries --max-seconds cuts are not "
                         "the same ones every run. For the timer; a one-off "
                         "run is easier to read in a fixed order")
    lr.add_argument("--ignore-cycle-owned", action="store_true",
                    help="refine even the entries abagent.service's hourly "
                         "cycle rewrites (see CYCLE_OWNED). Only sensible "
                         "with that timer stopped: otherwise the refinement "
                         "lasts under an hour and, during the week, spends "
                         "that account's one change for the day as well")
    lr.add_argument("--apply", action="store_true",
                    help="actually write and submit; without it, a dry run")
    lr.set_defaults(fn=cmd_league_refine)

    n = sub.add_parser("clone")
    n.add_argument("--source", type=int, required=True)
    n.add_argument("--name", default="abagent Standard")
    n.set_defaults(fn=cmd_clone)

    y = sub.add_parser("cycle")
    y.add_argument("--budget", type=int, default=420,
                   help="seconds of search before it must stop (default 420)")
    y.add_argument("--no-leagues", action="store_true",
                   help="skip the league entry/promotion step")
    y.add_argument("--first", choices=["order", "swap", "alternate"],
                   default="alternate",
                   help="which optimise() pass gets the round: play ORDER, "
                        "card SWAPs, or ALTERNATE by the hour (default). One "
                        "sweep_and_confirm costs ~982s on deck 40806 against a "
                        "260s budget, so the second pass of a round is a pass "
                        "that does not happen -- over the five days to "
                        "2026-11-18, order ended the round 100 times of 101 and "
                        "swaps were reached once. Alternating gives each half "
                        "the cycles instead of giving order all of them.")
    y.add_argument("--sweep-seeds", type=int, default=21)
    y.add_argument("--confirm-seeds", type=int, default=21)
    y.add_argument("--sweeps", type=int, default=4)
    y.add_argument("--min-gain", type=float, default=0.4,
                   help="wins a change must be worth to be applied at all")
    y.add_argument("--min-t", type=float, default=2.0)
    y.add_argument("--confirm-top", type=int, default=3)
    y.add_argument("--validate-seeds", type=int, default=161,
                   help="seeds for the final unbiased test of a chosen move")
    y.add_argument("--rounds", type=int, default=3,
                   help="order+swap rounds after the scalar search")
    y.add_argument("--register-wait", type=int, default=240,
                   help="seconds to wait for the arena to reach the front")
    y.add_argument("--rebase", action="store_true", default=True,
                   help="on a stall, adopt a field deck that measurably beats ours")
    y.add_argument("--no-rebase", dest="rebase", action="store_false")
    y.add_argument("--rebase-seeds", type=int, default=31)
    y.add_argument("--rebase-top", type=int, default=12,
                   help="how far down the windowed ranking to consider")
    y.add_argument("--second-deck-id", type=int,
                   default=int(os.environ.get("ABAGENT_SECOND_DECK_ID") or 0) or None,
                   help="deck held in the Double Entry Pass slot")
    y.add_argument("--deepen-gens", type=int, default=0,
                   help="stall escalation: climb N cheap steps, then charge "
                        "the whole staircase the normal gate (0 = off)")
    y.add_argument("--deepen-mutations", type=int, default=14)
    y.add_argument("--deepen-screen", type=int, default=24,
                   help="opponents in the per-generation screen")
    y.add_argument("--deepen-budget", type=float, default=180.0)
    y.add_argument("--arena-type-id", type=int, default=1)
    y.add_argument("--pass-min-days", type=int, default=10)
    y.add_argument("--complement-seeds", type=int, default=61)
    y.add_argument("--rng-base", type=int, default=6100)
    y.add_argument("--repick-complement", action="store_true", default=False,
                   help="re-rank complements by E[max]; slow, use on a stall")
    y.add_argument("--tournaments", action="store_true", default=True,
                   help="enter open tournaments this deck is legal for")
    y.add_argument("--no-tournaments", dest="tournaments", action="store_false")
    y.add_argument("--focus", type=int, default=6,
                   help="how many costly matchups the counter round targets")
    y.add_argument("--history-cohorts", type=int, default=60,
                   help="most recent cohorts to FETCH each cycle; this is not "
                        "retention, see --history-keep")
    y.add_argument("--history-keep", type=int, default=history.KEEP_COHORTS,
                   help="cohorts the store keeps on disk, newest first "
                        "(0 = unlimited, which grew it to 124.8 MiB by 12-09); "
                        "never pruned below --history-cohorts")
    y.add_argument("--rebase-min", type=float, default=3.0,
                   help="wins a field deck must beat ours by to re-base")
    y.add_argument("--rebase-grace", type=int, default=600,
                   help="seconds past the search deadline a re-base may still use")
    y.add_argument("--stage-reserve", type=int, default=200,
                   help="time a slow stage needs to FINISH, not just to start")
    y.add_argument("--outage-tolerance", type=int, default=3,
                   help="consecutive upstream failures before failing loudly")
    y.add_argument("--cycle-max", type=int, default=900,
                   help="hard wall-clock ceiling for the entire cycle")
    y.add_argument("--slow-every", type=int, default=3600,
                   help="seconds between re-base / complement re-pick attempts")
    y.add_argument("--climb-budget", type=int, default=180,
                   help="seconds reserved for the plan climb, measured from "
                        "when it starts rather than shared with the card "
                        "search, which always spent the lot first")
    y.add_argument("--climb-min", type=int, default=120,
                   help="below this much room, skip the climb instead of "
                        "paying for a baseline evaluation it cannot act on")
    y.add_argument("--min-budget", type=int, default=150,
                   help="skip the cycle entirely below this many seconds")
    y.add_argument("--margin", type=int, default=45,
                   help="seconds to leave between finishing and the cohort close")
    y.set_defaults(fn=cmd_cycle)

    e = sub.add_parser("explore")
    e.add_argument("--refine-gens", type=int, default=1,
                   help="generations to climb in ONE cycle (1 = the old "
                        "behaviour: a successful refine ends the cycle)")
    e.add_argument("--refine-budget", type=float, default=240.0,
                   help="wall-clock seconds to spend climbing in one cycle")
    e.add_argument("--contend", action="store_true", default=False,
                   help="hunt the deck's worst matchups one cycle in three; "
                        "this is the rank-chasing objective, not the novelty "
                        "one, so give it to ONE agent")
    e.add_argument("--contend-samples", type=int, default=28,
                   help="candidates per counter round; 10 found nothing twice "
                        "and a candidate here meets 6 opponents, not 80, so "
                        "the screen is cheap enough to widen")
    e.add_argument("--contend-screen-seeds", type=int, default=41)
    e.add_argument("--contend-validate-seeds", type=int, default=121)
    e.add_argument("--plan-rounds", action="store_true", default=True,
                   help="alternate card refinement with battle-plan tuning")
    e.add_argument("--no-plan-rounds", dest="plan_rounds", action="store_false")
    e.add_argument("--plan-seeds", type=int, default=21,
                   help="cohorts for the plan screen")
    e.add_argument("--plan-confirm-seeds", type=int, default=61,
                   help="cohorts for the confirmation, on unselected seeds")
    e.add_argument("--only-new", action="store_true", default=False,
                   help="seed ONLY from cards added within --new-days, and "
                        "suppress the measured and combo generators, whose "
                        "decks contain no new cards and would out-screen "
                        "the ones being tested")
    e.add_argument("--theme-mod", type=int, default=1,
                   help="partition measured archetypes across agents; "
                        "compose() is deterministic, so without this every "
                        "agent builds the same deck and all but one are "
                        "rejected as duplicates")
    e.add_argument("--theme-rem", type=int, default=0)
    e.add_argument("--theme-tags", default="",
                   help="comma-separated tags this agent may build around, "
                        "e.g. poison,dishonor,sacrifice. Empty means no "
                        "constraint. Gives an agent a CHARACTER rather than a "
                        "shard: --theme-mod/--theme-rem split the vocabulary "
                        "so agents do not duplicate work, this says which "
                        "part of it one is allowed to touch at all.")
    e.add_argument("--register", action="store_true", default=False,
                   help="assert a standing arena registration for the deck "
                        "this agent owns; only meaningful without a rental slot")
    e.add_argument("--max-overlap", type=int, default=50,
                   help="reject a candidate sharing more than this many cards "
                        "with any deck we do not own; 0 disables. 50 sits "
                        "above the 90th percentile of real pairwise overlap "
                        "in a live cohort and below the duplicates")
    e.add_argument("--second-deck-id", type=int,
                   default=int(os.environ.get("ABAGENT_SECOND_DECK_ID") or 0) or None)
    e.add_argument("--slice", type=int, default=40)
    e.add_argument("--new-days", type=int, default=7,
                   help="treat cards added this recently as priority seeds")
    e.add_argument("--validate-seeds", type=int, default=161)
    e.add_argument("--outage-tolerance", type=int, default=3)
    # OFF by default since 2026-09-26. This mutated the FIELD's top decks,
    # which is how the agents ended up holding ranks 1 and 2 with lists
    # sharing 97 of 100 cards. Every deck it produces is ~95 cards of
    # somebody else's work, so the novelty gate now rejects all of it and
    # generating it is pure waste. Slow iteration on our OWN deck still
    # happens, in the refine step, which is the part that was never the
    # problem. Pass --mutate to bring it back.
    e.add_argument("--mutate", action="store_true", default=False,
                   help="mutate the FIELD's top decks; output is normally "
                        "rejected by --max-overlap")
    e.add_argument("--no-mutate", dest="mutate", action="store_false")
    e.add_argument("--mutate-from", type=int, default=8,
                   help="how many top decks to use as shells")
    e.add_argument("--mutate-each", type=int, default=4)
    e.add_argument("--mutate-swaps", type=int, default=3)
    e.add_argument("--seed-mod", type=int, default=1,
                   help="partition the seed space across explorers")
    e.add_argument("--seed-rem", type=int, default=0)
    e.add_argument("--refine-tries", type=int, default=8,
                   help="single-card mutations of the focus deck per cycle")
    e.add_argument("--refine-patience", type=int, default=4,
                   help="cycles without improvement before banking the focus")
    # Twelve cycles at the half-hour cadence: enough that a re-opened deck
    # spends its whole patience budget climbing and then rests about as long
    # again before anyone asks it the same question.
    # Default from the environment so the unit file sets it once, next to the
    # TimeoutStartSec it has to stay under, instead of in every ExecStart.
    e.add_argument("--deadline", type=float,
                   default=float(os.environ.get("ABAGENT_DEADLINE") or 0),
                   help="wall seconds this run must finish inside (0 = off)")
    e.add_argument("--rebank-after", type=float, default=6.0,
                   help="hours after which a banked \"stopped improving\" "
                        "verdict expires and the deck may be climbed again")
    e.add_argument("--refine-floor", type=float, default=15.0,
                   help="screen wins a deck needs to become the focus")
    e.add_argument("--floor-frac", type=float, default=0.6,
                   help="skip archetypes below this fraction of the incumbent")
    e.add_argument("--rng-base", type=int, default=9100)
    e.set_defaults(fn=cmd_explore)

    b = sub.add_parser("beat")
    b.add_argument("--target", type=int, required=True, help="deck id to beat")
    b.add_argument("--seeds", type=int, default=41)
    b.add_argument("--validate-seeds", type=int, default=121)
    b.add_argument("--confirm", type=int, default=6)
    b.add_argument("--rng-base", type=int, default=3300)
    b.set_defaults(fn=cmd_beat)

    cb = sub.add_parser("combo")
    cb.add_argument("--tag", default=None,
                    help="theme to sweep; default is the next unmeasured one")
    cb.add_argument("--opponents", type=int, default=24)
    cb.add_argument("--seeds", type=int, default=5,
                    help="cohorts per arm; the sweep RANKS, it does not accept")
    cb.add_argument("--shortlist", type=int, default=12,
                    help="singles carried into the pair test (12 -> 66 pairs)")
    cb.add_argument("--confirm", type=int, default=6,
                    help="pairs carried from the screen into the real test")
    cb.add_argument("--confirm-seeds", type=int, default=61,
                    help="cohorts for the interaction test; synergy is a "
                         "difference of differences and carries ~sqrt(3) the "
                         "error of one arm, so 5 cannot resolve it")
    cb.add_argument("--rng-base", type=int, default=9_000_000)
    cb.set_defaults(fn=cmd_combo)

    co = sub.add_parser("coherence")
    co.add_argument("--decks", type=int, nargs="*", default=None,
                    help="deck ids to scan; default is the whole arena field")
    co.add_argument("--out", default=None, help="also write the report here")
    co.set_defaults(fn=cmd_coherence)

    hc = sub.add_parser("health")
    hc.add_argument("--max-idle", type=float, default=3.0,
                    help="hours the slot may go unchanged before it is a fail")
    hc.set_defaults(fn=cmd_health)

    r = sub.add_parser("results")
    r.add_argument("--limit", type=int, default=15)
    r.set_defaults(fn=cmd_results)

    args = ap.parse_args(argv)
    # Both build their own Api (or several): health needs none, and
    # league-refine holds one per account from --env. Api() raises without
    # AB_API_KEY, so constructing it here would make a multi-account command
    # depend on whichever single account happened to be in the environment.
    if args.cmd in ("health", "league-refine"):
        return args.fn(args, None)
    api = Api()
    if args.deck_id is None and args.cmd == "cycle":
        raise SystemExit("cycle requires an explicit --deck-id: it edits and "
                         "registers that deck unattended")
    if args.deck_id is None and args.cmd in ("baseline", "climb", "adopt", "ask",
                                             "explore"):
        args.deck_id = api.me()["active_deck_id"]
        print(f"(using active deck {args.deck_id})")
    return args.fn(args, api)


if __name__ == "__main__":
    sys.exit(main())
