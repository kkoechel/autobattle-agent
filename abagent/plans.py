"""The battle plan: the whole strategy surface the engine exposes.

Every field is optional and omitted fields take engine defaults. Field names
and value sets come from the DeckUpdateRequest schema in api/openapi.json --
all three engines (Go, Python, JS) read the same keys.

Only 20 of the 70 decks in a live Standard cohort set a plan at all, but both
of the top two do, and both use play_priority=card_order. That is the first
thing worth testing.
"""
from __future__ import annotations

import random

# Ordered so coordinate descent touches the highest-leverage fields first.
# Each entry is (field, [candidate values]).
SCALAR_FIELDS: list[tuple[str, list]] = [
    ("play_priority", ["random", "cheapest", "costliest", "draw_order",
                       "card_order", "type_order", "tag_order"]),
    ("energy_hold", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]),
    ("energy_hold_scope", ["every_turn", "first_play", "first_spend"]),
    # 'weakest'/'strongest' compare HP and also filter the pool to HP-bearing
    # permanents only -- that filtering is a strategy change in itself, not
    # just a tiebreak.
    ("target_preference", ["random", "weakest", "strongest", "least_armor"]),
    ("self_target_preference", ["random", "weakest", "strongest", "least_armor"]),
    # For additional costs (sacrifice/utilise), 'weakest' means CHEAPEST when
    # choosing from a pile, not lowest HP.
    ("cost_preference", ["random", "weakest", "strongest", "least_armor"]),
    # v4.79 added "custom_order", which reads the discard_order list below.
    # An EMPTY discard_order under custom_order is not a strategy: every card
    # is unlisted, so every rank ties and the engine falls through to its
    # lowest-cost tiebreak -- i.e. "cheapest" under a second name. That is the
    # COMPANION_LIST trap documented further down, so custom_order is seeded
    # the same way card_order is.
    ("discard_priority", ["random", "cheapest", "costliest", "lowest_priority",
                          "custom_order"]),
    # v4.05. A gravecast card may be played from the discard pile, and this
    # decides whether the engine interleaves those plays with the hand, takes
    # one side first, or never uses the pile at all. Four of the field's decks
    # set it, including the one at rank 1 -- and our search did not know the
    # field existed, because the surface grew when gravecast shipped and
    # SCALAR_FIELDS did not.
    ("gravecast_policy", ["interleaved", "hand_first", "discard_first", "never"]),
    ("discard_gravecast_first", [True, False]),
    # v4.69, added 2026-11-16 with Ryan's go-ahead. Two optional booleans the
    # engine defaults to off.
    #
    # hold_removal_without_target: skip a card whose on_enter removal would
    # find nothing to destroy, and discard non-removal cards first at the hand
    # limit. Deck-gated below, like the gravecast pair -- a deck with no
    # on_enter removal cannot answer the question.
    #
    # They are listed at all because of what the gravecast comment above
    # records: the engine's surface grew and SCALAR_FIELDS did not, so the
    # search did not know the field existed while four of the field's decks,
    # including rank 1, were setting it. The cost is real -- two more fields
    # lengthen a sweep that is already the binding constraint on cycle time --
    # which is why they sit after everything with a measured effect.
    ("hold_removal_without_target", [True, False]),
    # v4.81, added 2026-12-01. The same idea as the line above, for on_enter
    # effects that TARGET rather than destroy -- damage to a tagged/random/
    # weakest creature, return, stun, mute, exile_tagged. Held while none of
    # them has an enemy target, at the hand limit like held removal.
    #
    # v4.82 narrowed BOTH holds a week later and the narrowing is why this is
    # worth testing rather than assuming: a card with a recurring trigger of
    # its own, a non-creature with an effect-bearing passive, or a creature
    # whose held effects are symmetric with its owner's pools empty too, is no
    # longer held. So the field now withholds strictly less than it used to,
    # and whether that is a gain is a question about the deck.
    ("hold_effects_without_target", [True, False]),
    # v4.80, added 2026-12-01. Keep a card in hand until its on_enter
    # pay-then bonus (utilize_and, sacrifice_and, pay_*_and, discard_and,
    # recycle_and, exile_discard_and, spend_counters_and, pay_and) and any
    # only_if on it can actually be paid. The card counts itself where the
    # ability allows. Deck-gated: 18 live cards carry such an ability and 9
    # carry an on_enter only_if, so most decks cannot answer the question.
    ("hold_until_payable", [True, False]),
    # v4.80. When the engine picks a permanent to utilize, prefer entries with
    # an ACTIVE on_self_utilized passive; cost_preference then picks among
    # them. Needs BOTH halves in the deck to mean anything -- something that
    # utilizes (168 live cards) AND something rewarded for being utilized (10)
    # -- so it is gated on the pair, not on either alone. A gate on one half
    # would have the sweep testing a field that cannot move.
    ("utilize_rewarded_first", [True, False]),
    ("prefer_new_names", [True, False]),
    # v4.78, added 2026-11-28. Under play_priority=card_order ONLY: move the
    # first Ancient Power Station (id 1) to the front of the hand while its
    # owner controls fewer than 3 non-destroyed APS. Outside card_order the
    # same lead is automatic since v4.77, so the field is a no-op there --
    # gated on both the plan and the deck below. A deck with no APS cannot
    # answer the question at all.
    ("aps_first", [True, False]),
    # Dead for these agents today -- every deck is built with champion_id
    # NULL -- but listed so the sweep covers them the moment one has a
    # champion, rather than silently never testing them again.
    ("champion_timing", ["asap", "hold"]),
    ("champion_energy_threshold", [0, 2, 4, 6]),
    # Only live once play_priority=card_order, which is why it sits last.
    # validate.go reserves energy for card_order[0] -- the single literal top
    # entry -- unless this is explicitly false, so the default is ON and
    # turning it off is the move worth testing. The live meta is split: the
    # #1 Standard deck sets it true, #2 sets it false.
    ("card_order_hold", [True, False]),
]

