"""Do a goalie's starts before his team's last 10 say who starts next? (2026-12-31, Nico on
Greaves for Knight: his share read the last 10 and a preseason projection only, so Knight,
28 of 38 starts, was a 0.51 goalie and Talbot, 19 of 39 and no projection, a 0.35 one.)

As scripts/check_goalie_return.py: every goalie dressed for a game, on the games from it on,
his share over the games he dressed for, his form, a team's shares capped at 1. Each older
start counts `earlier` of a recent one (availability.EARLIER_WEIGHT). Fit on 2022-25,
checked on 2025-26. Gains over 0 in log loss, the SE clustered by team and season.

    python -m scripts.check_goalie_earlier         # box scores once (~6 min), then ~1 min
"""
from __future__ import annotations

import math
from collections import defaultdict

from clients import nhl_stats
from engine import availability
from scripts.check_goalie_return import MIN_STARTS, _loss, team_games
from scripts.fit_goalie_form import FORM_STARTS

SEASONS = {20222023: 20212022, 20232024: 20222023, 20242025: 20232024, 20252026: 20242025}
TEST = 20252026
AHEAD = (1, 3, 6, 12, 25)
WEIGHTS = (0.0, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1.0)


def odds(games: list[dict], i: int, projected: dict[int, float], weight: float) -> dict[int, dict[int, float]]:
    """k -> each goalie dressed for game i -> his odds to start the k-th game from it."""
    before, share, forms = games[:i], {}, {}
    for pid in games[i]["dressed"]:
        there = [g for g in before if pid in g["dressed"]] if pid in projected else before
        share[pid] = availability.start_share(pid, games[i]["date"], None, [(g["date"], g["starter"]) for g in there],
                                              projected.get(pid, availability.NO_PROJECTION_SHARE), earlier=weight)
        own = [g for g in before if g["starter"] == pid]
        forms[pid] = None
        if any(g["starter"] == pid for g in before[-availability.RECENT_STARTS:]):
            ago = next(n for n, g in enumerate(reversed(before), 1) if g["starter"] == pid)
            forms[pid] = availability.StartForm(own[-1]["result"], ago, sum(g["gsaa"] for g in own[-FORM_STARTS:]))
    total, out = min(sum(share.values()), 1.0), {}
    for k in AHEAD:
        w = {pid: max(s, 1e-3) * availability.form_odds(forms[pid], k) for pid, s in share.items()}
        out[k] = {pid: min(x / sum(w.values()) * total, availability.CONFIRMED_START) for pid, x in w.items()}
    return out


def gain(rows: list[dict], weight: float) -> tuple[float, float]:
    by = defaultdict(list)
    for r in rows:
        by[r["cluster"]].append(_loss(r["y"], r["p"][0.0]) - _loss(r["y"], r["p"][weight]))
    g = sum(map(sum, by.values())) / len(rows)
    return g, math.sqrt(sum((sum(v) - g * len(v)) ** 2 for v in by.values())) / len(rows)


def main() -> None:
    rows = []
    for season, last in SEASONS.items():
        starts = defaultdict(int)
        for g in nhl_stats.goalie_games(last):
            starts[g.player_id] += g.started
        projected = {pid: min(n / 82, 0.85) for pid, n in starts.items() if n >= MIN_STARTS}
        for team, games in team_games(season).items():
            for i in range(11, len(games)):
                by_weight = {w: odds(games, i, projected, w) for w in WEIGHTS}
                recent = [g["starter"] for g in games[i - 10:i]]
                for k in AHEAD:
                    t = i + k - 1
                    if t >= len(games) or (games[t]["date"] - games[t - 1]["date"]).days == 1:
                        continue
                    for pid in games[i]["dressed"]:
                        early = sum(g["starter"] == pid for g in games[:i - 10]) / (i - 10)
                        rows.append({"season": season, "cluster": (season, team), "k": k, "i": i,
                                     "y": games[t]["starter"] == pid, "projected": pid in projected,
                                     "more": early - recent.count(pid) / 10,
                                     "p": {w: by_weight[w][k][pid] for w in WEIGHTS}})
    fit = [r for r in rows if r["season"] != TEST]
    best = max(WEIGHTS, key=lambda w: gain(fit, w)[0])
    print(f"fit on 2022-25: {best}")
    groups = {"fit 2022-25": fit, "check 2025-26": [r for r in rows if r["season"] == TEST]}
    groups |= {str(s): [r for r in rows if r["season"] == s] for s in SEASONS}
    groups |= {f"game {k} from today": [r for r in rows if r["k"] == k] for k in AHEAD}
    groups |= {"team games 12-30": [r for r in rows if r["i"] < 30], "team games 31-50": [r for r in rows if 30 <= r["i"] < 50],
               "team games 51+": [r for r in rows if r["i"] >= 50]}
    groups |= {"no projection (Talbot)": [r for r in rows if not r["projected"]],
               "started 0.2+ more earlier": [r for r in rows if r["i"] >= 20 and r["more"] >= 0.2],
               "started 0.2+ less earlier": [r for r in rows if r["i"] >= 20 and r["more"] <= -0.2]}
    for name, rs in groups.items():
        print(f"{name:27} n {len(rs):6} started {sum(r['y'] for r in rs) / len(rs):.3f}, at 0 {sum(r['p'][0.0] for r in rs) / len(rs):.3f}, "
              f"at {best} {sum(r['p'][best] for r in rs) / len(rs):.3f} | "
              + "  ".join(f"{w}: {g:+.4f} ({se:.4f})" for w in WEIGHTS[1:] for g, se in [gain(rs, w)]))


if __name__ == "__main__":
    main()
