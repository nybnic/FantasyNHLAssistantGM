"""Who starts a back-to-back's second night, seen before the first: does carrying the
first night's odds into it beat reading it off the shares alone? (2026-12-31, Nico on
Knight's 0.40 + 0.39 after a loss: "the summed start probability should be close to
100%".)

Each back-to-back of three seasons, for every goalie with a start in his team's last
10, on the starts before it. Night 1: his share moved by each goalie's last result
and form (availability.with_form), as live. Night 2, availability.second_of_back_to_back:
- share: without `first`, everyone's share on night 1 (live until 2026-12-31);
- carried: with it (live since).
A projection's stand-in: his starts last season / 82 (10+ starts). Not in it: injuries,
who was dressed and DFO's confirmed starters. Log loss gains with the SE clustered by
team and season.

    python -m scripts.check_back_to_back           # ~15 s
"""
from __future__ import annotations

import math
from collections import defaultdict
from statistics import mean

from clients import nhl_stats
from engine import availability
from scripts.fit_goalie_form import FORM_STARTS

SEASONS = {20232024: 20222023, 20242025: 20232024, 20252026: 20242025}  # season -> its projections' season
MIN_STARTS = 10  # last season, to have a projection
FIRST_GAME = 12  # a team's games before it, so its last 10 are this season's


def team_games(season: int) -> dict[str, list[dict]]:
    """team -> its games in order: date, starter, his result, goals saved above average."""
    apps = nhl_stats.goalie_games(season, today=nhl_stats.season_window(season)[1])
    league_sv = sum(g.stats["sv"] for g in apps) / sum(g.shots_against for g in apps)
    by_game = defaultdict(list)
    for g in apps:
        by_game[(g.team, g.date)].append(g)
    out = defaultdict(list)
    for (team, date), gs in sorted(by_game.items(), key=lambda kv: kv[0][1]):
        starters = [g for g in gs if g.started]
        if len(starters) == 1:
            s = starters[0]
            out[team].append({"date": date, "starter": s.player_id,
                              "result": availability.start_result(s, len(gs) > 1),
                              "gsaa": s.stats["sv"] - league_sv * s.shots_against})
    return out


def pairs(games: list[dict], projected: dict[int, float]) -> list[dict]:
    """A row per goalie and back-to-back: his share, both nights' odds, his starts."""
    rows = []
    for i in range(FIRST_GAME, len(games) - 1):
        gap = [(games[k + 1]["date"] - games[k]["date"]).days for k in (i - 1, i)]
        if gap[1] != 1 or gap[0] == 1:
            continue
        before = games[:i]
        ids = sorted({g["starter"] for g in before[-availability.RECENT_STARTS:]})
        if len(ids) < 2:
            continue
        starts = [(g["date"], g["starter"]) for g in before]
        share = {p: availability.start_share(p, games[i]["date"], None, starts,
                                             projected.get(p, availability.NO_PROJECTION_SHARE)) for p in ids}
        over = max(1.0, sum(share.values()))
        share = {p: s / over for p, s in share.items()}
        odds, lost = {}, {}
        for p in ids:
            own = [g for g in before if g["starter"] == p]
            ago = next(n for n, g in enumerate(reversed(before), 1) if g["starter"] == p)
            form = availability.StartForm(own[-1]["result"], ago, sum(g["gsaa"] for g in own[-FORM_STARTS:]))
            odds[p], lost[p] = availability.form_odds(form, 1), ago == 1 and own[-1]["result"] != "W"
        first = {p: availability.with_form(share[p], odds[p], [(share[q], odds[q]) for q in ids if q != p])
                 for p in ids}
        for p in ids:
            mates = {q: share[q] for q in ids if q != p}
            rows.append({"share": share[p], "first": first[p], "lost": lost[p],
                         "by_share": availability.second_of_back_to_back(share[p], mates),
                         "carried": availability.second_of_back_to_back(share[p], mates, (first[p], {
                             q: first[q] for q in mates})),
                         "started": (games[i]["starter"] == p, games[i + 1]["starter"] == p)})
    return rows


def _loss(started: bool, p: float) -> float:
    p = min(max(p, 0.01), 0.99)
    return -math.log(p if started else 1 - p)


def _line(label: str, rows: list[dict]) -> str:
    clusters = defaultdict(list)
    for r in rows:
        clusters[r["cluster"]].append(_loss(r["started"][1], r["by_share"]) - _loss(r["started"][1], r["carried"]))
    gain = sum(map(sum, clusters.values())) / len(rows)
    se = sum((sum(v) - gain * len(v)) ** 2 for v in clusters.values()) ** 0.5 / len(rows)
    return (f"{label:34}{len(rows):6}  both nights: by share {mean(r['first'] + r['by_share'] for r in rows):.2f}, "
            f"carried {mean(r['first'] + r['carried'] for r in rows):.2f}, made {mean(sum(r['started']) for r in rows):.2f}"
            f"   night 2 log loss gain {gain:+.4f} ({se:.4f})")


def main() -> None:
    rows = []
    for season, last in SEASONS.items():
        starts = defaultdict(int)
        for g in nhl_stats.goalie_games(last):
            starts[g.player_id] += g.started
        projected = {p: min(n / 82, 0.85) for p, n in starts.items() if n >= MIN_STARTS}
        for team, games in team_games(season).items():
            rows += [{**r, "season": season, "cluster": (season, team)} for r in pairs(games, projected)]
    print(_line("all", rows))
    for season in SEASONS:
        print(_line(str(season), [r for r in rows if r["season"] == season]))
    print(_line("share 0.5-0.7, just lost (Knight)", [r for r in rows if 0.5 <= r["share"] < 0.7 and r["lost"]]))


if __name__ == "__main__":
    main()