# Fields that only do anything when play_priority is set to match.
CONDITIONAL_ON_PLAY_PRIORITY = {
    "card_order": "card_order",
    "card_order_hold": "card_order",
    # v4.78: read only under card_order (automatic otherwise, since v4.77).
    "aps_first": "card_order",
    "type_order": "type_order",
    "tag_order": "tag_order",
}

DEFAULT_PLAN: dict = {}


# Fields that do nothing unless the DECK contains the relevant card type.
# Testing a dead field is not a null result about strategy, it is a null
# result about the deck, and reporting "no improvement" from one is the kind
# of non-finding this project has chased before.
def _deck_has_gravecast(cards, catalog) -> bool:
    import json as _json
    for cid in set(cards or []):
        ej = (catalog or {}).get(cid, {}).get("effects_json")
        if isinstance(ej, str):
            try:
                ej = _json.loads(ej)
            except ValueError:
                continue
        if ej and "gravecast" in _json.dumps(ej):
            return True
    return False


# v4.69's hold_removal_without_target only does anything when the deck holds a
# card whose on_enter trigger can destroy an enemy permanent. This walks the
# whole trigger, nested wrappers included, where the engine only counts
# TOP-LEVEL on_enter effects -- deliberately over-inclusive, because the cost
# of over-including is testing a field that turns out to be dead, while the
# cost of under-including is never testing a live one.
_ON_ENTER_REMOVAL = frozenset({
    "destroy_target", "kill_target", "destroy_random_tagged",
    "destroy_tagged", "destroy_all", "destroy_permanents_by_cost",
})


# v4.80's hold_until_payable waits for a pay-then bonus to become payable.
# These are the ability types the engine checks, from the handoff entry.
_ON_ENTER_PAY_THEN = frozenset({
    "utilize_and", "sacrifice_and", "pay_honor_and", "pay_life_and",
    "pay_shields_and", "discard_and", "recycle_and", "exile_discard_and",
    "spend_counters_and", "pay_and",
})

# v4.81's hold_effects_without_target waits for an enemy target for these.
_ON_ENTER_TARGETED = frozenset({
    "deal_damage_to_random_tagged", "deal_damage_to_tagged",
    "deal_damage_to_permanents_by_cost", "deal_damage_to_random_creature",
    "deal_damage_to_weakest_creature", "return_opponent_permanent",
    "stun_permanent", "mute_permanent", "exile_tagged",
})

