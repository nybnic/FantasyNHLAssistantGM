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

`--odds live` adds the live model's start odds (`availability.goalie` as
`matchup._player_day` calls it, as of each Monday): the last 10 blended with a
prior, each goalie's own last start and form (`OWN_START_ODDS`, `FORM_ODDS`) by
team games ahead, back-to-backs. Not replayed: DFO (no archive for past seasons:
the prior is his share of last season's team games, as DFO's projected starts
stand in for live; no confirmations, no injury news, so no absences). Also each
game's start odds against who started (Brier, log loss, by bin).

    python -m scripts.check_goalie_min                       # 2025-26, 8 leagues, 3 goalies
    python -m scripts.check_goalie_min --odds live           # the live start odds too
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


def report(name: str, rows: list[tuple], labels: tuple[str, ...] = ("old (top 2)", "new (fills in)")) -> None:
    """rows: (starts, P(min)) per variant in `labels`' order, then actual starts, made."""
    if not rows:
        print(f"{name}: no team-weeks")
        return
    n, a, m = len(rows), 2 * len(labels), 2 * len(labels) + 1
    made = sum(r[m] for r in rows)
    print(f"\n== {name}: {n} team-weeks, minimum made {made} ({made / n:.1%}), missed {n - made} ==")
    print(f"starts that counted: actual {mean(r[a] for r in rows):.2f} a week")
    for i, label in enumerate(labels):
        s, p = 2 * i, 2 * i + 1
        pred_miss = sum(1 - r[p] for r in rows)
        brier = mean((r[p] - r[m]) ** 2 for r in rows)
        ll = -mean(math.log(max(1e-6, r[p] if r[m] else 1 - r[p])) for r in rows)
        bias = mean(r[s] - r[a] for r in rows)
        se = (sum((r[s] - r[a] - bias) ** 2 for r in rows) / (n - 1) / n) ** 0.5 if n > 1 else math.nan
        print(f"  {label:17} starts {mean(r[s] for r in rows):.2f} (vs actual {bias:+.2f} +/- {se:.2f}), "
              f"misses predicted {pred_miss:.1f} vs {n - made}, Brier {brier:.4f}, log loss {ll:.4f}")
    for i in range(1, len(labels)):
        diff = [(r[2 * i + 1] - r[m]) ** 2 - (r[2 * i - 1] - r[m]) ** 2 for r in rows]
        sd = (sum((x - mean(diff)) ** 2 for x in diff) / (n - 1)) ** 0.5 if n > 1 else math.nan
        print(f"  Brier {labels[i]} - {labels[i - 1]} {mean(diff):+.4f} +/- {sd / n ** 0.5:.4f} (paired SE)")
    print("  by predicted P(min): n, predicted, made per variant (" + " | ".join(labels) + ")")
    for lo, hi in ((0, .7), (.7, .85), (.85, .95), (.95, .99), (.99, 1.01)):
        cells = []
        for i in range(len(labels)):
            p = 2 * i + 1
            b = [r for r in rows if lo <= r[p] < hi]
            cells.append(f"{len(b):5d} {mean(r[p] for r in b):6.3f} {mean(r[m] for r in b):6.3f}" if b
                         else f"{0:5d} {'-':>6} {'-':>6}")
        print(f"  {lo:.2f}-{min(hi, 1):.2f}   " + "   |".join(cells))


def report_games(name: str, games: dict[str, list[tuple[float, bool]]]) -> None:
    """Each goalie-game's start odds against whether he started."""
    print(f"\n== {name}: each game's start odds against who started ==")
    for label, rows in games.items():
        n = len(rows)
        started = sum(s for _, s in rows)
        brier = mean((p - s) ** 2 for p, s in rows)
        ll = -mean(math.log(min(1 - 1e-6, max(1e-6, p if s else 1 - p))) for p, s in rows)
        print(f"  {label:12} {n} goalie-games, starts predicted {sum(p for p, _ in rows):.0f} vs {started}, "
              f"Brier {brier:.4f}, log loss {ll:.4f}")
        for lo, hi in ((0, .2), (.2, .4), (.4, .6), (.6, .8), (.8, 1.01)):
            b = [(p, s) for p, s in rows if lo <= p < hi]
            if b:
                print(f"    {lo:.1f}-{min(hi, 1):.1f}  n {len(b):6d}  predicted {mean(p for p, _ in b):.3f}  "
                      f"started {mean(s for _, s in b):.3f}")


def live_week(pid: int, team: str, monday: dt.date, game_days: list[dt.date], team_dates: set,
              past: list[tuple[dt.date, int]], prior, forms: dict) -> list[float]:
    """His live start odds for each of `game_days` (his team's games this week),
    as of `monday`: `availability.goalie` as `matchup._player_day` calls it, with
    no DFO (no line info, no confirmation). `past` is his team's (date, starter)
    before Monday; `forms` each goalie's StartForm as of Monday (team, form)."""
    from engine import availability as av

    recent = {g for _, g in past[-av.RECENT_STARTS:]}

    def own(g):
        t, f = forms.get(g, (None, None))
        return f if t == team and g in recent else None

    out = []
    for d in game_days:
        ahead = (d - monday).days
        games = av.games_ahead(ahead, d == game_days[0])
        mine, mates = own(pid), []
        if mine:
            mates = [(av.start_share(g, d, None, past, prior(g)), av.form_odds(own(g), games))
                     for g in recent if g != pid and own(g) is not None]
        a = av.goalie(pid, "", d, None, None, past, prior(pid), ahead, None, form=(mine, av.form_odds(mine, games), mates))
        prob = a.prob
        if d > monday and d - dt.timedelta(days=1) in team_dates and prob:
            prob = av.second_of_back_to_back(av.start_share(pid, d, None, past, prior(pid)))
        out.append(prob)
    return out


