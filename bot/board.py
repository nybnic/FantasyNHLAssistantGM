"""The Board: everything one weekly plan computed, as one JSON record
(docs/plan-2026-10-09.md). It is what the plan knows: the matchup, the add
budget and price, every add/drop weighed with its verdict, and what to do now.
Built once per plan (the weekly plan, the evening news check), saved to
state/board.json (git history keeps each one), and read by
scripts/explain_week.py, so the explanation and the plan can't disagree.

Values are in wins (a probability: 0.05 = 5 win-pts); points are fantasy points.
A move's value = this week's change in P(win) + the change in each week
ahead's P(win) against its opponent (header "ahead") + later points' worth.
With the plan run's details (bot/weekly.player_details): "teams", each team's
rest of week player by player and by stat group (engine/report.team_view), and
"players", each one's per-game numbers and season so far (report.player_view),
by id, and "games", every team's games this week and the weeks ahead
(report.team_games).
"""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import asdict
from pathlib import Path

from config.league import MAX_ADDS_PER_SEASON
from bot import messages
from engine import matchup, report, tenure

BOARD_FILE = Path("state/board.json")


def _r(x: float | None, digits: int = 2) -> float | None:
    return None if x is None else round(x, digits)


def _team(t: matchup.TeamWeek) -> dict:
    return {"name": t.name, "so_far": _r(t.so_far), "expected": _r(t.expected), "sd": _r(math.sqrt(t.variance)),
            "player_games": t.player_games, "goalie_games": _r(t.goalie_games_so_far + t.goalie_starts_left, 1),
            "goalie_min": _r(t.goalie_min_prob, 3), "goalie_lost": _r(t.goalie_lost),
            "by_day": {d.isoformat(): _r(v) for d, v in sorted(t.by_day.items())}}


def _ahead(w: matchup.WeekAhead) -> dict:
    """A week ahead as my current roster plays it against that week's opponent."""
    return {"week": w.week, "opponent": w.opponent, "margin": _r(w.margin), "sd": _r(w.sd),
            "win": _r(matchup._phi(w.margin / w.sd), 4) if w.margin is not None else None}


def status(move: matchup.Move, planned: set[str], price) -> str:
    """plan: one of the plan's moves (made when its "when" says); passes: worth
    an add but not in the plan (it clashes with a planned move, or the week's
    adds go elsewhere); fails: under the price."""
    if report.move_key(move) in planned:
        return "plan"
    return "passes" if price is not None and not matchup.rejection(move, price) else "fails"


def nights(move: matchup.Move) -> dict | None:
    """The add's nights as the move plays them, compact: from the first date,
    one character a day: "s" in the lineup, a digit a goalie's start odds in
    tenths ("7": 70%), "b" on the bench (no slot free), "o" a skater not
    expected to play (matchup.LIKELY_OUT), "." no game. None
    when they weren't worked out (an IR stash)."""
    if not move.nights:
        return None
    first, last = min(move.nights), max(move.nights)
    cells = []
    for i in range((last - first).days + 1):
        slot, prob = move.nights.get(first + dt.timedelta(days=i), (None, None))
        kind = matchup.night_kind(slot, prob, move.add.is_goalie) if slot is not None else None
        if kind is None:
            cells.append(".")
        elif kind != "start":
            cells.append(kind[0])  # "b" bench, "o" out
        else:
            cells.append("s" if prob >= 0.95 or not move.add.is_goalie else str(min(9, round(10 * prob))))
    return {"from": first.isoformat(), "cells": "".join(cells)}


