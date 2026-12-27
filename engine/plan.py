"""The plan: which add/drops to make and when, as one coherent set, and when
to change it (docs/plan-2026-10-09.md, step 3).

Composing. Moves are taken best value first, each judged on the roster with
the ones before it made (no two moves share an add or a drop). Every move
must clear the add price. When it's made:
- A move that pays this week takes one of this week's adds, today.
- A keeper that does nothing this week (matchup.waits) loses nothing by
  waiting for Monday's adds, so it waits when another move can use this
  week's add (decision log 2026-10-01: McBain now, Silovs Monday). If nothing
  else can, this week's add would expire unused: the keeper takes it today
  (2026-10-09: Kantserov took the add and Kelly, worth twice as much, was
  sent to Monday dropping the same player). Before Wednesday's plan it's held
  for that plan instead, so the add stays free to chase with (Nico, 2026-10-03).

Committing. A plan Nico has seen stays unless one of its moves can no longer
be made (the add taken, the drop gone, skipped, or no longer worth an add) or
a new plan is better by CHANGE_MARGIN. Day-to-day changes in the projections
otherwise flip near-ties (week 2: 13 cards, 4 different adds).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Callable

from engine import ir, matchup
from engine.addprice import AddPrice

# A new plan replaces the one Nico has seen only if it's this much better, in
# wins (2 win-pts: about 2 points this week in a close week). A judgment call
# (Nico, 2026-10-09) until the plans' day-to-day jitter is measured.
CHANGE_MARGIN = 0.02
ALTERNATIVES = 5  # moves valued again for "if his partner starts" (starter_conditions)


@dataclass
class StarterCondition:
    """A goalie add worth it only if he starts tonight, his team's starter not
    yet confirmed: what to do once it is."""
    team: str
    goalie: str  # the add
    other: str  # his partner, who'd start instead
    alt: matchup.Move | None  # what to do instead if the partner starts (None: no add)
    if_not: float  # the add's value if the partner starts


@dataclass
class Planned:
    move: matchup.Move
    when: dt.date
    why: str  # "now": pays this week; "spare": a keeper on this week's free slot (next week's two stay free);
    #           "monday": a keeper that waits for next week's adds; "held": kept for Wednesday's plan
    note: str = ""  # why it's made on that day and not sooner (time_moves)
    condition: StarterCondition | None = None  # made only if he starts tonight (starter_conditions)

    @property
    def key(self) -> str:
        return key(self.move)


def key(m: matchup.Move) -> str:
    """As report.move_key: "add id:drop id" (0 for an open spot; ":IR" for an IR stash)."""
    return (f"{m.add.id}:{m.drop.id if m.drop else 0}" + (":IR" if m.ir_slot else "")
            + (f":ir{m.ir_first.player.id}" if m.ir_first else ""))


def _clash(m: matchup.Move, chosen: list[matchup.Move]) -> bool:
    """A shared add or drop; a player sent to IR+ counts as a drop (one IR+ slot, one spot)."""
    adds = {c.add.id for c in chosen}
    drops = {c.drop.id for c in chosen if c.drop} | {c.ir_first.player.id for c in chosen if c.ir_first}
    outs = {m.drop.id} if m.drop else set()
    if m.ir_first:
        outs.add(m.ir_first.player.id)
        if any(c.ir_first for c in chosen):
            return True
    return m.add.id in adds | drops or bool(outs & (adds | drops))


def compose(ranked: list[matchup.Move], rerank: Callable[[list[matchup.Move]], list[matchup.Move]],
            price: AddPrice | None, now_slots: int, today: dt.date, monday: dt.date, midweek: dt.date,
            hold_keepers: bool = False, monday_slots: int = 2, exclude: set[str] = frozenset()) -> list[Planned]:
    """The plan, best first. `ranked`: every move on today's roster;
    `rerank(moves)`: the moves again with those made; `now_slots`: this week's
    adds left; `exclude`: move keys Nico skipped."""
    if price is None:
        return []
    plan: list[Planned] = []
    passed: set[str] = set(exclude)
    current = ranked
    now_left, monday_left = now_slots, monday_slots
    while True:
        chosen = [p.move for p in plan]
        passing = [m for m in current if key(m) not in passed and not matchup.rejection(m, price)
                   and not _clash(m, chosen)]
        if not passing:
            break
        best = passing[0]
        passed.add(key(best))
        if best.monday:  # made Monday so the drop's games this week count: Monday's adds only
            if not monday_left:
                continue
            plan.append(Planned(best, max(monday, best.plays_from or monday), "monday"))
            monday_left -= 1
        elif not matchup.waits(best):
            if not now_left:
                continue  # it pays this week or not at all
            plan.append(Planned(best, best.plays_from or today, "now"))
            now_left -= 1
        else:
            others = any(not matchup.waits(m) and not _clash(m, chosen + [best]) for m in passing[1:])
            if now_left and not others:
                when = max(midweek, best.plays_from or midweek) if hold_keepers else best.plays_from or today
                plan.append(Planned(best, when, "held" if hold_keepers else "spare"))
                now_left -= 1
            elif monday_left:
                plan.append(Planned(best, max(monday, best.plays_from or monday), "monday"))
                monday_left -= 1
            else:
                continue
        if not now_left and not monday_left:
            break
        current = rerank([p.move for p in plan])
    # A keeper sent to Monday while this week's add went unused after all takes it.
    for i, p in enumerate(plan):
        if p.why == "monday" and now_left and not p.move.monday:
            plan[i] = Planned(p.move, max(midweek, p.move.plays_from or midweek) if hold_keepers
                              else p.move.plays_from or today, "held" if hold_keepers else "spare")
            now_left -= 1
    return sorted(plan, key=lambda p: p.when)


def search(roster, opponent: matchup.TeamWeek, candidates: list, ctx, schedule: dict, lines: dict, starters: dict,
           future: dict, weeks_after: int, price: AddPrice | None, now_slots: int, today: dt.date,
           monday: dt.date, midweek: dt.date, hold_keepers: bool = False, available_from: dict | None = None,
           so_far: tuple | None = None, ahead: list | None = None,
           monday_slots: int = 2, exclude: set[str] = frozenset(), ranked: list | None = None) -> list[Planned]:
    """compose() over matchup.candidate_moves: each move judged on the roster
    with the plan's earlier moves made. `ranked` (today's moves) saves a search."""
    later_weight = price.later_weight if price else 0.0
    so_far = so_far or matchup._so_far(matchup.active(roster), ctx, sorted(schedule))  # banked before any move

    def rank(chosen: list[matchup.Move]) -> list[matchup.Move]:
        trial = roster
        for m in chosen:
            if m.ir_first:
                trial = ir.after(trial, [m.ir_first])
            trial = matchup._swap(trial, m.add, m.drop, m.ir_slot or matchup.BENCH)
        taken = {m.add.id for m in chosen}
        return matchup.candidate_moves(trial, opponent, [c for c in candidates if c.id not in taken], ctx, schedule,
                                       lines, starters, future, weeks_after, available_from, so_far,
                                       later_weight, ahead)

    return compose(ranked if ranked is not None else rank([]), rank, price, now_slots, today, monday, midweek,
                   hold_keepers, monday_slots, exclude)


# Making a move later must gain at least this much this week to be worth the
# wait (someone may claim the player meanwhile): ties go to the earliest day.
TIMING_GAIN = 0.1


def _plays(team: str, schedule: dict, days: list[dt.date]) -> list[dt.date]:
    return [d for d in days if any(team in (g.home, g.away) for g in schedule.get(d, []))]


def time_moves(plan: list[Planned], roster, ctx, schedule: dict, next_schedule: dict, lines: dict, starters: dict,
               so_far: tuple | None, monday: dt.date) -> list[Planned]:
    """Each move's day: the one that loses no points (the drop plays his
    games first, the add is in for his), the earliest of those, since waiting
    risks a claim. Days run from the planned one to the end of its week
    (NHL dates: made during that day, before its games). A move held for
    Wednesday's plan keeps Wednesday. Each move is timed with the earlier
    ones made."""
    out, trial, joins, leaves = [], roster, {}, {}
    for p in sorted(plan, key=lambda q: q.when):
        m = p.move
        later = p.when >= monday
        sched = next_schedule if later else schedule
        days = [p.when] if p.why == "held" else [d for d in sorted(sched) if d >= p.when] or [p.when]
        here = matchup._swap(ir.after(trial, [m.ir_first]) if m.ir_first else trial, m.add, None,
                             m.ir_slot or matchup.BENCH)
        best = None
        for d in days:
            start = max(d, m.plays_from or d)
            j = {**joins, m.add.id: start}
            lv = {**leaves, **({m.drop.id: start} if m.drop else {})}
            week = matchup.project("me", here, ctx, sched, lines, starters, later, j, None if later else so_far, lv)
            if best is None or week.expected > best[1] + TIMING_GAIN:
                best = (d, week.expected)
        when = best[0] if best else p.when
        joins[m.add.id] = max(when, m.plays_from or when)
        if m.drop:
            leaves[m.drop.id] = joins[m.add.id]
        trial = here
        note = ""
        if when > days[0] and m.drop:
            games = _plays(m.drop.team, sched, [d for d in days if d < when])
            if games:
                note = f"after {m.drop.name}'s game{'s' if len(games) > 1 else ''} on " + ", ".join(
                    f"{d:%a} {d.day}" for d in games)
        out.append(Planned(m, when, p.why, note))
    return out


def starter_conditions(plan: list[Planned], ranked: list[matchup.Move], revalue: Callable, partner: Callable,
                       starters: dict, today: dt.date, schedule: dict, price: AddPrice | None) -> list[Planned]:
    """A goalie add made today whose team plays tonight with its starter not
    yet confirmed (DailyFaceoff): is it the move whether he starts or not? It
    is when, with his partner confirmed instead (`revalue(move, team, name)`: the
    move valued with that goalie confirmed in the team's net tonight; `partner(team,
    add id)`: the name), it still beats what else would use its drop (`ranked`: the
    move sharing the drop, or an open spot, worth the most with the partner confirmed
    too, that clashes with no other planned move, its add not his teammate; else
    the add price). Until 2026-12-27 the others kept their value from before the news:
    "if Knight starts, Allen for Knight", dropping the starter just confirmed. If not, it's made
    once the starter is known: his start, this move; his partner's, the other
    (Nico, 2026-10-20: Kuemper for Pinto at 70% to start, the morning after a
    first-period pull, against Woll for Pinto). Adds are instant, so waiting
    only risks a claim."""
    out = []
    for p in plan:
        m = p.move
        team = m.add.team
        tonight = any(team in (g.home, g.away) for g in schedule.get(today, []))
        if (not m.add.is_goalie or p.when != today or not tonight or (m.plays_from or today) > today
                or (starters.get(team) or {}).get("confirmed") or price is None):
            out.append(p)
            continue
        other = partner(team, m.add.id)
        then = revalue(m, team, other)
        if_not = then.value if then else None
        others = [q.move for q in plan if q is not p]
        rest = [a for a in ranked if key(a) != p.key and not matchup.rejection(a, price)
                and (a.drop.id if a.drop else None) == (m.drop.id if m.drop else None)
                and not (a.add.is_goalie and a.add.team == team) and not _clash(a, others)][:ALTERNATIVES]
        again = [b for b in (revalue(a, team, other) for a in rest) if b and not matchup.rejection(b, price)]
        alt = max(again, key=lambda b: b.value, default=None)
        bar = alt.value if alt else price.lam
        if if_not is None or if_not >= bar:
            out.append(p)
        else:
            out.append(Planned(m, p.when, p.why, p.note, StarterCondition(team, m.add.name, other, alt, if_not)))
    return out


def total(plan: list[Planned]) -> float:
    return sum(p.move.value for p in plan)


@dataclass
class Verdict:
    keep: bool
    reason: str  # why it changed, in words ("" when kept or when there was no plan)


def decide(old: list[dict] | None, new: list[Planned], current: dict[str, matchup.Move],
           problems: dict[str, str], price: AddPrice | None) -> Verdict:
    """Keep the plan Nico has seen (`old`: its moves as stored, {key, add, drop})
    or take `new`. `current`: every move's value now (by key); `problems`: why
    an old move can't be made any more (taken, drop gone, skipped, done), by key."""
    if not old:
        return Verdict(False, "")
    if {p.key for p in new} == {o["key"] for o in old}:
        return Verdict(True, "")
    # A move the new plan has too is worth what the plan says: judged with its
    # earlier moves made, as `current` (today's roster) doesn't (2026-10-20: the
    # plan had Arvidsson at +12 after the goalie add while this said 9.1, "no
    # longer worth an add", in the same message).
    current = {**current, **{p.key: p.move for p in new}}
    for o in old:
        label = _label(o)
        if o["key"] in problems:
            return Verdict(False, f"{label}: {problems[o['key']]}")
        m = current.get(o["key"])
        if m is None:
            return Verdict(False, f"{label} no longer comes up as a move")
        if price is None or matchup.rejection(m, price):
            worth = f" (worth {100 * m.value:.1f} win-pts, under the {100 * price.lam:.1f} an add costs)" if price else ""
            return Verdict(False, f"{label} is no longer worth an add{worth}")
    old_total = sum(current[o["key"]].value for o in old)
    gain = total(new) - old_total
    if gain < CHANGE_MARGIN:
        return Verdict(True, "")
    return Verdict(False, f"the new plan is better by {100 * gain:.0f} win-pts")


def _label(o: dict) -> str:
    if o.get("ir_first"):
        return f"{o['add']['name']}, moving {o['ir_first']}"
    return o["add"]["name"] + (f" for {o['drop']['name']}" if o.get("drop") else "")