def forms_as_of(monday: dt.date, starts_by_team: dict, by_goalie: dict, relieved: set, league_sv: float) -> dict:
    """Each goalie's (team, StartForm) as of `monday`, as `model.context.build`."""
    from engine import availability as av

    out = {}
    for pid, gs in by_goalie.items():
        starts = [g for g in gs if g.started and g.date < monday]
        if not starts:
            continue
        g = starts[-1]
        dates = [d for d, _ in starts_by_team[g.team] if d < monday]
        if g.date not in dates:
            continue
        out[pid] = (g.team, av.StartForm(
            av.start_result(g, (g.team, g.game_id) in relieved), len(dates) - dates.index(g.date),
            sum(x.stats["sv"] - league_sv * x.shots_against for x in starts[-av.FORM_STARTS:])))
    return out


def seasons(args, per_game: dict | None = None) -> list[tuple]:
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
    live = args.odds == "live"
    if live:
        last = nhl_stats.goalie_games(history[0])
        league_sv = sum(g.stats["sv"] for g in last) / sum(g.shots_against for g in last)
        last_starts = defaultdict(int)
        for g in last:
            last_starts[g.player_id] += g.started
        prior_of = {pid: min(n / 82, 0.85) for pid, n in last_starts.items()}  # DFO's projected starts stand-in
        apps = defaultdict(int)
        for g in goalies:
            apps[(g.team, g.game_id)] += 1
        relieved = {k for k, n in apps.items() if n > 1}
        forms_cache = {}
    pool = {"G": [(project_goalie(g_priors.get(pid, g_fallback), []).xfp, pid)
                  for pid, gs in by_goalie.items() if sum(g.started for g in gs) >= 15]}
    first, last = skaters[0].date, skaters[-1].date
    monday = first + dt.timedelta(days=14 + (7 - (first + dt.timedelta(days=14)).weekday()) % 7)
    weeks = []
    while monday + dt.timedelta(days=7) <= last:
        weeks.append(monday)
        monday += dt.timedelta(days=7)

    for seq in starts_by_team.values():
        seq.sort()

    def past_all(team, monday):
        return [(d, g) for d, g in starts_by_team[team] if d < monday]

    import scripts.check_sigma as cs
    cs.SHAPE = {"C": 0, "LW": 0, "RW": 0, "D": 0, "G": args.goalies}
    rng = random.Random(args.seed)
    rows = []
    for _ in range(args.leagues):
        for roster in draft({"C": [], "LW": [], "RW": [], "D": [], **pool}, 16, rng):
            for monday in weeks:
                days = [monday + dt.timedelta(days=i) for i in range(7)]
                odds, live_p = {}, {}
                if live and monday not in forms_cache:
                    forms_cache[monday] = forms_as_of(monday, starts_by_team, by_goalie, relieved, league_sv)
                for pid in roster["G"]:
                    team = team_of[pid]  # his last team (trades: as check_sigma)
                    past = [(d, g) for d, g in starts_by_team[team] if d < monday][-15:]
                    share = sum(g == pid for _, g in past) / len(past) if past else 0.5
                    x = project_goalie(g_priors.get(pid, g_fallback), [g for g in by_goalie[pid] if g.date < monday]).xfp
                    odds[pid] = (team, share, x)
                    if live:
                        game_days = [d for d in days if d in team_dates[team]]
                        ps = live_week(pid, team, monday, game_days, team_dates[team], past_all(team, monday),
                                       prior_of.get, forms_cache[monday])
                        live_p[pid] = dict(zip(game_days, ps))
                nights, live_nights, counted = [], [], 0
                for d in days:
                    night = [(x, share) for pid, (team, share, x) in odds.items() if d in team_dates[team] and share > 0]
                    if night:
                        nights.append(night)
                    if live:
                        ln = [(odds[pid][2], ps[d]) for pid, ps in live_p.items() if d in ps and ps[d] > 0]
                        if ln:
                            live_nights.append(ln)
                    for pid, (team, share, x) in odds.items():
                        if d in team_dates[team] and per_game is not None:
                            per_game["share (15)"].append((share, d in started[pid]))
                            if live:
                                per_game["live"].append((live_p[pid][d], d in started[pid]))
                    counted += min(SLOTS, sum(d in started[pid] for pid in roster["G"]))
                if not nights and not counted:
                    continue  # no games (a break)
                extra = new_rule(live_nights) if live else ()
                rows.append((*old_rule(nights), *new_rule(nights), *extra, counted,
                             counted >= MIN_GOALIE_GAMES_PER_WEEK))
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
    parser.add_argument("--odds", choices=("share", "live"), default="share",
                        help="live: the live model's start odds too (availability.goalie)")
    args = parser.parse_args()
    if args.live:
        report("live, my team, Monday plans", live())
    else:
        per_game = defaultdict(list)
        labels = ("old (top 2)", "new (fills in)") + (("new, live odds",) if args.odds == "live" else ())
        name = f"{args.season}, {args.leagues} leagues, {args.goalies} goalies a team"
        report(name, seasons(args, per_game), labels)
        report_games(name, per_game)


if __name__ == "__main__":
    main()