def move_row(move: matchup.Move, state: str, why: str, day: dt.date | None = None) -> dict:
    return {
        "key": report.move_key(move),
        "add": {"id": move.add.id, "name": move.add.name, "team": move.add.team, "positions": move.add.positions},
        "drop": {"id": move.drop.id, "name": move.drop.name} if move.drop else None,
        "ir_slot": move.ir_slot,
        "ir_slide": move.ir_slide.name if move.ir_slide else None,  # moved from IR+ to IR first
        "ir_first": move.ir_first.moving() if move.ir_first else None,  # the IR move opening its spot
        "later_drop": move.later_drop.name if move.later_drop else None,
        "until_back": move.until_back or None,
        "plays_from": move.plays_from.isoformat() if move.plays_from else None,
        "locked": move.locked or None,
        "monday": move.monday,  # made next Monday so the drop's games this week count
        "when": day.isoformat() if day else None,
        "games": move.games,
        "week_pts": _r(move.week_gain),
        "next_two_pts": _r(move.next_weeks),
        "later_pts": _r(move.long_term),
        "win": [_r(move.win_before, 4), _r(move.win_after, 4)],
        "now_wins": _r(move.win_after - move.win_before, 4),
        "ahead_wins": [_r(w, 4) for w in move.ahead_wins],
        "ahead_pts": _r(move.ahead_pts),
        "ahead_week_pts": [_r(x) for x in move.ahead_week_pts],
        "held": move.held,  # a stream: under matchup.STREAM_BELOW likely still mine 6 weeks on
        "keep": _r(move.keep, 3),  # P(the add still mine 6 weeks on), engine/tenure.py
        "bin": move.bin or None,  # where he'd sit on my roster (tenure's bin)
        # P(still mine) at matchup.STAYS_AT weeks: how his later days are counted.
        "stays": [_r(tenure.survival(move.bin, k), 3) for k in matchup.STAYS_AT] if move.bin else None,
        "later_wins": _r(move.later_value, 4),
        "value": _r(move.value, 4),
        "status": state,
        "why": why,
        "nights": nights(move),  # the dashboard's move sheet: his lineup nights with this move made
    }


def build(p, week: int, opponent: str, now: dt.datetime, date: dt.date, odds=None, odds_note: str = "",
          changed: str = "", details: dict | None = None) -> dict:
    """The Board of a plan: `p` is bot.weekly.PlanMoves (its plan composed by
    engine/plan.py), `odds` the season's (engine/season.py), `changed` why the
    plan Nico had seen changed ("" if it didn't), `details` the breakdowns
    ({"teams", "players"}, bot/weekly.player_details)."""
    wk = p.wk
    price = wk.price
    plan = {q.key: q for q in p.plan}
    moves = [q.move for q in p.plan]
    rows = []
    for m in p.ranked:
        q = plan.get(report.move_key(m))
        # A planned move as the plan judged it: a later one with the earlier ones made.
        m = q.move if q else m
        state = status(m, set(plan), price)
        clash = next((c for c in moves if c is not m and (c.add.id == m.add.id or (c.drop and m.drop and
                                                                                   c.drop.id == m.drop.id))), None)
        why = (q.why if q else
               f"worth an add, but the plan's {clash.add.name} uses the same "
               f"{'player' if clash.add.id == m.add.id else 'drop'}" if state == "passes" and clash
               else matchup.why_not(m, price, moves, p.held))
        rows.append(move_row(m, state, why, q.when if q else None))
    known = {r["key"] for r in rows}
    # A plan's later moves are judged after its first is made, so they may not be
    # among the moves weighed on today's roster.
    rows += [move_row(q.move, "plan", q.why, q.when) for q in p.plan if q.key not in known]
    return {
        "at": now.astimezone(dt.timezone.utc).isoformat(timespec="minutes"),
        "date": date.isoformat(),
        "week": week,
        "days": [wk.days[0].isoformat(), wk.days[-1].isoformat()],
        "opponent": opponent,
        "header": {
            "me": _team(wk.me),
            "them": _team(wk.them),
            "win": _r(matchup.win_prob(wk.me, wk.them), 4),
            # The final margin as P(win) reads it: banked points in full, the rest as it realizes.
            "margin": _r(matchup.margin(wk.me, wk.them)), "sd": _r(math.sqrt(wk.me.variance + wk.them.variance)),
            # Both final scores read the same way (the headline's "→"; `expected` stays the raw projection).
            "final": [_r(x) for x in matchup.final_scores(wk.me, wk.them)],
            "live": wk.live,
            "yahoo_projected": wk.yahoo_projected,
            "adds_left": {"season": MAX_ADDS_PER_SEASON - wk.season_used, "week": wk.max_moves},
            "price": {"lam": _r(price.lam, 4), "later_weight": _r(price.later_weight, 5),
                      "pace": _r(price.pace, 3)} if price else None,
            "later_weight": _r(wk.later_weight, 5),
            "tau": _r(wk.tau),
            "ahead": [_ahead(w) for w in getattr(wk, "ahead", [])],
            # How a move's later points are counted (matchup.tenure_horizon): every day of these
            # weeks x the odds the add is still mine then (a move's "stays", at these weeks).
            "long_run": {"weeks": max(getattr(wk, "weeks_after", 0) - len(getattr(wk, "ahead", [])), 0),
                         "stays_at": list(matchup.STAYS_AT)},
            "season": ({**{k: _r(v, 4) for k, v in asdict(odds).items() if k != "by_week"}, "note": odds_note,
                        # What the odds were simulated from: each team's (mean, sd) of a typical week.
                        "strengths": {t: [_r(m), _r(sd)] for t, (m, sd) in sorted(
                            (getattr(wk, "season_strengths", None) or wk.strengths or {}).items(), key=lambda kv: -kv[1][0])}}
                       if odds else None),
        },
        "plan": {
            "moves": [{"key": q.key, "when": q.when.isoformat(), "why": q.why,
                       **({"if_starts": messages.condition_text(q.condition)} if q.condition else {})}
                      for q in p.plan],
            "changed": changed,
            "ir": [{"id": m.player.id, "name": m.player.name, "slot": m.slot,
                    "slide": m.slide.name if m.slide else None} for m in p.ir_moves],
            "held": p.held,
        },
        "moves": rows,
        **(details or {}),
    }