# v4.80's utilize_rewarded_first reorders the pool the engine utilises FROM,
# so it needs a utilise site and a card that is rewarded for being utilised.
_UTILIZE_SITES = frozenset({"utilize_and", "utilize_own_permanent"})
_UTILIZE_REWARD = "on_self_utilized"


def _effects_of(cid, catalog):
    """A card's effects_json as a dict, parsing the string form."""
    import json as _json
    ej = (catalog or {}).get(cid, {}).get("effects_json")
    if isinstance(ej, str):
        try:
            ej = _json.loads(ej)
        except ValueError:
            return None
    return ej if isinstance(ej, dict) else None


def _types_in(node, acc):
    """Every effect type anywhere under `node`."""
    if isinstance(node, dict):
        t = node.get("type")
        if isinstance(t, str):
            acc.add(t)
        for v in node.values():
            _types_in(v, acc)
    elif isinstance(node, list):
        for v in node:
            _types_in(v, acc)


def _on_enter_scan(cards, catalog) -> tuple[set, bool]:
    """(effect types under on_enter triggers, did any carry an only_if).

    Walks the WHOLE trigger, nested wrappers included, where the engine counts
    only TOP-LEVEL on_enter effects -- deliberately over-inclusive, because
    over-including costs a test of a field that turns out dead, and
    under-including means never testing a live one.
    """
    types: set = set()
    only_if = False
    for cid in set(cards or []):
        ej = _effects_of(cid, catalog)
        if ej is None:
            continue
        for tr in ej.get("triggers") or []:
            if not isinstance(tr, dict) or tr.get("event") != "on_enter":
                continue
            _types_in(tr.get("effect"), types)
            if "only_if" in tr or _has_key(tr.get("effect"), "only_if"):
                only_if = True
    return types, only_if


def _has_key(node, key: str) -> bool:
    if isinstance(node, dict):
        return key in node or any(_has_key(v, key) for v in node.values())
    if isinstance(node, list):
        return any(_has_key(v, key) for v in node)
    return False


def _deck_has_on_enter_removal(cards, catalog) -> bool:
    types, _ = _on_enter_scan(cards, catalog)
    return bool(types & _ON_ENTER_REMOVAL)


def _deck_has_payable_bonus(cards, catalog) -> bool:
    """v4.80 hold_until_payable: is there anything to wait FOR?"""
    types, only_if = _on_enter_scan(cards, catalog)
    return bool(types & _ON_ENTER_PAY_THEN) or only_if


def _deck_has_targeted_enter_effect(cards, catalog) -> bool:
    """v4.81 hold_effects_without_target: is there a targeted enter effect?"""
    types, _ = _on_enter_scan(cards, catalog)
    return bool(types & _ON_ENTER_TARGETED)


def _deck_rewards_utilize(cards, catalog) -> bool:
    """v4.80 utilize_rewarded_first: BOTH a utilise site and a rewarded card.

    Either half alone cannot move play. With nothing to utilise the ordering
    is never consulted; with nothing rewarded every entry sorts equal and
    cost_preference decides exactly as before.
    """
    utilises = rewarded = False
    for cid in set(cards or []):
        ej = _effects_of(cid, catalog)
        if ej is None:
            continue
        types: set = set()
        _types_in(ej, types)
        ac = ej.get("additional_cost")
        if (types & _UTILIZE_SITES) or (isinstance(ac, dict) and ac.get("utilize")):
            utilises = True
        if _UTILIZE_REWARD in types:
            rewarded = True
        if utilises and rewarded:
            return True
    return False


# v4.78's aps_first can only matter to a deck that HOLDS an Ancient Power
# Station. Id 1 is the APS throughout the engine's filler set ({1, 57, 811}),
# and the rule is written against that id, not against a tag or a name.
APS_CARD_ID = 1


def _deck_has_aps(cards) -> bool:
    return APS_CARD_ID in set(cards or [])


