"""Is P(win)'s spread right? Checked on the 2025-26 season (--season for another).

The weekly plan turns two teams' projected weeks into P(win) with a normal
model whose spread (sigma) comes from per-game variances (skater ~2.5 x xFP,
goalie start ~21) plus MODEL_SD_SHARE. If sigma is too small, every point
looks worth too much win probability, and so does every add.

Here: leagues of 16 teams snake-drafted on preseason projections (3 C, 2 LW,
2 RW, 4 D, 3 G each, NHL positions). Every Monday from week 3, each team's
week is projected the way engine/matchup.py does (projections from games
before that Monday, the best projected lineup each day, goalie start odds
from the team's starts so far, the goalie minimum) and scored on what the
lineup actually got. Skaters who didn't play in the week before count as out
(the bot sees injuries). Then:
- z = (actual - projected) / sigma per team-week: its SD should be ~1.
- Teams paired into matchups: predicted P(win) against how often it happened.

    python -m scripts.check_sigma            # 8 leagues
    python -m scripts.check_sigma --leagues 20
    python -m scripts.check_sigma --availability old   # skaters who played last week
        certain to play, the others left out (the replay before the return curves)
    python -m scripts.check_sigma --no-age             # priors not aged (replays before 2026-10-03)
    python -m scripts.check_sigma --ahead 2            # projected 2 weeks before (the plan's weeks ahead)
    python -m scripts.check_sigma --season 20242025
    python -m scripts.check_sigma --from-day 6 5 0     # the week's last night, last two, the whole week
    python -m scripts.check_sigma --decompose --ahead 1   # where the margin's shrink comes from (DECOMPOSE)

`--decompose`: the same teams and weeks projected and scored several ways (DECOMPOSE):
healthy skaters' availability by days ahead (fit_absence's curve) instead of 0.97; a
missed game streamed at replacement level, in the outcome only or in both; the lineup set
each night on who played (a manager's outcome); an oracle on games (each player's actual
games and starts, the projected rate a game); goalies filling in as the bot projects them
since 2026-12-08, with plain, blended or the week's actual start shares. For each, the
slope of the result on the projected margin (total, skaters, goalies; SE clustered by
week) and the spread around it.

`--from-day N`: projected the morning of the week's day N (0 = Monday, 6 = Sunday),
the days from N on only, on what was known then, as the plan reads a week in
progress (the days before are banked; while the goalie minimum is open, the
banked goalie points are at stake too: the days left are scored as the week's
final score less what was banked). The tails table says whether a team behind by k
sigma catches up as often as the normal says: P(win) and every win-pt of a
week nearly decided come from there.

Default `--availability bot`: a skater who played his team's last game plays at
availability.HEALTHY_PLAY; one who missed it returns along the curve for how
many games he has missed (availability.return_curve), counted from that
game, as the bot projects a player DFO lists as out or IR.
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import random
from collections import defaultdict
from statistics import mean, pstdev
from typing import NamedTuple

from clients import nhl_stats
from config.league import GOALIE_WEIGHTS, MIN_GOALIE_GAMES_PER_WEEK, SKATER_WEIGHTS, STARTERS, fantasy_points
from engine import availability, lineup
from engine.matchup import (GOALIE_START_VARIANCE, MARGIN_REALIZES, MODEL_SD_SHARE, SKATER_VARIANCE_PER_XFP,
                            _at_least, _at_least_nights, _goalie_night)
from model.projections import aged, goalie_priors, project_goalie, project_skater, skater_priors
from scripts.backtest import history_of

TARGET = 20252026
SHAPE = {"C": 3, "LW": 2, "RW": 2, "D": 4, "G": 3}
POS = {"C": "C", "L": "LW", "R": "RW", "D": "D"}
TAILS = (0.5, 1.0, 1.15, 1.44, 2.0, 2.5)  # 1.44 / 1.15: 2026-10-25, week 4's last night before / after Guhle


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def load(target: int = TARGET):
    history = history_of(target)
    skater_history = [nhl_stats.skater_games(s) for s in history]
    goalie_history = [nhl_stats.goalie_games(s) for s in history]
    s_priors, s_fallback = skater_priors(skater_history)
    g_priors, g_fallback = goalie_priors(goalie_history)
    skaters, goalies = nhl_stats.skater_games(target), nhl_stats.goalie_games(target)
    return s_priors, s_fallback, g_priors, g_fallback, skaters, goalies


def draft(pool: dict[str, list[tuple[float, int]]], teams: int, rng: random.Random) -> list[dict[str, list[int]]]:
    """Snake draft by preseason value, each team filling SHAPE; a little noise
    so leagues differ."""
    ranked = {pos: sorted(((v * rng.uniform(0.85, 1.15), pid) for v, pid in rows), reverse=True)
              for pos, rows in pool.items()}
    rosters = [{pos: [] for pos in SHAPE} for _ in range(teams)]
    order = list(range(teams))
    rng.shuffle(order)
    for rnd in range(sum(SHAPE.values())):
        for t in (order if rnd % 2 == 0 else order[::-1]):
            need = [p for p in SHAPE if len(rosters[t][p]) < SHAPE[p]]
            pos = max(need, key=lambda p: ranked[p][0][0] if ranked[p] else -1)
            if ranked[pos]:
                rosters[t][pos].append(ranked[pos].pop(0)[1])
    return rosters


def banked_starts(start_days: list[dict[dt.date, float]], days: list[dt.date]) -> tuple[int, float]:
    """(goalie games, their points) already in by `days`' end: a roster's goalies' starts
    ({date: points} each), at most 2 a day (the G slots, the better two)."""
    games, points = 0, 0.0
    for d in days:
        best = sorted((s[d] for s in start_days if d in s), reverse=True)[:2]
        games, points = games + len(best), points + sum(best)
    return games, points


def slope(matchups: list[tuple]) -> float:
    """How a projected point of margin shows up in results: the regression slope (nan if too few)."""
    if len(matchups) < 3:
        return math.nan
    xs, ys = [m[2] for m in matchups], [m[3] for m in matchups]
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else math.nan


def tails(zs: list[float], cuts=TAILS) -> list[tuple[float, float, float]]:
    """(k, share of z beyond k on one side, the normal's): both tails pooled, as a
    matchup's sides are in random order."""
    return [(k, sum(abs(z) > k for z in zs) / (2 * len(zs)), 1 - _phi(k)) for k in cuts]


class Week(NamedTuple):
    """A team's week (or its days left) as projected and as it came out, and its two parts."""
    expected: float
    variance: float
    got: float
    exp_sk: float
    got_sk: float
    exp_g: float
    got_g: float


def score_nights(nights: dict[dt.date, list[tuple]], banked: int = 0, banked_g: float = 0.0,
                 fill_in: bool = False) -> Week:
    """One team's days, projected and scored as check_sigma always has: each night the best
    lineup on the rows' means, the starters' means and variances summed, and the same
    starters' actual points (`actual` None for a goalie who didn't start). Goalie points
    x P(the minimum), with `banked` goalie games and `banked_g` points already in.
    `fill_in`: goalies as the bot projects them since 2026-12-08 (matchup._goalie_night: who
    starts fills the G slots, best first) and scored the same way (a third goalie counts
    when one of the best two sits).
    nights: {date: [(pid, positions, mean, variance, P(start) for goalies, actual)]}."""
    mean_sk = var_sk = mean_g = var_g = act_sk = act_g = 0.0
    probs, dists, g_started = [], [], 0
    for rows in nights.values():
        if fill_in:
            goalies = [r for r in rows if r[1] == ("G",)]
            rows = [r for r in rows if r[1] != ("G",)]
            dist, night_mean, night_var, _ = _goalie_night(
                [((m, v, prob), pid) for pid, _, m, v, prob, _ in goalies], STARTERS["G"])
            dists.append(dist)
            mean_g, var_g = mean_g + night_mean, var_g + night_var
            started = sorted(((m / prob, act) for _, _, m, _, prob, act in goalies if act is not None),
                             key=lambda t: -t[0])[:STARTERS["G"]]
            act_g, g_started = act_g + sum(a for _, a in started), g_started + len(started)
        assignment = lineup.optimize([lineup.Candidate(pid, p, m) for pid, p, m, *_ in rows])
        for pid, p, m, v, prob, act in rows:
            if assignment.get(pid, lineup.BENCH) == lineup.BENCH:
                continue
            if p == ("G",):
                mean_g, var_g = mean_g + m, var_g + v
                probs.append(prob)
                if act is not None:
                    act_g += act
                    g_started += 1
            else:
                mean_sk, var_sk = mean_sk + m, var_sk + v
                act_sk += act
    # The goalies' part of the days left: all the week's goalie points if the minimum
    # is met, less those banked (lost too if it isn't).
    min_prob = (_at_least_nights(dists, banked, MIN_GOALIE_GAMES_PER_WEEK) if fill_in
                else _at_least(probs, banked, MIN_GOALIE_GAMES_PER_WEEK))
    g_all = mean_g + banked_g
    exp_g = min_prob * g_all - banked_g
    g_var = min_prob * (var_g + g_all ** 2) - (min_prob * g_all) ** 2
    variance = var_sk + g_var + (MODEL_SD_SHARE * (mean_sk + mean_g)) ** 2
    got_g = (act_g + banked_g if banked + g_started >= MIN_GOALIE_GAMES_PER_WEEK else 0.0) - banked_g
    return Week(mean_sk + exp_g, variance, act_sk + got_g, mean_sk, act_sk, exp_g, got_g)


def slope_terms(xs: list[float], ys: list[float], clusters: list) -> tuple[float, dict]:
    """OLS slope of ys on xs and each cluster's part of its error (the sandwich's terms:
    sum of (x - mean) x residual / Sxx), from which slope_se and slope_diff_se follow."""
    if len(xs) < 3:
        return math.nan, {}
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx:
        return math.nan, {}
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    terms = defaultdict(float)
    for x, y, c in zip(xs, ys, clusters):
        terms[c] += (x - mx) * ((y - my) - b * (x - mx)) / sxx
    return b, terms


def _clustered(terms: dict) -> float:
    g = len(terms)
    return math.sqrt((g / (g - 1) if g > 1 else 1.0) * sum(t * t for t in terms.values())) if terms else math.nan


def slope_se(xs: list[float], ys: list[float], clusters: list) -> tuple[float, float]:
    """OLS slope of ys on xs and its cluster-robust SE (sandwich, by `clusters`): the
    simulated leagues share their players' games, so a week's matchups aren't independent."""
    b, terms = slope_terms(xs, ys, clusters)
    return b, _clustered(terms)


def slope_diff_se(one: tuple[float, dict], other: tuple[float, dict]) -> tuple[float, float]:
    """Two slopes fit on the same matchups (slope_terms): their difference and its SE, paired."""
    keys = set(one[1]) | set(other[1])
    return one[0] - other[0], _clustered({c: one[1].get(c, 0.0) - other[1].get(c, 0.0) for c in keys})


def bucket_value(curve, days_ahead: int) -> float:
    """A RETURN_BUCKETS curve's value `days_ahead` days on (the last bucket beyond it)."""
    return availability.ahead(tuple(curve), max(days_ahead, 1), curve[0])


def replacement_level(pool: dict[str, list[tuple[float, int]]], teams: int = 16) -> dict[str, float]:
    """A streamer's points a game by position: the median preseason xFP of the next
    half-round of players after the drafted ones (what's on waivers in a 16-team league)."""
    out = {}
    for pos, rows in pool.items():
        ranked = sorted((v for v, _ in rows), reverse=True)
        lo = teams * SHAPE[pos]
        band = ranked[lo:lo + max(teams * SHAPE[pos] // 2, 1)]
        out[pos] = band[len(band) // 2] if band else 0.0
    return out


# --decompose: the same drafted teams and weeks, projected and scored several ways.
# Projections: "now" (as the bot does), "healthy" (healthy skaters' P(plays) by days ahead
# from fit_absence's curve fit on the season before, goalies x GOALIE_KEEP), "repl" (a
# missed game is streamed: replacement level in the projection), "oracle" (each player's
# actual games, the projected rate a game, the lineup set on who played), "fill" ("now"
# with a third goalie filling in, matchup._goalie_night), "botg" ("fill" with the bot's
# blended start shares, availability.start_share: the last 10 starts and 4 games of a prior,
# here his share of the starts last season; no back-to-backs, form or injured teammates),
# "gshare" ("fill" with each goalie's share of his team's starts that week, as it came out:
# the start odds' part of the goalies' shrink).
# Outcomes: a projection's own starters' points; "now_r" (the "now" lineup, a skater's
# missed team game scoring a streamer's points); "oracle" (the lineup set each night on
# who played, as a manager does: its starters' points).
DECOMPOSE = (  # (name, projection, outcome)
    ("(i) as now", "now", "now"),
    ("(ii) healthy by horizon", "healthy", "healthy"),
    ("(iii-a) streamer in the outcome", "now", "now_r"),
    ("(iii-b) streamer in both", "repl", "repl"),
    ("(c) daily lineup in the outcome", "now", "oracle"),
    ("(iv) oracle games", "oracle", "oracle"),
    ("(v) goalies fill in (bot, 12-08)", "fill", "fill"),
    ("(vi) (v), daily lineup outcome", "fill", "oracle"),
    ("(vii) (vi), goalie shares blended", "botg", "oracle"),
    ("(viii) (vi), this week's shares", "gshare", "oracle"),
)
FILL_IN = {"fill", "botg", "gshare"}  # goalies as the bot projects them since 2026-12-08


def main_() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--leagues", type=int, default=8)
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--availability", choices=("bot", "old"), default="bot")
    parser.add_argument("--no-age", action="store_true", help="skater priors not aged (the bot ages them)")
    parser.add_argument("--ahead", type=int, default=0, help="project each week this many weeks before it")
    parser.add_argument("--season", type=int, default=TARGET, help="e.g. 20242025 (priors: the two before)")
    parser.add_argument("--from-day", type=int, nargs="+", default=[0], choices=range(7),
                        help="project each week from this day on (0 = Monday, 6 = Sunday); several run in turn")
    parser.add_argument("--decompose", action="store_true",
                        help="the margin's shrink by source: healthy availability, streamers, lineups, oracle games")
    args = parser.parse_args()
    if args.ahead and args.from_day != [0]:
        parser.error("--ahead projects whole weeks: no --from-day with it")
    if args.decompose and (args.from_day != [0] or args.availability != "bot"):
        parser.error("--decompose projects whole weeks as the bot does: no --from-day or --availability old")
    s_priors, s_fallback, g_priors, g_fallback, skaters, goalies = load(args.season)
    if not args.no_age:
        born = {}
        for season_id in (args.season, *history_of(args.season)):
            born.update(nhl_stats.skater_birth_dates(season_id))
        start = dt.date(args.season // 10_000, 10, 1)
        s_priors = {pid: aged(p, (start - born[pid]).days / 365.25 if pid in born else None)
                    for pid, p in s_priors.items()}

    by_skater, by_goalie = defaultdict(list), defaultdict(list)
    for g in skaters:
        by_skater[g.player_id].append(g)
    for g in goalies:
        by_goalie[g.player_id].append(g)
    team_dates = defaultdict(set)
    for g in skaters:
        team_dates[g.team].add(g.date)
    starts_by_team = defaultdict(list)  # (date, goalie id) of each start
    start_days = defaultdict(dict)  # goalie -> {date: fantasy points} of his starts
    for g in goalies:
        if g.started:
            starts_by_team[g.team].append((g.date, g.player_id))
            start_days[g.player_id][g.date] = fantasy_points(g.stats, GOALIE_WEIGHTS)
    position = {pid: POS[gs[0].position] for pid, gs in by_skater.items()}
    team_of = {pid: gs[-1].team for pid, gs in {**by_skater, **by_goalie}.items()}

    def s_prior(pid):
        return s_priors.get(pid) or s_fallback["D" if position[pid] == "D" else "F"]

    pool = defaultdict(list)
    for pid, gs in by_skater.items():
        if len(gs) >= 20:
            pool[position[pid]].append((project_skater(s_prior(pid), []).xfp, pid))
    for pid, gs in by_goalie.items():
        if sum(g.started for g in gs) >= 15:
            pool["G"].append((project_goalie(g_priors.get(pid, g_fallback), []).xfp * 0.55, pid))

    projections = sorted({k for _, p, o in DECOMPOSE for k in (p, o)} - {"fill"}) if args.decompose else ["now"]
    repl, healthy_curve, last_share = {}, None, {}
    if args.decompose:
        from scripts import fit_absence
        repl = replacement_level(pool)
        before = history_of(args.season)[0]  # fit on the season before: out of sample
        healthy_curve = [p / n for p, n in fit_absence.curves(before)["healthy"].values()]
        for g in nhl_stats.goalie_games(before):
            last_share[g.player_id] = last_share.get(g.player_id, 0.0) + g.started / 82
        print(f"replacement level a game: " + ", ".join(f"{k} {v:.2f}" for k, v in sorted(repl.items()) if k != "G")
              + f"; healthy P(plays) by days ahead ({before}): " + " ".join(f"{p:.2f}" for p in healthy_curve))

    first, last = skaters[0].date, skaters[-1].date
    monday = first + dt.timedelta(days=14 + (7 - (first + dt.timedelta(days=14)).weekday()) % 7)
    monday += dt.timedelta(days=7 * args.ahead)  # the first week whose projection date is in week 3
    weeks = []
    while monday + dt.timedelta(days=7) <= last:
        weeks.append(monday)
        monday += dt.timedelta(days=7)

    for from_day in args.from_day:
        rng = random.Random(args.seed)
        team_weeks, matchups = [], []
        decomposed = []  # (week, {variant: (team a's Week, team b's Week)})
        for _ in range(args.leagues):
            rosters = draft(pool, 16, rng)
            for monday in weeks:
                days = [monday + dt.timedelta(days=i) for i in range(from_day, 7)]
                # what the projection knows: the morning of its first day
                asof = monday + dt.timedelta(days=from_day - 7 * args.ahead)
                results, by_variant = [], []
                for roster in rosters:
                    banked, banked_g = banked_starts([start_days[pid] for pid in roster["G"]],
                                                     [monday + dt.timedelta(days=i) for i in range(from_day)])
                    nights = {k: {} for k in projections}  # projection -> {date: rows}
                    for pos in ("C", "LW", "RW", "D"):
                        for pid in roster[pos]:
                            past = [g for g in by_skater[pid] if g.date < asof]
                            if args.availability == "old" and not any(
                                    g.date >= asof - dt.timedelta(days=7) for g in past):
                                continue  # out: the bot would see it
                            # Team games missed in a row before asof, as scripts/fit_absence.py counts them.
                            mine = {g.date for g in past}
                            team = past[-1].team if past else team_of[pid]  # his team then (trades)
                            team_past = sorted(d for d in team_dates[team] if d < asof)
                            missed = next((i for i, d in enumerate(reversed(team_past)) if d in mine), len(team_past))
                            curve = availability.return_curve(missed)
                            x = project_skater(s_prior(pid), past).xfp
                            played = {g.date: fantasy_points(g.stats, SKATER_WEIGHTS) for g in by_skater[pid]
                                      if monday <= g.date < monday + dt.timedelta(days=7)}
                            r = repl.get(pos, 0.0)
                            for d in days:
                                if d in team_dates[team]:
                                    if args.availability == "old":
                                        p = 1.0
                                    elif not missed:
                                        p = availability.HEALTHY_PLAY
                                    else:  # days since his team's last game, which he missed
                                        p = availability.ahead(curve, (d - team_past[-1]).days, 0.0)
                                    pts = played.get(d, 0.0)
                                    var = p * (SKATER_VARIANCE_PER_XFP * x + x * x) - (p * x) ** 2
                                    nights["now"].setdefault(d, []).append((pid, (pos,), p * x, var, 1.0, pts))
                                    if "now_r" in nights:
                                        nights["now_r"].setdefault(d, []).append(
                                            (pid, (pos,), p * x, var, 1.0, pts if d in played else r))
                                    if "healthy" in nights:
                                        q = p if missed else bucket_value(healthy_curve, (d - team_past[-1]).days)
                                        var = q * (SKATER_VARIANCE_PER_XFP * x + x * x) - (q * x) ** 2
                                        nights["healthy"].setdefault(d, []).append((pid, (pos,), q * x, var, 1.0, pts))
                                    if "repl" in nights:
                                        m = p * x + (1 - p) * r
                                        var = p * (SKATER_VARIANCE_PER_XFP * x + x * x) + (1 - p) * r * r - m * m
                                        nights["repl"].setdefault(d, []).append(
                                            (pid, (pos,), m, var, 1.0, pts if d in played else r))
                                if "oracle" in nights and d in played:  # his games, whatever his team
                                    nights["oracle"].setdefault(d, []).append(
                                        (pid, (pos,), x, SKATER_VARIANCE_PER_XFP * x, 1.0, played[d]))
                    for pid in roster["G"]:
                        team = team_of[pid]
                        past_team = [(d, g) for d, g in starts_by_team[team] if d < asof]
                        share = (sum(g == pid for _, g in past_team[-15:]) / len(past_team[-15:])) if past_team else 0.5
                        x = project_goalie(g_priors.get(pid, g_fallback),
                                           [g for g in by_goalie[pid] if g.date < asof]).xfp
                        started = {g.date: fantasy_points(g.stats, GOALIE_WEIGHTS) for g in by_goalie[pid]
                                   if g.started and monday <= g.date < monday + dt.timedelta(days=7)}
                        for d in days:
                            if d in team_dates[team] and share:
                                var = share * (GOALIE_START_VARIANCE + x * x) - (share * x) ** 2
                                row = (pid, ("G",), share * x, var, share, started.get(d))  # None: didn't start
                                for k in ("now", "now_r", "repl"):
                                    if k in nights:
                                        nights[k].setdefault(d, []).append(row)
                                if "healthy" in nights:
                                    s = share * bucket_value(availability.GOALIE_KEEP, (d - asof).days + 1)
                                    var = s * (GOALIE_START_VARIANCE + x * x) - (s * x) ** 2
                                    nights["healthy"].setdefault(d, []).append((pid, ("G",), s * x, var, s, started.get(d)))
                            if "botg" in nights and d in team_dates[team]:
                                b = availability.start_share(pid, asof, None, past_team,
                                                             min(last_share[pid], 0.95) if pid in last_share else None)
                                var = b * (GOALIE_START_VARIANCE + x * x) - (b * x) ** 2
                                nights["botg"].setdefault(d, []).append((pid, ("G",), b * x, var, b, started.get(d)))
                            if "gshare" in nights and d in team_dates[team]:
                                week_games = [e for e in team_dates[team] if monday <= e < monday + dt.timedelta(days=7)]
                                b = sum(e in started for e in week_games) / len(week_games)
                                if b:
                                    var = b * (GOALIE_START_VARIANCE + x * x) - (b * x) ** 2
                                    nights["gshare"].setdefault(d, []).append(
                                        (pid, ("G",), b * x, var, b, started.get(d)))
                            if "oracle" in nights and d in started:
                                nights["oracle"].setdefault(d, []).append(
                                    (pid, ("G",), x, GOALIE_START_VARIANCE, 1.0, started[d]))
                    for k in ("botg", "gshare"):  # the skaters as "now"
                        for d, rows in nights["now"].items() if k in nights else ():
                            nights[k].setdefault(d, []).extend(r for r in rows if r[1] != ("G",))
                    weeks_by = {k: score_nights(v, banked, banked_g, fill_in=k in FILL_IN) for k, v in nights.items()}
                    if args.decompose:
                        weeks_by["fill"] = score_nights(nights["now"], banked, banked_g, fill_in=True)
                    week = weeks_by["now"]
                    results.append((week.expected, week.variance, week.got, banked >= MIN_GOALIE_GAMES_PER_WEEK))
                    if week.variance > 0:
                        team_weeks.append((week.got - week.expected) / math.sqrt(week.variance))
                    if args.decompose:
                        by_variant.append(variants_of(weeks_by))
                order = list(range(16))
                rng.shuffle(order)
                for a, b in zip(order[::2], order[1::2]):
                    if results[a] is None or results[b] is None:
                        continue
                    (ea, va, ga, ma), (eb, vb, gb, mb) = results[a], results[b]
                    if va + vb <= 0:
                        continue  # no games (the Olympic break)
                    matchups.append((_phi((ea - eb) / math.sqrt(va + vb)), ga > gb, ea - eb, ga - gb, va + vb,
                                     ma and mb))
                    if args.decompose:
                        decomposed.append((monday, {name: (by_variant[a][name], by_variant[b][name])
                                                    for name, _, _ in DECOMPOSE}))

        report(team_weeks, matchups, args.leagues, len(weeks), from_day)
        if args.decompose:
            report_decomposed(decomposed, args.ahead)


def variants_of(weeks_by: dict[str, Week]) -> dict[str, Week]:
    """Each DECOMPOSE variant's Week: its projection's expected and variance, its outcome's points."""
    return {name: weeks_by[proj]._replace(got=weeks_by[outcome].got, got_sk=weeks_by[outcome].got_sk,
                                          got_g=weeks_by[outcome].got_g)
            for name, proj, outcome in DECOMPOSE}


def report_decomposed(decomposed: list[tuple], ahead: int) -> None:
    """Per variant: how a projected point of margin shows up in results (total, skaters,
    goalies; SE clustered by week), and whether sigma stays right around it."""
    print(f"\n-- the margin's shrink by source (projected {ahead} week{'s' if ahead != 1 else ''} before; "
          f"slope (SE clustered by week), {len({w for w, _ in decomposed})} weeks, {len(decomposed)} matchups) --")
    print(f"{'':34}{'slope':>13}{'vs (i)':>14}{'skaters':>13}{'goalies':>13}{'z SD':>7}{'z mean':>8}"
          f"{'sig x':>7}{'sig x@b':>8}{'proj SD':>8}")
    base = None
    for name, _, _ in DECOMPOSE:
        rows = [(w, v[name]) for w, v in decomposed]
        clusters = [w for w, _ in rows]
        xs = [a.expected - b.expected for _, (a, b) in rows]
        ys = [a.got - b.got for _, (a, b) in rows]
        fit = slope_terms(xs, ys, clusters)
        b, se = fit[0], _clustered(fit[1])
        base = base or fit
        diff, dse = slope_diff_se(fit, base)
        bs, ses = slope_se([a.exp_sk - b_.exp_sk for _, (a, b_) in rows],
                           [a.got_sk - b_.got_sk for _, (a, b_) in rows], clusters)
        bg, seg = slope_se([a.exp_g - b_.exp_g for _, (a, b_) in rows],
                           [a.got_g - b_.got_g for _, (a, b_) in rows], clusters)
        zs = [(t.got - t.expected) / math.sqrt(t.variance) for _, pair in rows for t in pair if t.variance > 0]
        var = mean(a.variance + b_.variance for _, (a, b_) in rows)
        k = math.sqrt(mean((y - x) ** 2 for x, y in zip(xs, ys)) / var)
        kb = math.sqrt(mean((y - mean(ys) - b * (x - mean(xs))) ** 2 for x, y in zip(xs, ys)) / var)
        print(f"{name:34}{b:7.2f} ({se:.2f}){diff:+8.2f} ({dse:.2f}){bs:7.2f} ({ses:.2f}){bg:7.2f} ({seg:.2f})"
              f"{pstdev(zs):7.2f}{mean(zs):+8.2f}{k:7.2f}{kb:8.2f}{pstdev(xs):8.1f}")
    print("slope: actual margin on projected (1.00 = margins realize in full); vs (i): the difference, "
          "paired SE; z: a team week's "
          "(actual - projected) / sigma; sig x: matchup (result - projection) spread / model sigma, "
          "@b: around the fitted slope; proj SD: projected margins' spread")


def report(team_weeks: list[float], matchups: list[tuple], leagues: int, weeks: int, from_day: int) -> None:
    print(f"\n== from {('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[from_day]} on "
          f"({7 - from_day} day{'s' if from_day < 6 else ''} still to play) ==")
    if not team_weeks or not matchups:
        print("no matchups")
        return
    sd_z = math.sqrt(mean(z * z for z in team_weeks) - mean(team_weeks) ** 2)
    print(f"{len(team_weeks)} team-weeks, {len(matchups)} matchups ({leagues} leagues x {weeks} weeks)")
    print(f"team week: mean error {mean(team_weeks):+.2f} sigma, SD of the error {sd_z:.2f} sigma (1.00 = right)")
    pred = [m[4] for m in matchups]
    real = mean((m[3] - m[2]) ** 2 for m in matchups)
    print(f"matchup margin: model sigma {math.sqrt(mean(pred)):.1f} pts, actual spread of (result - projection) "
          f"{math.sqrt(real):.1f} pts -> sigma x{math.sqrt(real / mean(pred)):.2f}")
    print("P(win) calibration:")
    bins = [(0, .2), (.2, .35), (.35, .5), (.5, .65), (.65, .8), (.8, 1.01)]
    for lo, hi in bins:
        rows = [m for m in matchups if lo <= m[0] < hi]
        if rows:
            print(f"  predicted {lo:.0%}-{min(hi, 1):.0%}: {mean(m[0] for m in rows):5.1%} predicted, "
                  f"{mean(m[1] for m in rows):5.1%} won ({len(rows)} matchups)")
    xs, ys = [m[2] for m in matchups], [m[3] for m in matchups]
    mx = mean(xs)
    print(f"margins: each projected point of margin shows up as {slope(matchups):.2f} points in results "
          f"(1.00 = projections not overconfident); projected margins spread {math.sqrt(mean((x - mx) ** 2 for x in xs)):.1f} pts")
    if from_day:
        met = [m for m in matchups if m[5]]
        rest = [m for m in matchups if not m[5]]
        print(f"  both goalie minimums met by then: {slope(met):.2f} ({len(met)} matchups), "
              f"not both: {slope(rest):.2f} ({len(rest)})")
    brier = mean((m[0] - m[1]) ** 2 for m in matchups)
    k = math.sqrt(real / mean(pred))
    brier_k = mean((_phi((m[2]) / (math.sqrt(m[4]) * k)) - m[1]) ** 2 for m in matchups)
    print(f"Brier score: {brier:.4f} as is, {brier_k:.4f} with sigma x{k:.2f} (lower is better)")
    # The margin as P(win) reads it (engine/matchup.margin): the part to play at MARGIN_REALIZES.
    zs = [(m[3] - MARGIN_REALIZES * m[2]) / math.sqrt(m[4]) for m in matchups]
    print(f"tails: how often the result beat the margin P(win) reads by more than k sigma (either side), "
          f"against the normal (P(win) of a team k sigma behind)")
    for k_, got, normal in tails(zs):
        print(f"  k {k_:4.2f}: {got:6.1%} happened, {normal:6.1%} normal")


if __name__ == "__main__":
    main_()