def _line(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def save(board: dict, path: Path = BOARD_FILE) -> Path:
    """One move (and one player) per line: small, and a git diff shows which changed."""
    head = json.dumps({k: v for k, v in board.items() if k not in ("moves", "players", "games")}, indent=1,
                      ensure_ascii=False)
    tail = ',\n "moves": [\n' + ",\n".join("  " + _line(r) for r in board["moves"]) + "\n ]"
    if "games" in board:
        tail += ',\n "games": ' + _line(board["games"])
    if "players" in board:
        tail += ',\n "players": {\n' + ",\n".join(f"  {_line(str(k))}: {_line(v)}"
                                                    for k, v in board["players"].items()) + "\n }"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(head[:-2] + tail + "\n}\n", encoding="utf-8")
    return path


def load(path: Path = BOARD_FILE) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def table(board: dict, top: int = 25, position: str | None = None) -> list[str]:
    """The move table as text lines (scripts/explain_week.py), best value first."""
    rows = [r for r in board["moves"] if not position or position.upper() in r["add"]["positions"]]
    rows = sorted(rows, key=lambda r: -r["value"])[:top]
    out = [f"  {'add':22} {'pos':5} {'drop':18} {'gms':>3} {'week':>6} {'next2':>6} {'later':>6} "
           f"{'now':>5} {'+1/+2':>6} {'+later':>6} {'value':>6}  {'win':9} {'when':6} status  why"]
    for r in rows:
        drop = (r["drop"]["name"] if r["drop"] else f"({r['ir_slot']} stash)" if r["ir_slot"]
                else f"({r['ir_first'].split(' and ')[-1]})" if r.get("ir_first") else "(open spot)")
        win = f"{r['win'][0]:.0%}->{r['win'][1]:.0%}"
        day = dt.date.fromisoformat(r["when"]).strftime("%a %d") if r.get("when") else ("Mon" if r.get("monday") else "")
        out.append(f"  {r['add']['name'][:22]:22} {'/'.join(r['add']['positions'])[:5]:5} {drop[:18]:18} "
                   f"{r['games']:3} {r['week_pts']:+6.1f} {r['next_two_pts']:+6.1f} {r['later_pts']:+6.1f} "
                   f"{100 * r['now_wins']:+5.1f} {100 * sum(r.get('ahead_wins', [])):+6.1f} "
                   f"{100 * r['later_wins']:+6.1f} {100 * r['value']:+6.1f}  "
                   f"{win:9} {day:6} {r['status']:6}  {r['why']}")
    return out