def is_live_field(plan: dict, field: str, cards=None, catalog=None) -> bool:
    """False when a field cannot affect play given the rest of the plan --
    e.g. energy_hold_scope with energy_hold 0, or card_order without
    play_priority=card_order. Skipping dead fields keeps the search honest:
    a 'no improvement' result on a dead field is not evidence about anything.
    """
    need = CONDITIONAL_ON_PLAY_PRIORITY.get(field)
    if need and plan.get("play_priority") != need:
        return False
    if field == "energy_hold_scope" and not plan.get("energy_hold"):
        return False
    if field in ("gravecast_policy", "discard_gravecast_first"):
        if cards is not None and not _deck_has_gravecast(cards, catalog):
            return False
    if field == "hold_removal_without_target":
        if cards is not None and not _deck_has_on_enter_removal(cards, catalog):
            return False
    # v4.81: nothing to hold without a targeted on_enter effect in the deck.
    if field == "hold_effects_without_target":
        if cards is not None and not _deck_has_targeted_enter_effect(cards, catalog):
            return False
    # v4.80: nothing to wait for without a pay-then bonus or an only_if.
    if field == "hold_until_payable":
        if cards is not None and not _deck_has_payable_bonus(cards, catalog):
            return False
    # v4.80: needs a utilise site AND a card rewarded for being utilised.
    if field == "utilize_rewarded_first":
        if cards is not None and not _deck_rewards_utilize(cards, catalog):
            return False
    if field == "aps_first":
        if cards is not None and not _deck_has_aps(cards):
            return False
    # v4.79: discard_order is read only by discard_priority=custom_order.
    if field == "discard_order" and plan.get("discard_priority") != "custom_order":
        return False
    if field in ("champion_timing", "champion_energy_threshold"):
        return False          # every deck these agents build has no champion
    return True


def neighbors(plan: dict, field: str, values: list, cards: list[int] | None = None,
              card_info: dict[int, dict] | None = None) -> list[dict]:
    """Every one-field variation of `plan`, excluding the plan itself.

    For play_priority the variation also carries whatever companion list the
    value needs, so each candidate is the strategy it is named after rather
    than a silent fallback to draw order.
    """
    out = []
    for v in values:
        if plan.get(field) == v:
            continue
        p = dict(plan)
        p[field] = v
        if field == "play_priority" and cards is not None:
            key = COMPANION_LIST.get(v)
            if key and not p.get(key):
                p.update(seed_companion(v, cards, card_info))
                if key and not p.get(key):
                    continue  # cannot seed it -> would be a no-op, skip it
        # v4.79: same rule for the discard side. custom_order with no
        # discard_order is "cheapest" wearing another name (see below), so it
        # is seeded here or not offered at all.
        if field == "discard_priority" and v == "custom_order" and cards is not None:
            if not p.get("discard_order"):
                p["discard_order"] = discard_order_from_deck(cards)
            if not p.get("discard_order"):
                continue
        out.append(p)
    return out


# play_priority values whose sort is a SILENT NO-OP when their companion list
# is empty. In validate.go each is guarded by `if len(plan.X) > 0`, so the hand
# keeps its existing order -- which is draw order. Offering these to a search
# without seeding the list does not test three strategies; it tests draw_order
# three times under three names, and then reports the winner under whichever
# name it happened to try first.
COMPANION_LIST = {
    "card_order": "card_order",
    "type_order": "type_order",
    "tag_order": "tag_order",
}


def seed_companion(value: str, cards: list[int],
                   card_info: dict[int, dict] | None = None) -> dict:
    """The extra keys a play_priority value needs to actually do anything."""
    key = COMPANION_LIST.get(value)
    if key is None:
        return {}
    if key == "card_order":
        return {"card_order": card_order_from_deck(cards)}
    if card_info is None:
        return {}
    counts: dict[str, int] = {}
    for cid in cards:
        info = card_info.get(cid) or {}
        if key == "type_order":
            t = info.get("subtype") or info.get("supertype")
            if t:
                counts[t] = counts.get(t, 0) + 1
        else:
            for tag in info.get("tags") or []:
                counts[tag] = counts.get(tag, 0) + 1
    ranked = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {key: ranked} if ranked else {}


