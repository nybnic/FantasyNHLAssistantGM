"""Does P(goalie minimum) come true? The old rule against the new one, on past seasons.

Each night only 2 goalies fill the G slots. The old rule (to 2026-12-08) counted
the two goalies with the most expected points that night, so a third goalie never
counted, even when one of the two sat. The new one (`matchup._goalie_night`): who
starts fills the slots, best first, as Nico sets his lineup after the evening's
confirmations. Both read each goalie's start odds the same way.

Here: leagues of 16 teams, each drafting `--goalies` goalies on preseason value
(snake, a little noise). Each Monday from week 3, each team's goalies' start odds
for the week's games are their share of their team's last 15 starts (as
check_sigma), their points a start the projection (`model.projections`). Then
per rule: expected starts that count, P(3+), against the starts that counted
(each night, at most 2 of the team's goalies who started) and whether 3+ came.

    python -m scripts.check_goalie_min                       # 2025-26, 8 leagues, 3 goalies
    python -m scripts.check_goalie_min --goalies 2 --season 20242025
    python -m scripts.check_goalie_min --live                # this season's logged plans (state/board.json's history)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
import subprocess
from collections import defaultdict
from statistics import mean

from config.league import MIN_GOALIE_GAMES_PER_WEEK
from engine.matchup import _at_least, _at_least_nights, _goalie_night

SLOTS = 2


def old_rule(nights: list[list[tuple[float, float]]], so_far: int = 0) -> tuple[float, float]:
    """(expected starts counted, P(min)): each night the 2 goalies with the most
    expected points, `nights` as [(xfp, P(start)), ...]."""
    probs = [p for night in nights for x, p in sorted(night, key=lambda t: -t[0] * t[1])[:SLOTS]]
    return sum(probs), _at_least(probs, so_far, MIN_GOALIE_GAMES_PER_WEEK)


def new_rule(nights: list[list[tuple[float, float]]], so_far: int = 0) -> tuple[float, float]:
    """(expected starts counted, P(min)): who starts fills the slots."""
    dists = [_goalie_night([((x * p, 0.0, p), i) for i, (x, p) in enumerate(night)], SLOTS)[0] for night in nights]
    return sum(k * q for d in dists for k, q in enumerate(d)), _at_least_nights(dists, so_far, MIN_GOALIE_GAMES_PER_WEEK)


def report(name: str, rows: list[tuple]) -> None:
    """rows: (old starts, old P, new starts, new P, actual starts, made)."""
    if not rows:
        print(f"{name}: no team-weeks")
        return
    n = len(rows)
    made = sum(r[5] for r in rows)
    print(f"\n== {name}: {n} team-weeks, minimum made {made} ({made / n:.1%}), missed {n - made} ==")
    print(f"starts that counted: actual {mean(r[4] for r in rows):.2f} a week")
    for label, s, p in (("old (top 2)", 0, 1), ("new (fills in)", 2, 3)):
        pred_miss = sum(1 - r[p] for r in rows)
        brier = mean((r[p] - r[5]) ** 2 for r in rows)
        ll = -mean(math.log(max(1e-6, r[p] if r[5] else 1 - r[p])) for r in rows)
        bias = mean(r[s] - r[4] for r in rows)
        se = (sum((r[s] - r[4] - bias) ** 2 for r in rows) / (n - 1) / n) ** 0.5 if n > 1 else math.nan
        print(f"  {label:15} starts {mean(r[s] for r in rows):.2f} (vs actual {bias:+.2f} +/- {se:.2f}), "
              f"misses predicted {pred_miss:.1f} vs {n - made}, Brier {brier:.4f}, log loss {ll:.4f}")
    diff = [(r[3] - r[5]) ** 2 - (r[1] - r[5]) ** 2 for r in rows]
    sd = (sum((x - mean(diff)) ** 2 for x in diff) / (n - 1)) ** 0.5 if n > 1 else math.nan
    print(f"  Brier new - old {mean(diff):+.4f} +/- {sd / n ** 0.5:.4f} (paired SE)")
    print("  by predicted P(min)       old: n, predicted, made     new: n, predicted, made")
    for lo, hi in ((0, .7), (.7, .85), (.85, .95), (.95, .99), (.99, 1.01)):
        cells = []
        for p in (1, 3):
            b = [r for r in rows if lo <= r[p] < hi]
            cells.append(f"{len(b):5d} {mean(r[p] for r in b):6.3f} {mean(r[5] for r in b):6.3f}" if b
                         else f"{0:5d} {'-':>6} {'-':>6}")
        print(f"  {lo:.2f}-{min(hi, 1):.2f}   {cells[0]}      {cells[1]}")


def seasons(args) -> list[tuple]:
    from clients import nhl_stats
    from model.projections import goalie_priors, project_goalie
    from scripts.backtest import history_of
    from scripts.check_sigma import draft

    history = history_of(args.season)
    g_priors, g_fallback = goalie_priors([nhl_stats.goalie_games(s) for s in history])
    goalies = nhl_stats.goalie_games(args.season)
    skaters = nhl_stats.skater_games(args.season)
    by_goalie = defaultdict(list)
    for g in goalies:
        by_goalie[g.player_id].append(g)
    team_dates = defaultdict(set)
    for g in skaters:
        team_dates[g.team].add(g.date)
    starts_by_team, started = defaultdict(list), defaultdict(set)
    for g in goalies:
        if g.started:
            starts_by_team[g.team].append((g.date, g.player_id))
            started[g.player_id].add(g.date)
    team_of = {pid: gs[-1].team for pid, gs in by_goalie.items()}
    pool = {"G": [(project_goalie(g_priors.get(pid, g_fallback), []).xfp, pid)
                  for pid, gs in by_goalie.items() if sum(g.started for g in gs) >= 15]}
    first, last = skaters[0].date, skaters[-1].date
    monday = first + dt.timedelta(days=14 + (7 - (first + dt.timedelta(days=14)).weekday()) % 7)
    weeks = []
    while monday + dt.timedelta(days=7) <= last:
        weeks.append(monday)
        monday += dt.timedelta(days=7)

    import scripts.check_sigma as cs
    cs.SHAPE = {"C": 0, "LW": 0, "RW": 0, "D": 0, "G": args.goalies}
    rng = random.Random(args.seed)
    rows = []
    for _ in range(args.leagues):
        for roster in draft({"C": [], "LW": [], "RW": [], "D": [], **pool}, 16, rng):
            for monday in weeks:
                days = [monday + dt.timedelta(days=i) for i in range(7)]
                odds = {}
                for pid in roster["G"]:
                    team = team_of[pid]  # his last team (trades: as check_sigma)
                    past = [(d, g) for d, g in starts_by_team[team] if d < monday][-15:]
                    share = sum(g == pid for _, g in past) / len(past) if past else 0.5
                    x = project_goalie(g_priors.get(pid, g_fallback), [g for g in by_goalie[pid] if g.date < monday]).xfp
                    odds[pid] = (team, share, x)
                nights, counted = [], 0
                for d in days:
                    night = [(x, share) for pid, (team, share, x) in odds.items() if d in team_dates[team] and share > 0]
                    if night:
                        nights.append(night)
                    counted += min(SLOTS, sum(d in started[pid] for pid in roster["G"]))
                if not nights and not counted:
                    continue  # no games (a break)
                rows.append((*old_rule(nights), *new_rule(nights), counted, counted >= MIN_GOALIE_GAMES_PER_WEEK))
    return rows


def live() -> list[tuple]:
    """My team's weeks this season, from each Monday's first plan (state/board.json's
    history): its goalies' start odds then, against the starts that counted (the
    goalies on my roster each day, `ledger.my_days`, NHL game logs)."""
    from clients import nhl_stats  # noqa: F401  (the cache's session)
    import requests

    log = subprocess.run(["git", "log", "--reverse", "--format=%H", "--", "state/board.json"],
                         capture_output=True, text=True, check=True).stdout.split()
    firsts = {}
    for h in log:
        try:
            b = json.loads(subprocess.run(["git", "show", f"{h}:state/board.json"], capture_output=True,
                                          text=True, check=True).stdout)
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue
        day = dt.date.fromisoformat(b["date"])
        if day.weekday() == 0 and b["week"] not in firsts and b.get("players"):
            firsts[b["week"]] = b
    ledger = json.load(open("state/ledger.json"))
    positions = json.load(open("state/positions.json"))
    starts_of = {}

    def starts(pid: int) -> set[str]:
        if pid not in starts_of:
            r = requests.get(f"https://api-web.nhle.com/v1/player/{pid}/game-log/20262027/2", timeout=30)
            starts_of[pid] = {g["gameDate"] for g in r.json()["gameLog"] if g.get("gamesStarted")} if r.ok else set()
        return starts_of[pid]

    rows = []
    for week, b in sorted(firsts.items()):
        monday = dt.date.fromisoformat(b["date"])
        days = [(monday + dt.timedelta(days=i)).isoformat() for i in range(7)]
        if days[-1] >= dt.date.today().isoformat():
            continue  # not finished
        by_day = defaultdict(list)
        for p in b["players"].values():
            if p.get("owner") == "me" and p.get("goalie"):
                for s in p.get("starts", []):
                    if s["date"] in days:
                        by_day[s["date"]].append((s["xfp"], s["prob"]))
        nights = [by_day[d] for d in days if by_day[d]]
        counted = 0
        for d in days:
            mine = [pid for pid in ledger["my_days"].get(d, []) if "G" in positions.get(str(pid), [])]
            counted += min(SLOTS, sum(d in starts(pid) for pid in mine))
        rows.append((*old_rule(nights), *new_rule(nights), counted, counted >= MIN_GOALIE_GAMES_PER_WEEK))
        o, n = old_rule(nights), new_rule(nights)
        print(f"week {week}: old {o[0]:.1f} starts, P {o[1]:.3f}; new {n[0]:.1f}, P {n[1]:.3f}; actual {counted}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--season", type=int, default=20252026)
    parser.add_argument("--leagues", type=int, default=8)
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--goalies", type=int, default=3, help="goalies a team carries")
    parser.add_argument("--live", action="store_true", help="this season's logged Monday plans, my team")
    args = parser.parse_args()
    if args.live:
        report("live, my team, Monday plans", live())
    else:
        report(f"{args.season}, {args.leagues} leagues, {args.goalies} goalies a team", seasons(args))


if __name__ == "__main__":
    main()
