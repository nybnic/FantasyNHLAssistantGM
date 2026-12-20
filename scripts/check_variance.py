"""Is a skater's game-to-game spread his own, or the league's 2.5 x xFP for everyone?

`engine/matchup.py` gives every skater game a variance of `SKATER_VARIANCE_PER_XFP` (2.5) x
his expected points. P(win) reads a team-week's spread from those, so a player-specific
ratio would matter if (1) it persists (a player's ratio in one half of his games predicts the
other half), (2) a forecast with it beats the constant on games not used to fit it, and (3)
the difference is big enough to move a team-week's sigma, which is what P(win) uses.

    python -m scripts.check_variance                 # 2024-25 fit, 2025-26 tested, and back
    python -m scripts.check_variance --min-games 40

Per season: the pooled ratio (each player's variance around his own mean over his mean,
games-weighted), by position and by how much of his scoring comes from goals and assists;
the split-half reliability of the ratio (odd vs even games, Spearman-Brown); then the
forecast test: from the first half of the season (by date), each player's ratio shrunk toward
the league's (`w`, fit on the other season), against the constant, on the second half's squared
deviations from the first half's mean (mean squared error; realized variance is noisy but
unbiased, so the comparison is fair). Last, team-week sigma: random 10-skater lineups of
the season's top 300, 3.5 games each, with per-player ratios vs the constant.
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import random
import statistics
from collections import defaultdict

from clients import nhl_stats
from config.league import SKATER_WEIGHTS, fantasy_points
from engine.matchup import SKATER_VARIANCE_PER_XFP

SEASONS = (20242025, 20252026)
TODAY = dt.date(2026, 12, 20)
SHRINK_GRID = [i / 20 for i in range(21)]


def player_games(season: int) -> dict[int, list[tuple[dt.date, float, float, str]]]:
    """Player id -> [(date, fantasy points, points from goals and assists, position)], by date."""
    out: dict[int, list] = defaultdict(list)
    for g in nhl_stats.skater_games(season, today=TODAY):
        scoring = fantasy_points({k: g.stats.get(k, 0) for k in ("g", "a")}, SKATER_WEIGHTS)
        out[g.player_id].append((g.date, fantasy_points(g.stats, SKATER_WEIGHTS), scoring, g.position))
    for gs in out.values():
        gs.sort()
    return out


def ratio(points: list[float]) -> tuple[float, float] | None:
    """(mean, variance / mean) of a player's games, None when his mean is ~0."""
    if len(points) < 2:
        return None
    m = statistics.fmean(points)
    return (m, statistics.variance(points) / m) if m > 0.2 else None


def pooled(rows: list[list[float]]) -> float:
    """Games-weighted variance over mean: sum of squared deviations / sum of games' means."""
    ss = sum(sum((x - statistics.fmean(p)) ** 2 for x in p) for p in rows)
    mean_total = sum(statistics.fmean(p) * (len(p) - 1) for p in rows)
    return ss / mean_total if mean_total else float("nan")


def reliability(players: dict[int, list], min_games: int) -> tuple[float, int]:
    """Spearman-Brown split-half reliability of the ratio (odd vs even games)."""
    pairs = []
    for gs in players.values():
        if len(gs) < min_games:
            continue
        pts = [x[1] for x in gs]
        a, b = ratio(pts[0::2]), ratio(pts[1::2])
        if a and b:
            pairs.append((a[1], b[1]))
    r = statistics.correlation([p[0] for p in pairs], [p[1] for p in pairs])
    return 2 * r / (1 + r), len(pairs)


