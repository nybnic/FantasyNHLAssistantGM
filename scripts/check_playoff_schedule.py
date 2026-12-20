"""Does a fantasy-playoff schedule edge, seen at the trade deadline, come true?

Nico (2026-12-20): "consider the light playoff schedule for heavy if equal value - test it". A
trade at equal value that swaps a player whose team plays few games in weeks 24-26 for one
whose team plays many gains exactly the schedule's games, if they come true. Late in the NHL
season they may not: teams that have clinched rest players, others are out of it, injuries pile
up. So, on past seasons laid out like ours (the fantasy playoffs = the three Mon-Sun weeks ending
about 11 days before the NHL's last regular-season game; the deadline 12 days before them):

    python -m scripts.check_playoff_schedule                  # 2023-24 to 2025-26
    python -m scripts.check_playoff_schedule --top 300

For the deadline's top skaters by projection (history priors aged, this season's games, as
`check_form`; active in the 14 days before the deadline):
- games: the share of their team's scheduled games they played, by how many their team had;
- points: realized fantasy points in the three weeks regressed on the projection at an average
  schedule (x * mean games) and on the schedule's edge (x * (team games - mean)). If the edge's
  slope matches the level's, a schedule edge comes true like a talent edge of the same size;
- equal value: pairs within 0.3 a game of each other whose teams' games differ by 2+, the
  heavy one's points minus the light one's, against what was projected.
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import math
import statistics
from collections import defaultdict

import numpy as np

from clients import nhl_stats
from config.league import SKATER_WEIGHTS, fantasy_points
from model.projections import aged, project_skater, skater_priors
from scripts.backtest import history_of

SEASONS = (20232024, 20242025, 20252026)
TODAY = dt.date(2026, 12, 20)
TAIL_DAYS = 11  # 2026-27: the fantasy playoffs end Apr 4, the NHL ~11 days later
DEADLINE_BEFORE = 12  # 2026-27: the deadline Mar 3, week 24 starts Mar 15
ACTIVE_DAYS = 14
MIN_GAMES = 20
PAIR_WITHIN = 0.3
PAIR_GAMES = 2


def fp(game) -> float:
    return fantasy_points(game.stats, SKATER_WEIGHTS)


def calendar(games) -> tuple[dt.date, list[dt.date]]:
    """(the deadline, the fantasy playoffs' 21 days) for a season's games."""
    last = max(g.date for g in games)
    end = last - dt.timedelta(days=TAIL_DAYS)
    end -= dt.timedelta(days=(end.weekday() + 1) % 7)  # back to a Sunday
    first = end - dt.timedelta(days=20)
    return first - dt.timedelta(days=DEADLINE_BEFORE), [first + dt.timedelta(days=i) for i in range(21)]


def records(season: int, top: int) -> list[dict]:
    history = [nhl_stats.skater_games(s, today=TODAY) for s in history_of(season)]
    priors, fallback = skater_priors(history)
    games = nhl_stats.skater_games(season, today=TODAY)
    born = {}
    for s in (season, *history_of(season)):
        born.update(nhl_stats.skater_birth_dates(s))
    deadline, days = calendar(games)
    window = set(days)
    team_days: dict[str, set[dt.date]] = defaultdict(set)
    by_player: dict[int, list] = defaultdict(list)
    for g in games:
        team_days[g.team].add(g.date)
        by_player[g.player_id].append(g)
    start = dt.date(season // 10_000, 10, 1)
    rows = []
    for pid, gs in by_player.items():
        gs.sort(key=lambda g: g.date)
        past = [g for g in gs if g.date < deadline]
        if len(past) < MIN_GAMES or (deadline - past[-1].date).days > ACTIVE_DAYS:
            continue
        group = "D" if gs[0].position == "D" else "F"
        b = born.get(pid)
        prior = aged(priors.get(pid) or fallback[group], (start - b).days / 365.25 if b else None)
        team = past[-1].team  # his team at the deadline
        later = [g for g in gs if g.date in window]
        rows.append({"pid": pid, "name": gs[0].name, "team": team, "x": project_skater(prior, past).xfp,
                     "scheduled": len(team_days[team] & window), "played": len(later),
                     "points": sum(fp(g) for g in later), "moved": any(g.team != team for g in later)})
    rows.sort(key=lambda r: -r["x"])
    return [r for r in rows[:top] if not r["moved"]]


def ols(y: np.ndarray, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Coefficients and heteroskedasticity-robust (HC1) standard errors."""
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    n, k = X.shape
    bread = np.linalg.inv(X.T @ X)
    meat = (X * resid[:, None] ** 2).T @ X
    cov = bread @ meat @ bread * n / (n - k)
    return beta, np.sqrt(np.diag(cov))


def report(season: int, rows: list[dict]) -> dict:
    deadline, days = calendar(nhl_stats.skater_games(season, today=TODAY))
    sched = np.array([r["scheduled"] for r in rows], float)
    print(f"\n{season}: deadline {deadline}, fantasy playoffs {days[0]} - {days[-1]}, {len(rows)} skaters; "
          f"team games {sched.min():.0f}-{sched.max():.0f} (mean {sched.mean():.1f})")
    by = defaultdict(list)
    for r in rows:
        by[r["scheduled"]].append(r)
    for s in sorted(by):
        rs = by[s]
        print(f"  {s:>2} team games: {len(rs):>3} skaters, played {statistics.fmean(r['played'] for r in rs):.2f} "
              f"({statistics.fmean(r['played'] for r in rs) / s:.0%}), points {statistics.fmean(r['points'] for r in rs):.1f}, "
              f"projected {statistics.fmean(r['x'] * s for r in rs):.1f}")
    played = np.array([r["played"] for r in rows], float)
    beta, se = ols(played, np.column_stack([np.ones(len(rows)), sched]))
    print(f"  games played per extra team game: {beta[1]:.2f} ({se[1]:.2f})")
    x = np.array([r["x"] for r in rows])
    y = np.array([r["points"] for r in rows])
    level, edge = x * sched.mean(), x * (sched - sched.mean())
    beta, se = ols(y, np.column_stack([np.ones(len(rows)), level, edge]))
    print(f"  points: the projection's slope {beta[1]:.2f} ({se[1]:.2f}), the schedule edge's {beta[2]:.2f} ({se[2]:.2f})")
    pairs = []
    for a, b in itertools.combinations(rows, 2):
        if abs(a["x"] - b["x"]) <= PAIR_WITHIN and abs(a["scheduled"] - b["scheduled"]) >= PAIR_GAMES:
            heavy, light = (a, b) if a["scheduled"] > b["scheduled"] else (b, a)
            pairs.append((heavy["x"] * heavy["scheduled"] - light["x"] * light["scheduled"],
                          heavy["points"] - light["points"], heavy["pid"], light["pid"]))
    if pairs:
        proj = statistics.fmean(p[0] for p in pairs)
        real = statistics.fmean(p[1] for p in pairs)
        # SE: pairs share players, so cluster by the heavy player (a conservative cut)
        by_heavy = defaultdict(list)
        for p in pairs:
            by_heavy[p[2]].append(p[1])
        means = [statistics.fmean(v) for v in by_heavy.values()]
        se_real = statistics.stdev(means) / math.sqrt(len(means)) if len(means) > 1 else float("nan")
        print(f"  equal value (within {PAIR_WITHIN} a game), {PAIR_GAMES}+ games apart: {len(pairs)} pairs, "
              f"heavy - light projected {proj:+.1f} pts, realized {real:+.1f} ({se_real:.1f})")
    return {"level": beta[1], "edge": beta[2], "edge_se": se[2]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--top", type=int, default=300)
    ap.add_argument("--seasons", type=int, nargs="+", default=list(SEASONS))
    args = ap.parse_args()
    out = {s: report(s, records(s, args.top)) for s in args.seasons}
    w = [1 / v["edge_se"] ** 2 for v in out.values()]
    pooled = sum(wi * v["edge"] for wi, v in zip(w, out.values())) / sum(w)
    print(f"\nPooled schedule-edge slope: {pooled:.2f} ({1 / math.sqrt(sum(w)):.2f})")


if __name__ == "__main__":
    main()
