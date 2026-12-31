"""When an injured goalie may be back, his starts come from his teammates: does taking
them away beat leaving the teammates' shares as they were? (2026-12-31, Nico on
Wedgewood for Knight: Colorado's odds summed to 1.25 a night with Blackwood back in some.)

Every fifth game of a regular's absence (5+ starts of his team's last 10 to his last
appearance, 3+ team games missed since), for each teammate with a start in its last 10
and each later game of the season, all on what was known that day:
- was: availability.start_share with his absent starts, capped at 1 for the healthy ones;
- now: capped at 1 less the absent goalie's own odds (`back`).
Goalies traded since are left out; a season-ending injury is not. A projection's stand-in: his starts
last season / 82 (10+ starts). No form, back-to-backs or injury news. Gains in log
loss, the SE clustered by absence.

    python -m scripts.check_goalie_back            # ~20 s
"""
from __future__ import annotations

import math
from collections import defaultdict

from clients import nhl_stats
from engine import availability
from scripts.fit_goalie_absence import team_games

SEASONS = {20222023: 20212022, 20232024: 20222023, 20242025: 20232024, 20252026: 20242025}
BUCKETS = ((1, 6), (7, 20), (21, 41), (42, 200))
MIN_STARTS, EVERY, MISSED = 10, 5, 3


def rows(season: int, last: int) -> list[dict]:
    starts = defaultdict(int)
    for g in nhl_stats.goalie_games(last):
        starts[g.player_id] += g.started
    prior = {p: min(n / 82, 0.85) for p, n in starts.items() if n >= MIN_STARTS}
    teams = team_games(season)
    seen = defaultdict(set)
    for team, games in teams.items():
        for g in games:
            for p in g.appeared:
                seen[p].add(team)
    out = []
    for team, games in teams.items():
        for i in range(12, len(games) - 1):
            before, today = games[:i], games[i].date
            for hurt in {g.starter for g in before} - {None}:
                last_at = max(k for k, g in enumerate(before) if hurt in g.appeared)
                missed = i - 1 - last_at
                window = [g.starter for g in before[:last_at + 1]][-10:]
                if missed < MISSED or (missed - MISSED) % EVERY or window.count(hurt) < 5 or len(seen[hurt]) > 1:
                    continue
                mates = {g.starter for g in before[-10:]} - {None, hurt}
                log = [(g.date, g.starter) for g in before if g.starter]
                own = [(g.date, g.starter) for g in before[:last_at + 1] if g.starter]
                his = availability.start_share(hurt, today, None, own, prior.get(hurt, availability.NO_PROJECTION_SHARE))
                share = {p: availability.start_share(p, today, None, log, prior.get(p, availability.NO_PROJECTION_SHARE))
                         for p in mates}
                for g in games[i + 1:]:
                    if g.starter is None:
                        continue
                    days = (g.date - today).days
                    odds = availability.ahead(availability.return_curve(missed + 1), days, 0.0)
                    absent = availability.ABSENT_TO_TEAMMATES * his * (1 - odds)
                    healthy = sum(share.values())
                    for p, s in share.items():
                        out.append({"cluster": (season, team, hurt, last_at), "season": season, "days": days,
                                    "y": g.starter == p, "was": s * min(healthy + absent, 1) / healthy,
                                    "now": s * min(healthy + absent, 1 - odds * his) / healthy,
                                    "hurt": odds * his, "hurt_y": g.starter == hurt, "played": hurt in g.appeared,
                                    "odds": odds, "his": his, "missed": missed, "one": p == min(share)})
    return out


def _loss(started: bool, p: float) -> float:
    p = min(max(p, 0.01), 0.99)
    return -math.log(p if started else 1 - p)


def line(label: str, rs: list[dict]) -> None:
    by = defaultdict(list)
    for r in rs:
        by[r["cluster"]].append(_loss(r["y"], r["was"]) - _loss(r["y"], r["now"]))
    n = len(rs)
    gain = sum(map(sum, by.values())) / n
    se = math.sqrt(sum((sum(v) - gain * len(v)) ** 2 for v in by.values())) / n
    one = [r for r in rs if r["one"]]
    print(f"  {label:22} n {n:6} ({len(by):3} absences)  a teammate started {sum(r['y'] for r in rs) / n:.3f}: was "
          f"{sum(r['was'] for r in rs) / n:.3f}, now {sum(r['now'] for r in rs) / n:.3f}  gain {gain:+.4f} ({se:.4f})"
          f"  | the hurt one {sum(r['hurt_y'] for r in one) / len(one):.3f}, expected {sum(r['hurt'] for r in one) / len(one):.3f}")


def main() -> None:
    rs = [r for season, last in SEASONS.items() for r in rows(season, last)]
    line("all", rs)
    for s in SEASONS:
        line(str(s), [r for r in rs if r["season"] == s])
    for lo, hi in BUCKETS:
        line(f"{lo}-{hi} days on", [r for r in rs if lo <= r["days"] <= hi])


if __name__ == "__main__":
    main()