def halves(players: dict[int, list], min_games: int) -> list[tuple[float, float, list[float]]]:
    """Per player: (first-half mean, first-half ratio, second-half points), halves by date."""
    out = []
    for gs in players.values():
        if len(gs) < min_games:
            continue
        pts = [x[1] for x in gs]
        first, second = pts[:len(pts) // 2], pts[len(pts) // 2:]
        fr = ratio(first)
        if fr:
            out.append((fr[0], fr[1], second))
    return out


def forecast_error(rows, base: float, w: float) -> float:
    """Mean squared error of predicted vs realized squared deviations, per second-half game."""
    err, n = 0.0, 0
    for m, r, second in rows:
        pred = (base + w * (r - base)) * m
        for x in second:
            err += ((x - m) ** 2 - pred) ** 2
            n += 1
    return err / n


def paired_se(rows, base: float, w: float) -> tuple[float, float]:
    """Difference in forecast error (per player, games-weighted), shrunk minus constant, and its SE."""
    diffs, weights = [], []
    for m, r, second in rows:
        pred_c, pred_w = base * m, (base + w * (r - base)) * m
        d = sum(((x - m) ** 2 - pred_w) ** 2 - ((x - m) ** 2 - pred_c) ** 2 for x in second) / len(second)
        diffs.append(d)
        weights.append(len(second))
    total = sum(weights)
    mean = sum(d * k for d, k in zip(diffs, weights)) / total
    var = sum(k * k * (d - mean) ** 2 for d, k in zip(diffs, weights)) / total ** 2
    return mean, math.sqrt(var)


def team_sigma(players: dict[int, list], base: float, w: float, seed: int = 7) -> tuple[float, float, float]:
    """Team-week sigma with per-player (shrunk) ratios against the constant: mean ratio of the two,
    its spread across 2000 random 10-skater lineups, and the largest gap."""
    top = sorted(((statistics.fmean([x[1] for x in gs]), ratio([x[1] for x in gs])) for gs in players.values()
                  if len(gs) >= 40 and ratio([x[1] for x in gs])), key=lambda t: -t[0])[:300]
    rng = random.Random(seed)
    ratios = []
    for _ in range(2000):
        team = rng.sample(top, 10)
        var_c = sum(3.5 * base * m for m, _ in team)
        var_p = sum(3.5 * (base + w * (r[1] - base)) * m for m, r in team)
        ratios.append(math.sqrt(var_p / var_c))
    return statistics.fmean(ratios), statistics.pstdev(ratios), max(abs(x - 1) for x in ratios)


def by_group(players: dict[int, list], min_games: int) -> dict[str, tuple[float, int]]:
    groups: dict[str, list[list[float]]] = defaultdict(list)
    for gs in players.values():
        if len(gs) < min_games:
            continue
        pts = [x[1] for x in gs]
        if statistics.fmean(pts) <= 0.2:
            continue
        share = sum(x[2] for x in gs) / sum(pts)
        groups["D" if gs[0][3] == "D" else "F"].append(pts)
        groups["scoring under 40%" if share < 0.4 else "scoring 40-55%" if share < 0.55 else "scoring 55%+"].append(pts)
    return {k: (pooled(v), len(v)) for k, v in groups.items()}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--min-games", type=int, default=40)
    args = ap.parse_args()
    data = {s: player_games(s) for s in SEASONS}
    for s, players in data.items():
        rows = [[x[1] for x in gs] for gs in players.values() if len(gs) >= args.min_games
                and statistics.fmean([x[1] for x in gs]) > 0.2]
        rel, n = reliability(players, args.min_games)
        print(f"\n{s}: {n} skaters with {args.min_games}+ games; pooled variance / mean {pooled(rows):.2f} "
              f"(the model: {SKATER_VARIANCE_PER_XFP})")
        for k, (v, m) in sorted(by_group(players, args.min_games).items()):
            print(f"  {k:<18} {v:.2f}  ({m})")
        print(f"  split-half reliability of a player's ratio: {rel:.2f}")
    for fit, test in (SEASONS, SEASONS[::-1]):
        fit_rows, test_rows = halves(data[fit], args.min_games), halves(data[test], args.min_games)
        base = SKATER_VARIANCE_PER_XFP
        w = min(SHRINK_GRID, key=lambda w: forecast_error(fit_rows, base, w))
        d, se = paired_se(test_rows, base, w)
        const, shrunk = forecast_error(test_rows, base, 0.0), forecast_error(test_rows, base, w)
        mean, spread, worst = team_sigma(data[test], base, w)
        print(f"\nFit on {fit}, tested on {test}: weight on a player's own ratio w = {w:.2f}")
        print(f"  second-half forecast error, constant {const:.2f} vs own ratio {shrunk:.2f}: "
              f"{d:+.3f} ({se:.3f}) per game")
        print(f"  team-week sigma, own ratios / constant: {mean:.3f} on average, spread {spread:.3f}, "
              f"largest gap {worst:.3f} (2000 random 10-skater lineups of the top 300)")


if __name__ == "__main__":
    main()