def card_order_from_deck(cards: list[int]) -> list[int]:
    """A card_order seed: distinct card ids, most-copies first.

    A deck built around 13 copies of one card is telling you what it wants to
    cast; copy count is a better prior than cost for an opening ranking.
    """
    counts: dict[int, int] = {}
    for c in cards:
        counts[c] = counts.get(c, 0) + 1
    return [cid for cid, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def discard_order_from_deck(cards: list[int]) -> list[int]:
    """A discard_order seed: distinct card ids, FEWEST copies first.

    The engine discards the LOWEST rank first, so index 0 is the first card
    pitched. card_order_from_deck puts the most-copied card first because copy
    count says what the deck wants to cast; the discard side wants the mirror
    of that, so the singletons go first and the card the deck is built around
    is pitched last. Every distinct deck id is listed, so nothing falls into
    the unlisted bucket and no `0` ("Other cards") entry is needed.

    This is a prior, not a finding: it is deliberately different in KIND from
    cheapest/costliest (copy count, not cost), so offering custom_order tests
    something the other four values cannot express.
    """
    counts: dict[int, int] = {}
    for c in cards:
        counts[c] = counts.get(c, 0) + 1
    return [cid for cid, _ in sorted(counts.items(), key=lambda kv: (kv[1], kv[0]))]


def shuffle_card_order(plan: dict, rng: random.Random, swaps: int = 2) -> dict:
    """A local permutation move: swap a few adjacent-ish pairs in card_order."""
    order = list(plan.get("card_order") or [])
    if len(order) < 2:
        return dict(plan)
    p = dict(plan)
    for _ in range(swaps):
        i = rng.randrange(len(order))
        j = min(len(order) - 1, max(0, i + rng.choice([-3, -2, -1, 1, 2, 3])))
        order[i], order[j] = order[j], order[i]
    p["card_order"] = order
    return p


def describe(plan: dict) -> str:
    if not plan:
        return "(engine defaults)"
    parts = []
    for k in ("play_priority", "energy_hold", "energy_hold_scope",
              "target_preference", "self_target_preference", "cost_preference",
              "discard_priority", "card_order_hold",
              "hold_removal_without_target", "hold_effects_without_target",
              "hold_until_payable", "utilize_rewarded_first",
              "prefer_new_names", "aps_first"):
        if k in plan and is_live_field(plan, k):
            parts.append(f"{k}={plan[k]}")
    if plan.get("card_order") and is_live_field(plan, "card_order"):
        parts.append(f"card_order[{len(plan['card_order'])}]")
    if plan.get("discard_order") and is_live_field(plan, "discard_order"):
        parts.append(f"discard_order[{len(plan['discard_order'])}]")
    return " ".join(parts) or "(engine defaults)"


def promote_moves(plan: dict, n: int = 6, rng: random.Random | None = None) -> list[dict]:
    """Bigger card_order moves: lift one card to the front, or reverse a block.

    shuffle_card_order() makes local swaps, which repairs an order slowly --
    and a freshly generated order needs more than that. Measured on a deck
    refined only twice, EVERY wholesale reordering beat the generated one:
    cheapest-first +8.2, most-copies +9.1, field-popularity +12.3, and simply
    REVERSING it +11.1 (t=9.6 to 13.5, 79 opponents x 121 cohorts).

    The generator ranks by tag affinity and appends the field's staples last,
    so a new deck plays its theme cards before the cards the whole field
    agrees are good. Refinement repairs this by accident, since mutate()
    inserts each newcomer one rank earlier than the card it replaced -- the
    gain from reordering falls to -0.1 by 9 refinements and -3.3 by 18. There
    is no better fixed heuristic to switch to; the order has to be searched
    per deck, which is what these moves are for.
    """
    order = list(plan.get("card_order") or [])
    if len(order) < 3:
        return []
    out: list[dict] = []
    rng = rng or random.Random(0)

    # Promote a single card to the front -- the cheapest useful repair when
    # one strong card is buried behind the theme.
    for i in rng.sample(range(1, len(order)), min(n, len(order) - 1)):
        o = order[:]
        o.insert(0, o.pop(i))
        out.append({**plan, "card_order": o})

    out.append({**plan, "card_order": list(reversed(order))})
    mid = len(order) // 2
    out.append({**plan, "card_order": order[mid:] + order[:mid]})
    return out


# Plan fields that describe a STRATEGY rather than a particular card list.
# card_order and its companions are excluded: those name specific cards or
# tags and are meaningless against a deck that no longer contains them.
PORTABLE_FIELDS = (
    "play_priority", "energy_hold", "energy_hold_scope", "target_preference",
    "self_target_preference", "cost_preference", "discard_priority",
    "card_order_hold",
    # Carries: it is about duplicate NAMES in hand, which any deck can have.
    # hold_removal_without_target deliberately does NOT carry, for the same
    # reason the gravecast pair does not -- it is a fact about the deck's
    # cards, and a rotated deck may hold no removal at all.
    "prefer_new_names",
    # aps_first is NOT here: it is a fact about the deck holding Ancient Power
    # Station (id 1), and it is read only under card_order, which does not
    # carry either. Same reasoning as hold_removal_without_target.
    #
    # The v4.80/v4.81 trio -- hold_effects_without_target, hold_until_payable,
    # utilize_rewarded_first -- is absent for that same reason, and most
    # plainly of all: each is gated on the deck holding a particular KIND of
    # card (66, 18 and 10+168 of 1,529 respectively), and a rotation can
    # easily land a deck holding none of them. Carrying a value learned where
    # the field was live into a deck where it is dead is not a carried
    # finding, it is noise with a provenance.
    #
    # discard_priority DOES carry (it is above), and that needs care now that
    # v4.79 added custom_order: the VALUE is portable but its discard_order
    # list names specific cards, exactly like card_order. carry_over() reseeds
    # it against the fresh deck from carry_over()'s own `cards` argument.
)


def carry_over(learned: dict, fresh: dict, cards: list[int] | None = None) -> dict:
    """Start a newly rotated deck from what this agent already proved.

    A rotation used to install the generator's hardcoded default -- card_order
    / energy_hold 0 / least_armor -- discarding every validated plan field the
    agent had found. Measured over five days: eight plan changes adopted, each
    confirmed on unselected seeds at t=2.5 to 9.0, and four of six decks were
    still on the bare default because they had rotated since. The only agent
    carrying real plan work was the one that had not rotated at all.

    Only the portable fields come across, and only where the fresh plan has
    not set them deliberately. play_priority is the exception: it is carried
    ONLY when the new plan can satisfy it, because card_order/type_order/
    tag_order are silent no-ops without their companion list -- inheriting
    "tag_order" onto a deck with no tag_order would quietly demote it to draw
    order while claiming to be a strategy.

    discard_priority="custom_order" (v4.79) has the same shape and is handled
    the same way: its discard_order names specific card ids, so it is reseeded
    from `cards` when they are given, and the value is NOT carried at all when
    they are not -- an inherited custom_order with an empty list is the engine's
    lowest-cost tiebreak, i.e. "cheapest" reported under another name.
    """
    if not learned:
        return fresh
    out = dict(fresh)
    for f in PORTABLE_FIELDS:
        if f not in learned or f == "play_priority":
            continue
        # The learned value WINS. A freshly generated plan always carries the
        # generator's hardcoded defaults for these fields, never a deliberate
        # choice, so setdefault() leaves them untouched and carries nothing --
        # which is exactly what the first version of this did.
        out[f] = learned[f]
    if out.get("discard_priority") == "custom_order" and not out.get("discard_order"):
        if cards:
            out["discard_order"] = discard_order_from_deck(cards)
        else:
            # Cannot satisfy it -> leave the fresh plan's own value standing.
            if "discard_priority" in fresh:
                out["discard_priority"] = fresh["discard_priority"]
            else:
                out.pop("discard_priority", None)
    pp = learned.get("play_priority")
    companion = COMPANION_LIST.get(pp)
    if pp and (not companion or out.get(companion)):
        out["play_priority"] = pp
    return out
