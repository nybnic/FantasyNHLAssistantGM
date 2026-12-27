"""How a goalie's share of his team's starts is read, against who then started
(2026-12-27, the plan's Commesso for Knight: the stand-in for the starter himself).

A starter who sat out sick has starts missing from his team's last 10, so he read
as one losing his job; and a goalie with no preseason projection took a 0.65
starter's prior whenever DFO's chart had him first, as a sick starter's stand-in
does, so a team's shares could sum to 1.2. Compared, for every goalie dressed for a
game, on the games from it on:
- was: all his team's last 10 starts; no projection = 0.65 first on the chart (here,
  the most starts of the last 3), 0.35 second;
- backup: no projection = NO_PROJECTION_SHARE;
- dressed: his share over the games he dressed for, if he has a projection;
- now (availability.start_share): both, and a team's shares capped at a sum of 1.
A projection's stand-in: his starts last season / 82 (10+ starts). Gains are in log
loss, with the SE clustered by team and 8-game stretch. No back-to-backs.

    python -m scripts.check_goalie_return          # box scores once (~5 min), then ~5 s
"""
from __future__ import annotations

import math
from collections import defaultdict

from clients import nhl_gamecenter, nhl_stats
from engine import availability
from scripts.fit_goalie_form import FORM_STARTS

SEASONS = {20242025: 20232024, 20252026: 20242025}  # season -> the one its projections come from
AHEAD = (1, 3, 6, 12, 25)  # the n-th game from this one
VARIANTS = ("was", "backup", "dressed", "now")
FIRST_SHARE = 0.65  # the prior of a goalie first on DFO's chart, until 2026-12-27
MIN_STARTS = 10  # last season, to have a projection


def team_games(season: int) -> dict[str, list[dict]]:
    """team -> its games in order: date, starter, his result and goals saved
    above average, the goalies dressed."""
    apps = nhl_stats.goalie_games(season, today=nhl_stats.season_window(season)[1])
    league_sv = sum(g.stats["sv"] for g in apps) / sum(g.shots_against for g in apps)
    dressed = nhl_gamecenter.dressed_goalies(apps)
    by_game = defaultdict(list)
    for g in apps:
        by_game[(g.team, g.game_id)].append(g)
    out = defaultdict(list)
    for (team, _), gs in by_game.items():
        starters = [g for g in gs if g.started]
        if len(starters) == 1 and gs[0].date in dressed.get(team, {}):
            s = starters[0]
            out[team].append({"date": s.date, "starter": s.player_id, "dressed": dressed[team][s.date],
                              "result": availability.start_result(s, len(gs) > 1),
                              "gsaa": s.stats["sv"] - league_sv * s.shots_against})
    return {t: sorted(gs, key=lambda g: g["date"]) for t, gs in out.items()}


def odds(games: list[dict], i: int, k: int, variant: str, projected: dict[int, float]) -> dict[int, float]:
    """Each goalie dressed for game i -> his odds to start the k-th game from it (1 = game i)."""
    before = games[:i]
    here = games[i]["dressed"]
    last = [g["starter"] for g in before[-3:]]
    first = max(here, key=lambda p: (last.count(p), projected.get(p, 0)))
    share, weight = {}, {}
    for pid in here:
        prior = projected.get(pid)
        there = before
        if prior is None:
            prior = FIRST_SHARE if pid == first and variant in ("was", "dressed") else availability.NO_PROJECTION_SHARE
        elif variant in ("dressed", "now"):
            there = [g for g in before if pid in g["dressed"]]
        share[pid] = availability.start_share(pid, games[i]["date"], None,
                                              [(g["date"], g["starter"]) for g in there], prior)
        own = [g for g in before if g["starter"] == pid]
        form = None
        if own and any(g["starter"] == pid for g in before[-availability.RECENT_STARTS:]):
            ago = next(n for n, g in enumerate(reversed(before), 1) if g["starter"] == pid)
            form = availability.StartForm(own[-1]["result"], ago, sum(g["gsaa"] for g in own[-FORM_STARTS:]))
        weight[pid] = max(share[pid], 1e-3) * availability.form_odds(form, k)
    total = min(sum(share.values()), 1.0) if variant == "now" else sum(share.values())
    whole = sum(weight.values())
    return {pid: min(w / whole * total, availability.CONFIRMED_START) for pid, w in weight.items()}


def _loss(started: bool, p: float) -> float:
    p = min(max(p, 0.01), 0.99)
    return -math.log(p if started else 1 - p)


def _line(label: str, rows: list[tuple]) -> None:
    n = len(rows)
    print(f"  {label:26s} n={n:4d} started {sum(r[1] for r in rows) / n:.2f}", end="")
    for v in VARIANTS:
        by_cluster = defaultdict(float)
        for cluster, started, p in rows:
            by_cluster[cluster] += _loss(started, p["was"]) - _loss(started, p[v])
        gain, se = sum(by_cluster.values()) / n, math.sqrt(sum(x * x for x in by_cluster.values())) / n
        print(f"  | {v} {sum(p[v] for *_, p in rows) / n:.2f}" + (f" gain {gain:+.3f} ({se:.3f})" if v != "was" else ""),
              end="")
    print()


def main() -> None:
    rows = defaultdict(list)
    for season, last in SEASONS.items():
        starts = defaultdict(int)
        for g in nhl_stats.goalie_games(last):
            starts[g.player_id] += g.started
        projected = {pid: min(n / 82, 0.85) for pid, n in starts.items() if n >= MIN_STARTS}
        for team, games in team_games(season).items():
            for i in range(11, len(games)):
                here = games[i]["dressed"]
                recent = [g["starter"] for g in games[i - 3:i]]
                first = max(here, key=lambda p: (recent.count(p), projected.get(p, 0)))
                stand_in = first not in projected and any(p in projected for p in here)
                for k in AHEAD:
                    t = i + k - 1
                    if t >= len(games) or (games[t]["date"] - games[t - 1]["date"]).days == 1:
                        continue
                    p = {v: odds(games, i, k, v, projected) for v in VARIANTS}
                    for pid in here:
                        row = ((season, team, i // 8), games[t]["starter"] == pid, {v: p[v][pid] for v in VARIANTS})
                        rows[(k, str(season))].append(row)
                        if stand_in:
                            rows[(k, "no projection, first" if pid == first else "his projected partner")].append(row)
    for k in AHEAD:
        print(f"== game {k} from today ==")
        for label in [str(s) for s in SEASONS] + ["no projection, first", "his projected partner"]:
            _line(label, rows[(k, label)])


if __name__ == "__main__":
    main()
