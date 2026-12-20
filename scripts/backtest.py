"""Backtest the xFP model on the 2025-26 season against simple baselines.

Every Monday from week 3 on, each player is projected using only data from
before that Monday (priors from 2023-24 and 2024-25, plus 2025-26 games so
far) and compared with the fantasy points he actually scored that week.

Metrics:
- MAE: games-weighted mean absolute error of fantasy points per game
  (per start for goalies). Lower is better, but weekly results are very noisy
  so the floor is high and differences look small.
- Pairwise: of all pairs of same-position players (2+ games that week), how
  often the model ranks them the same way as the actual result. This is the
  decision that matters: who to start, add or drop.
- Bias: mean projected minus mean actual.

Evaluated on "relevant" players: the top 400 skaters by 2025-26 fantasy
points per game (min 20 GP), roughly the rostered pool plus the waiver band.
Every model is scored on the same player-weeks.

    python -m scripts.backtest                         # 2025-26, next week
    python -m scripts.backtest --season 20242025 --horizon 4 --role-grid
      (another season; the next 4 weeks, as the long run looks ahead; ice-time
      and PP-time half-lives, games of prior weight)
    python -m scripts.backtest --environment
      (a league-wide factor per stat on every prior, learned from this season's
      games pooled over all skaters; fit on 2024-25, checked on 2025-26 and back;
      the seasons' environment shifts since 2023-24)
    python -m scripts.backtest --shooting --season 20242025 --horizon 4
      (goals as projected shots x a regressed shooting %, instead of a goals
      rate of their own; scored on the top 400, every skater, the add/drop band
      and after a role jump, with paired standard errors)
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import math
from collections import defaultdict
from statistics import mean

import numpy as np

from clients import nhl_stats
from config.league import GOALIE_WEIGHTS, SKATER_WEIGHTS, fantasy_points
from model import games as games_model
from model.projections import (
    PP_STATS,
    SEASON_WEIGHTS,
    SKATER_STATS,
    Params,
    SkaterPrior,
    aged,
    goalie_priors,
    project_goalie,
    project_skater,
    skater_priors,
)

TARGET = 20252026
# Ice-time half-life x games of prior weight (PP time uses the same). A separate PP
# half-life (6-18) changed nothing on 2024-25 (2026-10-03).
ROLE_GRID = {"toi": (2.0, 3.0, 4.5, 6.0, 9.0), "prior": (0.5, 1.0, 3.0)}
# A role jump: the last 3 games' ice time this far above the 10 before (seconds).
JUMP_TOI = 180


def history_of(season: int) -> tuple[int, int]:
    """The two seasons before `season`, most recent first."""
    first = season // 10_000
    return tuple((first - k) * 10_000 + first - k + 1 for k in (1, 2))
RELEVANT_SKATERS = 400
MIN_GAMES_RELEVANT = 20


def skater_fp(game) -> float:
    return fantasy_points(game.stats, SKATER_WEIGHTS)


def goalie_fp(game) -> float:
    return fantasy_points(game.stats, GOALIE_WEIGHTS)


def mondays(first: dt.date, last: dt.date, horizon_weeks: int = 1) -> list[dt.date]:
    day = first + dt.timedelta(days=14)
    day += dt.timedelta(days=(7 - day.weekday()) % 7)
    out = []
    while day + dt.timedelta(days=7 * horizon_weeks) <= last:
        out.append(day)
        day += dt.timedelta(days=7)
    return out


def per_game_blend(prior, past, k_scale=1.0) -> float:
    """Classic approach: blend fantasy points per game directly, no TOI split."""
    prior_fpg = fantasy_points(
        {s: prior.per_toi[s] * (prior.pp_toi if s in ("ppg", "ppa") else prior.toi) for s in SKATER_STATS},
        SKATER_WEIGHTS,
    )
    k = 25 * k_scale
    return (k * prior_fpg + sum(skater_fp(g) for g in past)) / (k + len(past))


def pairwise_accuracy(rows: list[tuple[float, float]]) -> tuple[int, int]:
    agree = total = 0
    for i in range(len(rows)):
        pi, ai = rows[i]
        for j in range(i + 1, len(rows)):
            pj, aj = rows[j]
            if ai == aj or pi == pj:
                continue
            total += 1
            agree += (pi > pj) == (ai > aj)
    return agree, total


def evaluate(records: list[dict], models: list[str], group_key: str, min_games: int = 2) -> None:
    print(f"{'model':<24}{'MAE':>8}{'pairwise':>10}{'bias':>8}")
    for model in models:
        weight = sum(r["n"] for r in records)
        mae = sum(abs(r[model] - r["actual"]) * r["n"] for r in records) / weight
        bias = sum((r[model] - r["actual"]) * r["n"] for r in records) / weight
        agree = total = 0
        buckets = defaultdict(list)
        for r in records:
            if r["n"] >= min_games:
                buckets[(r["week"], r[group_key])].append((r[model], r["actual"]))
        for rows in buckets.values():
            a, t = pairwise_accuracy(rows)
            agree += a
            total += t
        pairwise = f"{agree / total:.1%}" if total else "n/a"
        print(f"{model:<24}{mae:>8.3f}{pairwise:>10}{bias:>+8.3f}")


def role_variants() -> dict[str, Params]:
    """Ice-time half-lives x games of prior weight."""
    return {f"toi {t:g} prior {w:g}": Params(toi_halflife_games=t, toi_prior_games=w)
            for t in ROLE_GRID["toi"] for w in ROLE_GRID["prior"]}


def role_jump(past: list) -> bool:
    """His last 3 games' ice time is JUMP_TOI above the 10 before."""
    if len(past) < 13:
        return False
    return mean(g.toi for g in past[-3:]) - mean(g.toi for g in past[-13:-3]) >= JUMP_TOI


def backtest_skaters(target: int = TARGET, horizon_weeks: int = 1, role_grid: bool = False,
                     all_players: bool = False) -> None:
    """`all_players`: every skater, not the top 400 by full-season points (a pool picked
    on the season's outcome keeps only the role jumps that lasted)."""
    seasons = history_of(target)
    history = [nhl_stats.skater_games(s) for s in seasons]
    priors, fallback = skater_priors(history)
    games = nhl_stats.skater_games(target)
    born = {}
    for season_id in (target, *seasons):
        born.update(nhl_stats.skater_birth_dates(season_id))
    start = dt.date(target // 10_000, 10, 1)
    ages = {pid: (start - day).days / 365.25 for pid, day in born.items()}

    by_player: dict[int, list] = defaultdict(list)
    for g in games:
        by_player[g.player_id].append(g)

    season_fpg = {
        pid: mean(skater_fp(g) for g in gs) for pid, gs in by_player.items() if len(gs) >= MIN_GAMES_RELEVANT
    }
    relevant = set(sorted(season_fpg, key=season_fpg.get, reverse=True)[:RELEVANT_SKATERS])

    variants = {
        "model": Params(),
        "model k x0.5": Params(k_scale=0.5),
        "model toi halflife 3": Params(toi_halflife_games=3.0),
        "model toi halflife 12": Params(toi_halflife_games=12.0),
    }
    if role_grid:
        variants = {"model": Params(), **role_variants()}
    records = []
    for monday in mondays(games[0].date, games[-1].date, horizon_weeks):
        week_end = monday + dt.timedelta(days=7 * horizon_weeks)
        for pid in (by_player if all_players else relevant):
            player_games = by_player[pid]
            upcoming = [g for g in player_games if monday <= g.date < week_end]
            if not upcoming:
                continue
            past = [g for g in player_games if g.date < monday]
            prior = priors.get(pid) or fallback["D" if player_games[0].position == "D" else "F"]
            prior_only = project_skater(prior, []).xfp
            record = {
                "week": monday,
                "group": "D" if player_games[0].position == "D" else "F",
                "n": len(upcoming),
                "actual": mean(skater_fp(g) for g in upcoming),
                "prior only": prior_only,
                "season to date": mean(skater_fp(g) for g in past) if past else prior_only,
                "last 10": mean(skater_fp(g) for g in past[-10:]) if past else prior_only,
                "per-game blend": per_game_blend(prior, past),
                "jump": role_jump(past),
            }
            for name, params in variants.items():
                record[name] = project_skater(prior, past, params).xfp
            record["model aged"] = project_skater(aged(prior, ages.get(pid)), past).xfp
            record["prior only aged"] = project_skater(aged(prior, ages.get(pid)), []).xfp
            records.append(record)

    print(f"\nSKATERS {target}, next {horizon_weeks} week(s): {len(records)} player-weeks, "
          f"{len(relevant)} relevant players, priors for {sum(p in priors for p in relevant)}")
    if role_grid:
        evaluate(records, list(variants), "group")
        jumps = [r for r in records if r["jump"]]
        print(f"\nAfter a role jump (last 3 games' ice time {JUMP_TOI // 60}+ min above the 10 before): "
              f"{len(jumps)} player-weeks")
        evaluate(jumps, list(variants), "group")
        return
    evaluate(records, ["prior only", "prior only aged", "season to date", "last 10", "per-game blend", *variants,
                       "model aged"], "group")


def backtest_goalie_starts(target: int = TARGET) -> None:
    """Every start is scored on its own: the decision is which goalie to
    start on a given night, so the matchup is known in advance."""
    history = [nhl_stats.goalie_games(s) for s in history_of(target)]
    priors, fallback = goalie_priors(history)
    last_season_teams = games_model.team_games(history[0])
    history_by_goalie: dict[int, list] = defaultdict(list)
    for season in history:
        for g in season:
            history_by_goalie[g.player_id].append(g)
    hist_shots = sum(g.shots_against for g in history[0])
    league_sv = sum(g.stats["sv"] for g in history[0]) / hist_shots

    games = nhl_stats.goalie_games(target)
    by_goalie: dict[int, list] = defaultdict(list)
    for g in games:
        by_goalie[g.player_id].append(g)

    records = []
    for monday in mondays(games[0].date, games[-1].date):
        week_end = monday + dt.timedelta(days=7)
        past_games = [g for g in games if g.date < monday]
        team_ratings, league = games_model.ratings(last_season_teams, games_model.team_games(past_games), league_sv)
        for start in games:
            if not (monday <= start.date < week_end and start.started):
                continue
            pid = start.player_id
            past = [g for g in by_goalie[pid] if g.date < monday]
            sv = games_model.save_pct(history_by_goalie[pid], past, league_sv)
            matchup = games_model.goalie_start(start.team, start.opponent, start.home, sv, team_ratings, league)
            records.append({
                "week": monday,
                "group": "G",
                "n": 1,
                "actual": goalie_fp(start),
                "league average": 0.0,  # filled below
                "goalie track record": project_goalie(priors.get(pid, fallback), past).xfp,
                "game model": matchup["xfp"],
            })
    league_avg = mean(r["actual"] for r in records)
    for r in records:
        r["league average"] = league_avg

    print(f"\nGOALIE STARTS: {len(records)} starts (league average {league_avg:.2f} pts/start, "
          f"home edge x{league.home_edge:.3f})")
    evaluate(records, ["league average", "goalie track record", "game model"], "group", min_games=1)


# ---------------------------------------------------------------------------
# League environment (a review's finding 4, 2026-12-09). The hypothesis: the
# league's scoring level drifts between seasons per stat, and the per-player
# update (each stat's prior counts as SKATER_K games) takes in a league-wide
# shift only player by player, slowly. The variant: every prior's rate of stat s
# times f_s = this season's pooled actual / pooled prior expectation over every
# skater-game before the Monday (players with a history prior; expected = his
# aged prior rate x that game's ice time, PP time for PPG/PPA), shrunk toward 1
# by a pseudo-count, either in expected events of the stat (Poisson-like: rare
# stats shrink more) or in skater-games; "carry" shrinks toward last season's
# full-season ratio instead (a steady bias of the priors, not this season's drift).
# A backtest variant only: the live model is unchanged (engine freeze).
# Result (2026-12-09, aged history priors, every skater and the band, Mondays from
# week 3): no shrink (events 25-6400, skater-games 2000-32000) or carry helps in both
# seasons. The learned factor's MAE change is +0.0003 to +0.0035 a game in 2025-26
# (paired SE 0.0001-0.0008), -0.0007 to +0.0021 in 2024-25; pairwise within 0.05 pp.
# Fit on 2024-25 (skater-games 32000) it costs +0.0006 to +0.0010 on 2025-26; carry, fit
# on 2025-26, costs +0.008 on 2024-25. Hits and blocks run high early in every season
# (e.g. hits x1.09 in late October 2025, x1.00 by December): a factor learned on the
# first weeks over-shoots. Scorers vs grinders of similar xFP: the gap moves 0.01-0.03
# a game, the wrong way in 2024-25 and inside noise in 2025-26.

ENV_SEASONS = (20242025, 20252026)
ENV_SHIFT_SEASONS = (20232024, 20242025, 20252026, 20262027)
ENV_EVENTS = (25, 100, 400, 1600, 6400)
ENV_PLAYER_GAMES = (2000, 8000, 32000)
ENV_SKIP = ("pm",)  # league plus-minus pools to ~0: a ratio of it is noise
ENV_WINDOWS = {"next week": 7, "next 4 weeks": 28}
ENV_BAND = (120, 450)  # projected-xFP ranks among active skaters: the adds and drops
ENV_ACTIVE_DAYS = 30
ENV_GAP_BIN = 0.25  # xFP a game: "similar" skaters for the scorers-vs-grinders gap
SCORING_STATS = ("g", "a", "ppg", "ppa", "shg", "sha", "gwg")
SHIFT_STATS = ("g", "a", "ppg", "ppa", "sog", "hit", "blk", "fow", "pim", "shg", "sha", "gwg")


def _exposure(game, stat: str) -> float:
    return game.pp_toi if stat in PP_STATS else game.toi


def env_pool(games, priors: dict, pool: dict | None = None) -> dict:
    """Add skater-games to a pool: per stat, actual and prior-expected totals, and
    the number of skater-games. Players without a history prior are left out."""
    pool = pool or {"actual": defaultdict(float), "expected": defaultdict(float), "n": 0}
    for g in games:
        prior = priors.get(g.player_id)
        if prior is None:
            continue
        pool["n"] += 1
        for s in SKATER_STATS:
            pool["actual"][s] += g.stats.get(s, 0.0)
            pool["expected"][s] += prior.per_toi[s] * _exposure(g, s)
    return pool


def env_factor(pool: dict, events: float | None = None, player_games: float | None = None,
               toward: dict | None = None) -> dict[str, float]:
    """Per stat, the pool's actual / expected, shrunk toward `toward` (default 1):
    by `events` pseudo-events, (A + m c) / (E + m), or by `player_games` pseudo
    skater-games, c + (A/E - c) n / (n + m). Neither: the raw ratio."""
    toward = toward or {}
    out = {}
    for s in SKATER_STATS:
        c = toward.get(s, 1.0)
        actual, expected = pool["actual"].get(s, 0.0), pool["expected"].get(s, 0.0)
        if s in ENV_SKIP or expected <= 0:
            out[s] = 1.0
        elif events is not None:
            out[s] = (actual + events * c) / (expected + events)
        elif player_games is not None:
            out[s] = c + (actual / expected - c) * pool["n"] / (pool["n"] + player_games)
        else:
            out[s] = actual / expected
    return out


def env_parts(prior: SkaterPrior, past: list) -> tuple[dict, dict]:
    """A projection is linear in a factor on the prior's rates: per stat, per game
    = a x f + b, a the prior's part and b this season's (same role)."""
    full = project_skater(prior, past).per_game
    zero = SkaterPrior(prior.position, prior.toi, prior.pp_toi, {s: 0.0 for s in SKATER_STATS})
    b = project_skater(zero, past).per_game
    return {s: full[s] - b[s] for s in SKATER_STATS}, b


def env_xfp(a: dict, b: dict, factor: dict) -> float:
    return fantasy_points({s: a[s] * factor.get(s, 1.0) + b[s] for s in SKATER_STATS}, SKATER_WEIGHTS)


def scoring_share(a: dict, b: dict) -> float:
    """The share of his projected points that comes from goals and assists (all kinds)."""
    total = env_xfp(a, b, {})
    scoring = sum(SKATER_WEIGHTS[s] * (a[s] + b[s]) for s in SCORING_STATS)
    return scoring / total if total > 0 else 0.0


def env_variants(pool: dict, carry: dict | None) -> dict[str, dict]:
    out = {"baseline": {}, "raw": env_factor(pool)}
    for m in ENV_EVENTS:
        out[f"events {m}"] = env_factor(pool, events=m)
    for m in ENV_PLAYER_GAMES:
        out[f"skater-games {m}"] = env_factor(pool, player_games=m)
    if carry:
        out["carry"] = dict(carry)
        for m in ENV_EVENTS:
            out[f"carry + events {m}"] = env_factor(pool, events=m, toward=carry)
    return out


def _aged_priors(season: int):
    seasons = history_of(season)
    priors, fallback = skater_priors([nhl_stats.skater_games(s) for s in seasons])
    born = {}
    for s in (season, *seasons):
        born.update(nhl_stats.skater_birth_dates(s))
    start = dt.date(season // 10_000, 10, 1)
    ages = {pid: (start - day).days / 365.25 for pid, day in born.items()}
    return {pid: aged(p, ages.get(pid)) for pid, p in priors.items()}, fallback, ages


def season_environment(season: int) -> tuple[dict, dict]:
    """The season's pool against its aged history priors (to date, for the season
    under way), and its league totals: stat counts and ice time over every skater."""
    priors, _, _ = _aged_priors(season)
    games = nhl_stats.skater_games(season)
    league = {"stats": defaultdict(float), "toi": 0.0, "pp_toi": 0.0, "n": len(games)}
    for g in games:
        league["toi"] += g.toi
        league["pp_toi"] += g.pp_toi
        for s in SKATER_STATS:
            league["stats"][s] += g.stats.get(s, 0.0)
    return env_pool(games, priors), league


def env_records(season: int, mondays_: list[dt.date] | None = None) -> tuple[list[dict], dict]:
    """One row per (Monday, skater active or with games ahead): every variant's
    xFP, his games and points a game in each window, his band rank. Also the
    factors used on each Monday."""
    priors, fallback, ages = _aged_priors(season)
    try:
        carry = env_factor(season_environment(season - 10_001)[0])
    except Exception:  # no data for the season before: no carried variants
        carry = None
    games = nhl_stats.skater_games(season)
    by_player: dict[int, list] = defaultdict(list)
    for g in games:
        by_player[g.player_id].append(g)
    dates = {pid: [g.date for g in gs] for pid, gs in by_player.items()}
    if mondays_ is None:
        mondays_ = mondays(games[0].date, games[-1].date, max(ENV_WINDOWS.values()) // 7)
    rows, factors, pool, i = [], {}, None, 0
    for monday in mondays_:
        j = i
        while j < len(games) and games[j].date < monday:
            j += 1
        pool = env_pool(games[i:j], priors, pool)
        i = j
        variants = env_variants(pool, carry)
        factors[monday] = variants
        week = []
        for pid, gs in by_player.items():
            cut = bisect.bisect_left(dates[pid], monday)
            past = gs[:cut]
            active = bool(past) and (monday - past[-1].date).days <= ENV_ACTIVE_DAYS
            windows = {}
            for name, days in ENV_WINDOWS.items():
                ahead = gs[cut:bisect.bisect_left(dates[pid], monday + dt.timedelta(days=days))]
                windows[name] = (len(ahead), mean(skater_fp(g) for g in ahead) if ahead else None)
            if not active and not any(n for n, _ in windows.values()):
                continue
            group = "D" if gs[0].position == "D" else "F"
            prior = priors.get(pid) or aged(fallback[group], ages.get(pid))
            a, b = env_parts(prior, past)
            week.append({"monday": monday, "pid": pid, "group": group, "active": active, "win": windows,
                         "share": scoring_share(a, b),
                         "xfp": {name: env_xfp(a, b, f) for name, f in variants.items()}})
        ranked = sorted((r for r in week if r["active"]), key=lambda r: -r["xfp"]["baseline"])
        for rank, r in enumerate(ranked, 1):
            r["rank"] = rank
        for r in week:
            r["band"] = ENV_BAND[0] <= r.get("rank", 0) <= ENV_BAND[1]
        rows += week
    return rows, factors


def _scored(rows: list[dict], window: str) -> list[dict]:
    return [r for r in rows if r["win"][window][0]]


def paired_mae(rows: list[dict], window: str, model: str, base: str = "baseline") -> tuple[float, float, float]:
    """(base MAE, model MAE - base MAE, its SE clustered by player), weighted by games."""
    rows = _scored(rows, window)
    weight = sum(r["win"][window][0] for r in rows)
    base_err = diff = 0.0
    by_player = defaultdict(list)
    for r in rows:
        n, actual = r["win"][window]
        d = n * (abs(r["xfp"][model] - actual) - abs(r["xfp"][base] - actual))
        base_err += n * abs(r["xfp"][base] - actual)
        diff += d
        by_player[r["pid"]].append((n, d))
    diff /= weight
    var = sum(sum(d - n * diff for n, d in items) ** 2 for items in by_player.values())
    return base_err / weight, diff, math.sqrt(var) / weight


def mean_bias(rows: list[dict], window: str, model: str) -> tuple[float, float]:
    """(projected - actual a game, weighted by games; SE clustered by Monday: the
    level's errors are shared by everyone that week)."""
    rows = _scored(rows, window)
    weight = sum(r["win"][window][0] for r in rows)
    by_monday = defaultdict(list)
    total = 0.0
    for r in rows:
        n, actual = r["win"][window]
        total += n * (r["xfp"][model] - actual)
        by_monday[r["monday"]].append((n, n * (r["xfp"][model] - actual)))
    bias = total / weight
    var = sum(sum(e - n * bias for n, e in items) ** 2 for items in by_monday.values())
    return bias, math.sqrt(var) / weight


def paired_pairwise(rows: list[dict], window: str, models: list[str], base: str = "baseline",
                    min_games: int = 2) -> dict[str, tuple[float, float, float]]:
    """Per model: (share of same-position pairs ranked as the results did, minus the
    base's, SE clustered by Monday). Pairs tied in results are left out, a tie in
    projection counts half; every model is scored on the same pairs."""
    import numpy as np
    buckets = defaultdict(list)
    for r in rows:
        n, actual = r["win"][window]
        if n >= min_games:
            buckets[(r["monday"], r["group"])].append(r)
    sums = {m: defaultdict(float) for m in {*models, base}}
    pairs = defaultdict(int)
    for (monday, _), items in buckets.items():
        actual = np.array([r["win"][window][1] for r in items])
        upper = np.triu_indices(len(items), 1)
        da = np.sign(actual[:, None] - actual[None, :])[upper]
        keep = da != 0
        da = da[keep]
        pairs[monday] += int(keep.sum())
        for m in sums:
            p = np.array([r["xfp"][m] for r in items])
            dp = np.sign(p[:, None] - p[None, :])[upper][keep]
            sums[m][monday] += float(np.where(dp == 0, 0.5, dp == da).sum())
    total = sum(pairs.values())
    out = {}
    for m in models:
        d = {k: sums[m][k] - sums[base][k] for k in pairs}
        diff = sum(d.values()) / total
        se = math.sqrt(sum((d[k] - diff * pairs[k]) ** 2 for k in pairs)) / total
        out[m] = (sum(sums[m].values()) / total, diff, se)
    return out


def relative_gap(rows: list[dict], window: str, model: str, base: str = "baseline") -> dict:
    """Scorers vs grinders of similar xFP in the band: within each Monday, the top and
    bottom third by scoring share, in bins of ENV_GAP_BIN of base xFP. Per bin, the
    change in their projected gap (model - base), and the base's and model's relative
    miss (scorers' actual - projected, minus grinders'): + = scorers under-projected
    relative to grinders. Pooled over bins by pairs, SE clustered by Monday."""
    by_monday = defaultdict(list)
    for r in _scored(rows, window):
        if r["band"]:
            by_monday[r["monday"]].append(r)
    per_monday = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # weight, gap change, base miss, model miss
    for monday, items in by_monday.items():
        shares = sorted(r["share"] for r in items)
        lo, hi = shares[len(shares) // 3], shares[2 * len(shares) // 3]
        bins = defaultdict(lambda: ([], []))
        for r in items:
            side = 0 if r["share"] >= hi else 1 if r["share"] <= lo else None
            if side is not None:
                bins[int(r["xfp"][base] // ENV_GAP_BIN)][side].append(r)
        for scorers, grinders in bins.values():
            if not scorers or not grinders:
                continue
            w = len(scorers) * len(grinders)

            def avg(group, f):
                n = sum(r["win"][window][0] for r in group)
                return sum(r["win"][window][0] * f(r) for r in group) / n

            change = (mean(r["xfp"][model] - r["xfp"][base] for r in scorers)
                      - mean(r["xfp"][model] - r["xfp"][base] for r in grinders))
            miss = {m: avg(scorers, lambda r: r["win"][window][1] - r["xfp"][m])
                    - avg(grinders, lambda r: r["win"][window][1] - r["xfp"][m]) for m in (base, model)}
            acc = per_monday[monday]
            acc[0] += w
            acc[1] += w * change
            acc[2] += w * miss[base]
            acc[3] += w * miss[model]
    weight = sum(v[0] for v in per_monday.values())
    out = {"mondays": len(per_monday)}
    for k, key in ((1, "gap change"), (2, "base miss"), (3, "model miss")):
        value = sum(v[k] for v in per_monday.values()) / weight
        se = math.sqrt(sum((v[k] - value * v[0]) ** 2 for v in per_monday.values())) / weight
        out[key] = (value, se)
    return out


def _env_table(rows: list[dict], window: str, pool: str, models: list[str]) -> dict[str, float]:
    """Prints one window x pool; returns each model's MAE change."""
    sub = [r for r in rows if pool == "all" or r["band"]]
    pairwise = paired_pairwise(sub, window, models)
    print(f"  {window}, {pool} ({len(_scored(sub, window))} player-Mondays)")
    print(f"    {'variant':24}{'MAE':>7}{'dMAE':>9}{'+/-':>7}{'pairwise':>10}{'dpw pp':>8}{'+/-':>6}"
          f"{'bias':>8}{'+/-':>6}")
    out = {}
    for m in models:
        base_mae, d, se = paired_mae(sub, window, m)
        pw, dpw, sepw = pairwise[m]
        bias, sebias = mean_bias(sub, window, m)
        out[m] = d
        print(f"    {m:24}{base_mae + d:7.3f}{d:+9.4f}{se:7.4f}{pw:10.1%}{100 * dpw:+8.2f}{100 * sepw:6.2f}"
              f"{bias:+8.3f}{sebias:6.3f}")
    return out


def _print_factors(factors: dict, names: list[str], stats=("g", "a", "ppg", "ppa", "sog", "hit", "blk")) -> None:
    mondays_ = sorted(factors)
    picks = [mondays_[k] for k in sorted({0, 2, 5, 10, len(mondays_) - 1}) if k < len(mondays_)]
    for name in names:
        print(f"    {name}: " + "  ".join(
            f"{m:%m-%d} " + " ".join(f"{s} {factors[m][name].get(s, 1.0):.2f}" for s in stats) for m in picks[:3]))
        print(f"    {'':{len(name) + 2}}" + "  ".join(
            f"{m:%m-%d} " + " ".join(f"{s} {factors[m][name].get(s, 1.0):.2f}" for s in stats) for m in picks[3:]))


def _short(season: int) -> str:
    return f"{season // 10_000 % 100:02d}-{season % 100:02d}"


def environment_shifts() -> None:
    """Each season's ratio to its priors (what a factor learns) and its league
    rate per 60 minutes (PP minutes for PPG/PPA) over the season before."""
    print("\nENVIRONMENT BY SEASON: actual / aged history prior, per stat (per ice time), full season "
          "(2026-27 to date); then league rate per 60 vs the season before")
    pools, leagues = {}, {}
    for season in (ENV_SHIFT_SEASONS[0] - 10_001, *ENV_SHIFT_SEASONS):
        pool, league = season_environment(season) if season in ENV_SHIFT_SEASONS else (None, None)
        if league is None:
            games = nhl_stats.skater_games(season)
            league = {"stats": defaultdict(float), "toi": sum(g.toi for g in games),
                      "pp_toi": sum(g.pp_toi for g in games), "n": len(games)}
            for g in games:
                for s in SKATER_STATS:
                    league["stats"][s] += g.stats.get(s, 0.0)
        pools[season], leagues[season] = pool, league
    print(f"  {'':12}" + "".join(f"{s:>7}" for s in SHIFT_STATS) + f"{'pts':>7}{'toi':>7}{'pp toi':>8}")
    for season in ENV_SHIFT_SEASONS:
        pool = pools[season]
        f = env_factor(pool)
        pts = (sum(SKATER_WEIGHTS[s] * pool["actual"][s] for s in SKATER_STATS)
               / sum(SKATER_WEIGHTS[s] * pool["expected"][s] for s in SKATER_STATS))
        print(f"  {_short(season):<12}" + "".join(f"{f[s]:7.3f}" for s in SHIFT_STATS) + f"{pts:7.3f}")
    for season in ENV_SHIFT_SEASONS:
        now, before = leagues[season], leagues[season - 10_001]

        def rate(lg, s):
            return lg["stats"][s] / (lg["pp_toi"] if s in PP_STATS else lg["toi"])

        pts_now = sum(SKATER_WEIGHTS[s] * now["stats"][s] for s in SKATER_STATS) / now["n"]
        pts_before = sum(SKATER_WEIGHTS[s] * before["stats"][s] for s in SKATER_STATS) / before["n"]
        print(f"  {_short(season - 10_001) + '>' + _short(season):<12}"
              + "".join(f"{rate(now, s) / rate(before, s):7.3f}" for s in SHIFT_STATS)
              + f"{pts_now / pts_before:7.3f}{(now['toi'] / now['n']) / (before['toi'] / before['n']):7.3f}"
              f"{(now['pp_toi'] / now['n']) / (before['pp_toi'] / before['n']):8.3f}")
    print("  (pts: league fantasy points a skater-game, ratio; toi / pp toi: a skater-game's, ratio)")


def backtest_environment(seasons=ENV_SEASONS) -> None:
    environment_shifts()
    records = {s: env_records(s) for s in seasons}
    models = None
    deltas = {}
    for season, (rows, factors) in records.items():
        models = [m for m in factors[min(factors)] if m != "baseline"]
        mondays_ = sorted(factors)
        print(f"\nENVIRONMENT FACTOR {season}: {len(mondays_)} Mondays {mondays_[0]} - {mondays_[-1]}; "
              f"MAE / pairwise vs the baseline (aged history prior, as check_form), paired SEs")
        _print_factors(factors, ["raw", "events 400", "carry"] if "carry" in factors[mondays_[0]] else
                       ["raw", "events 400"])
        for window in ENV_WINDOWS:
            for pool in ("all", "band"):
                deltas[(season, window, pool)] = _env_table(rows, window, pool, ["baseline", *models])
        for window in ENV_WINDOWS:
            for m in ("raw", "events 400", "carry"):
                if m not in models:
                    continue
                g = relative_gap(rows, window, m)
                print(f"  relative gap, band, {window}, {m}: {g['mondays']} Mondays; scorers - grinders of similar "
                      f"xFP, pts a game: gap change {g['gap change'][0]:+.3f} ({g['gap change'][1]:.3f}); "
                      f"miss, base {g['base miss'][0]:+.3f} ({g['base miss'][1]:.3f}), "
                      f"variant {g['model miss'][0]:+.3f} ({g['model miss'][1]:.3f})")
    print("\nFIT ON ONE SEASON, CHECK ON THE OTHER (pick: lowest mean MAE change, all skaters, both windows)")
    picks = []
    for fit in seasons:
        for check in seasons:
            if check == fit:
                continue
            candidates = [m for m in models if m in deltas[(fit, "next week", "all")]
                          and m in deltas[(check, "next week", "all")]]
            pick = min(candidates, key=lambda m: mean(deltas[(fit, w, "all")][m] for w in ENV_WINDOWS))
            picks.append(pick)
            print(f"  fit {fit}: {pick}; on {check}: " + ", ".join(
                f"{w} {p} {deltas[(check, w, p)][pick]:+.4f}" for w in ENV_WINDOWS for p in ("all", "band")))
    events = [float(p.split()[-1]) for p in picks if p.startswith("events ")]
    now_environment(pick_events=events[0] if events else 400)


def now_environment(season: int = 20262027, pick_events: float = 400) -> None:
    """This season so far: the factors, and what they would do to the band's
    scorers-vs-grinders gaps on the latest Monday (projection only)."""
    games = nhl_stats.skater_games(season)
    last = games[-1].date
    monday = last - dt.timedelta(days=last.weekday())
    if monday > last:
        monday -= dt.timedelta(days=7)
    rows, factors = env_records(season, [monday])
    name = f"events {pick_events:g}"
    print(f"\nTHIS SEASON {season} through {monday}: factors raw / {name} / carry")
    for m in ("raw", name, "carry"):
        if m in factors[monday]:
            print(f"  {m:12}" + " ".join(f"{s} {factors[monday][m].get(s, 1.0):.3f}" for s in SHIFT_STATS))
    band = [r for r in rows if r["band"]]
    shares = sorted(r["share"] for r in band)
    lo, hi = shares[len(shares) // 3], shares[2 * len(shares) // 3]
    for m in ("raw", name, "carry"):
        if m not in factors[monday]:
            continue
        lift = {k: [r["xfp"][m] - r["xfp"]["baseline"] for r in band if test(r["share"])]
                for k, test in (("scorers", lambda x: x >= hi), ("grinders", lambda x: x <= lo),
                                ("all", lambda x: True))}
        print(f"  {m:12} band xFP a game, change: scorers (top third by scoring share, >= {hi:.2f}) "
              f"{mean(lift['scorers']):+.3f}, grinders (<= {lo:.2f}) {mean(lift['grinders']):+.3f}, "
              f"all {mean(lift['all']):+.3f}; gap {mean(lift['scorers']) - mean(lift['grinders']):+.3f} a game")


# Goals from shots (review finding 5, 2026-12-09). The live model updates goals on
# their own (SKATER_K 60 games), so this season's shot volume, which settles within
# ~20 games, never reaches goals. The variant: goals a game = projected shots a game
# (the live model's) x a shooting % pooling his past seasons' goals and shots
# (SEASON_WEIGHTS, times a history weight) with this season's, regressed toward his
# position group's shooting % with `pseudo shots` of it. Every other stat stays live.
# Two more at the fit: "all goal stats" (PP, SH and game-winning goals move with goals)
# and "prior only" (the goals prior = the prior's shots x his past shooting %, then the
# live update of goals on their own: what the shooting-% prior alone does, without
# this season's shots reaching goals).
SH_PSEUDO_SHOTS = (25, 50, 100, 150, 200, 400, 800)
SH_HISTORY_WEIGHTS = (1.0, 0.5)
# The fit (2026-12-09): goals' squared error, every skater, best at 150 pseudo shots and
# history x1 on 2024-25 (next week and next 4) and within 0.1% of the best on 2025-26.
# Result at the fit, 2024-25 / 2025-26: goals' MSE better in both (every skater, next week
# -0.4%, 2.4 / 2.6 SE), but fantasy points barely move: MAE -0.003 / -0.002 (top 400, next
# week), -0.002 / -0.001 (band, 1.6 / 1.1 SE), none over 2 SE in 4 weeks, pairwise within
# 0.1 pp; after a role jump +0.001 / -0.006 (mixed), the under-projection unchanged. Not adopted.
SH_FIT = 150
GOAL_SUBSETS = ("ppg", "shg", "gwg")  # kinds of goals, moved with goals in the "all goal stats" variant
BAND = (120, 450)  # projected-xFP ranks among active skaters that Monday: the adds and drops (check_gaps)
ACTIVE_DAYS = 30


def shooting_history(past_seasons: list[list]) -> tuple[dict[int, tuple[float, float]], dict[str, float]]:
    """(player -> (goals, shots) over past seasons, weighted by SEASON_WEIGHTS),
    and each position group's ("F", "D") shooting % over them."""
    totals: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
    group_totals = {"F": [0.0, 0.0], "D": [0.0, 0.0]}
    for weight, season in zip(SEASON_WEIGHTS, past_seasons):
        for g in season:
            goals, shots = g.stats.get("g", 0.0), g.stats.get("sog", 0.0)
            for acc in (totals[g.player_id], group_totals["D" if g.position == "D" else "F"]):
                acc[0] += weight * goals
                acc[1] += weight * shots
    return ({pid: (gl, sh) for pid, (gl, sh) in totals.items()},
            {grp: gl / sh if sh else 0.0 for grp, (gl, sh) in group_totals.items()})


def shooting_pct(goals: float, shots: float, group_pct: float, pseudo_shots: float) -> float:
    """Goals per shot, regressed toward the group's with `pseudo_shots` of it."""
    return (goals + pseudo_shots * group_pct) / (shots + pseudo_shots)


def goals_from_shots(per_game: dict[str, float], sh_pct: float, scale_subsets: bool = False) -> dict[str, float]:
    """A projection's stats a game with goals = its shots x `sh_pct`. `scale_subsets`:
    PP, SH and game-winning goals move by the same ratio (they are goals too)."""
    out = dict(per_game)
    out["g"] = per_game["sog"] * sh_pct
    if scale_subsets and per_game["g"] > 0:
        for s in GOAL_SUBSETS:
            out[s] = per_game[s] * out["g"] / per_game["g"]
    return out


def with_shooting_prior(prior: SkaterPrior, sh_pct: float) -> SkaterPrior:
    """The prior with its goals rate = its shots rate x `sh_pct` (the rest unchanged)."""
    return SkaterPrior(prior.position, prior.toi, prior.pp_toi, {**prior.per_toi, "g": prior.per_toi["sog"] * sh_pct})


def paired_error(records: list[dict], actual: str, proj: str, base: str, model: str,
                 square: bool = False) -> tuple[float, float, float]:
    """(model's mean error, its difference from base's, the difference's SE clustered
    by player), games-weighted: r[proj][model] against r[actual], absolute (MAE) or
    `square`d (MSE, a mean's proper score)."""
    def loss(r: dict, name: str) -> float:
        e = r[proj][name] - r[actual]
        return e * e if square else abs(e)
    w = sum(r["n"] for r in records)
    d = [r["n"] * (loss(r, model) - loss(r, base)) for r in records]
    diff = sum(d) / w
    by_player: dict[int, float] = defaultdict(float)
    for x, r in zip(d, records):
        by_player[r["pid"]] += x - r["n"] * diff
    error = sum(r["n"] * loss(r, model) for r in records) / w
    return error, diff, float(np.sqrt(sum(v * v for v in by_player.values()))) / w


def shooting_pairwise(records: list[dict], base: str, model: str, min_games: int = 2) -> tuple[float, float, float]:
    """(model's pairwise, its difference from base's, the difference's SE): the share
    of same-position pairs (same Monday, each with `min_games`+ games, results not tied)
    ranked as the results were, a tied projection counting half, the same pairs for
    both. SE clustered by r["block"] (blocks of Mondays as long as the horizon, so
    overlapping windows share a block)."""
    buckets = defaultdict(list)
    for r in records:
        if r["n"] >= min_games:
            buckets[(r["week"], r["group"])].append(r)
    blocks: dict[int, np.ndarray] = defaultdict(lambda: np.zeros(3))
    for rows in buckets.values():
        if len(rows) < 2:
            continue
        iu = np.triu_indices(len(rows), 1)
        actual = np.array([r["actual"] for r in rows])
        da = np.sign(actual[:, None] - actual[None, :])[iu]
        keep = da != 0
        agree = []
        for name in (base, model):
            p = np.array([r["xfp"][name] for r in rows])
            dp = np.sign(p[:, None] - p[None, :])[iu][keep]
            agree.append(float(np.where(dp == 0, 0.5, dp == da[keep]).sum()))
        blocks[rows[0]["block"]] += (agree[0], agree[1], float(keep.sum()))
    total = sum(b[2] for b in blocks.values())
    if not total:
        return float("nan"), float("nan"), float("nan")
    diff = sum(b[1] - b[0] for b in blocks.values()) / total
    se = float(np.sqrt(sum((b[1] - b[0] - diff * b[2]) ** 2 for b in blocks.values()))) / total
    return sum(b[1] for b in blocks.values()) / total, diff, se


def shooting_records(target: int, horizon_weeks: int, fit_shots: float) -> tuple[list[dict], list[str]]:
    """One record per (Monday, skater with games in the window): his actual points
    and goals a game, the live model's projection (aged priors, as the bot) and every
    goals-from-shots variant's, and his pools (top 400 by season points, the band that
    Monday, a role jump)."""
    seasons = history_of(target)
    history = [nhl_stats.skater_games(s) for s in seasons]
    priors, fallback = skater_priors(history)
    shooting, group_pct = shooting_history(history)
    games = nhl_stats.skater_games(target)
    born = {}
    for season_id in (target, *seasons):
        born.update(nhl_stats.skater_birth_dates(season_id))
    start = dt.date(target // 10_000, 10, 1)
    ages = {pid: (start - day).days / 365.25 for pid, day in born.items()}
    by_player: dict[int, list] = defaultdict(list)
    for g in games:
        by_player[g.player_id].append(g)
    season_fpg = {pid: mean(skater_fp(g) for g in gs) for pid, gs in by_player.items()
                  if len(gs) >= MIN_GAMES_RELEVANT}
    relevant = set(sorted(season_fpg, key=season_fpg.get, reverse=True)[:RELEVANT_SKATERS])

    grid = {f"sh% {m} shots, hist x{h:g}": (m, h, False) for h in SH_HISTORY_WEIGHTS for m in SH_PSEUDO_SHOTS}
    grid[f"sh% {fit_shots:g} shots, all goal stats"] = (fit_shots, 1.0, True)
    prior_only = f"sh% {fit_shots:g} shots, prior only"
    print(f"{target}: shooting % over the past seasons F {group_pct['F']:.4f}, D {group_pct['D']:.4f}")
    records = []
    for i, monday in enumerate(mondays(games[0].date, games[-1].date, horizon_weeks)):
        week_end = monday + dt.timedelta(days=7 * horizon_weeks)
        week = []
        for pid, player_games in by_player.items():
            past = [g for g in player_games if g.date < monday]
            upcoming = [g for g in player_games if monday <= g.date < week_end]
            active = bool(past) and (monday - past[-1].date).days <= ACTIVE_DAYS
            if not (upcoming or active):
                continue
            group = "D" if player_games[0].position == "D" else "F"
            prior = aged(priors.get(pid) or fallback[group], ages.get(pid))
            proj = project_skater(prior, past)
            hist_goals, hist_shots = shooting.get(pid, (0.0, 0.0))
            goals = sum(g.stats.get("g", 0.0) for g in past)
            shots = sum(g.stats.get("sog", 0.0) for g in past)
            xfp, goals_proj = {"model": proj.xfp}, {"model": proj.per_game["g"]}
            for name, (m, h, subsets) in grid.items():
                sh = shooting_pct(h * hist_goals + goals, h * hist_shots + shots, group_pct[group], m)
                per_game = goals_from_shots(proj.per_game, sh, subsets)
                xfp[name] = fantasy_points(per_game, SKATER_WEIGHTS)
                goals_proj[name] = per_game["g"]
            alone = project_skater(
                with_shooting_prior(prior, shooting_pct(hist_goals, hist_shots, group_pct[group], fit_shots)), past)
            xfp[prior_only], goals_proj[prior_only] = alone.xfp, alone.per_game["g"]
            week.append({
                "week": monday, "block": i // horizon_weeks, "pid": pid, "group": group, "n": len(upcoming),
                "active": active, "top": pid in relevant, "jump": role_jump(past), "band": False,
                "actual": mean(skater_fp(g) for g in upcoming) if upcoming else None,
                "goals": mean(g.stats.get("g", 0.0) for g in upcoming) if upcoming else None,
                "xfp": xfp, "goals_proj": goals_proj,
            })
        ranked = sorted((r for r in week if r["active"]), key=lambda r: -r["xfp"]["model"])
        for rank, r in enumerate(ranked, 1):
            r["band"] = BAND[0] <= rank <= BAND[1]
        records += [r for r in week if r["n"]]
    return records, ["model", *grid, prior_only]


def backtest_shooting(target: int = TARGET, horizon_weeks: int = 1, fit_shots: float = SH_FIT) -> None:
    records, models = shooting_records(target, horizon_weeks, fit_shots)
    pools = {
        "top 400 (season points)": [r for r in records if r["top"]],
        "every skater": records,
        f"band {BAND[0]}-{BAND[1]} (projected rank that Monday)": [r for r in records if r["band"]],
    }
    for name in list(pools):
        pools[f"{name}, after a role jump"] = [r for r in pools[name] if r["jump"]]
    print(f"\nGOALS FROM SHOTS {target}, next {horizon_weeks} week(s). d = variant - live model (aged priors); "
          f"SE clustered by player (MAE), by blocks of {horizon_weeks} Monday(s) (pairwise)")
    for pool, rows in pools.items():
        print(f"\n{pool}: {len(rows)} player-weeks, {len({r['pid'] for r in rows})} players")
        print(f"{'model':<32}{'MAE':>7}{'dMAE':>9}{'(SE)':>8}{'pairw':>8}{'dpw pp':>8}{'(SE)':>6}"
              f"{'bias':>8}{'goalMAE':>9}{'d':>9}{'(SE)':>8}{'goalMSE':>9}{'d':>10}{'(SE)':>9}{'g bias':>8}")
        w = sum(r["n"] for r in rows)
        for model in models:
            mae, d, se = paired_error(rows, "actual", "xfp", "model", model)
            pw, dpw, sepw = shooting_pairwise(rows, "model", model)
            g_mae, dg, seg = paired_error(rows, "goals", "goals_proj", "model", model)
            g_mse, dsq, sesq = paired_error(rows, "goals", "goals_proj", "model", model, square=True)
            bias = sum(r["n"] * (r["xfp"][model] - r["actual"]) for r in rows) / w
            g_bias = sum(r["n"] * (r["goals_proj"][model] - r["goals"]) for r in rows) / w
            print(f"{model:<32}{mae:>7.3f}{d:>+9.4f}{se:>8.4f}{pw:>8.2%}{100 * dpw:>+8.2f}{100 * sepw:>6.2f}"
                  f"{bias:>+8.3f}{g_mae:>9.4f}{dg:>+9.5f}{seg:>8.5f}{g_mse:>9.5f}{dsq:>+10.6f}{sesq:>9.6f}{g_bias:>+8.4f}")


# A power-play promotion: the last 3 games' PP time this far above the 10 before (seconds).
JUMP_PP = 60
# The seasons the bot's cache holds with both seasons of history (the stats API refuses
# every query since 2026-12-18; the Check workflow's cache has them).
ROLE_JUMP_SEASONS = (20252026, 20262027)


def pp_jump(past: list) -> bool:
    """His last 3 games' power-play time is JUMP_PP above the 10 before."""
    if len(past) < 13:
        return False
    return mean(g.pp_toi for g in past[-3:]) - mean(g.pp_toi for g in past[-13:-3]) >= JUMP_PP


def _now_role(prior: SkaterPrior, past: list, toi_games: int = 3) -> float:
    """The projection with this season's rates but ice time (and PP time) from his last
    `toi_games` games alone: the role as it is now."""
    base = project_skater(prior, past)
    recent = past[-toi_games:]
    toi = mean(g.toi for g in recent)
    pp_toi = mean(g.pp_toi for g in recent)
    out = 0.0
    for s in SKATER_STATS:
        role, now = (base.pp_toi, pp_toi) if s in PP_STATS else (base.toi, toi)
        per_game = base.per_game[s] * (now / role if role else 1.0)
        out += per_game * SKATER_WEIGHTS[s]
    return out


def role_jump_records(target: int, horizon_weeks: int = 1) -> list[dict]:
    """Every skater, every Monday from week 3: the model, and the role-jump variants
    (the last 3 games' role, a 2-game ice-time half-life) where his ice time or PP time
    just jumped. The rows are `paired_mae`'s shape (`win[window] = (games, actual)`)."""
    seasons = history_of(target)
    history = [nhl_stats.skater_games(s) for s in seasons]
    priors, fallback = skater_priors(history)
    games = nhl_stats.skater_games(target)
    born = {}
    for season_id in (target, *seasons):
        born.update(nhl_stats.skater_birth_dates(season_id))
    start = dt.date(target // 10_000, 10, 1)
    ages = {pid: (start - day).days / 365.25 for pid, day in born.items()}
    by_player: dict[int, list] = defaultdict(list)
    for g in games:
        by_player[g.player_id].append(g)
    fast = Params(toi_halflife_games=2.0, toi_prior_games=0.5)
    rows = []
    for monday in mondays(games[0].date, games[-1].date, horizon_weeks):
        week_end = monday + dt.timedelta(days=7 * horizon_weeks)
        for pid, player_games in by_player.items():
            upcoming = [g for g in player_games if monday <= g.date < week_end]
            if not upcoming:
                continue
            past = [g for g in player_games if g.date < monday]
            prior = priors.get(pid) or fallback["D" if player_games[0].position == "D" else "F"]
            prior = aged(prior, ages.get(pid))
            model = project_skater(prior, past).xfp
            toi_jump, pp = role_jump(past), pp_jump(past)
            row = {"pid": pid, "monday": monday, "group": "D" if player_games[0].position == "D" else "F",
                   "win": {"w": (len(upcoming), mean(skater_fp(g) for g in upcoming))},
                   "toi_jump": toi_jump, "pp_jump": pp, "xfp": {"model": model}}
            jumped = toi_jump or pp
            row["xfp"]["now role"] = _now_role(prior, past) if jumped else model
            row["xfp"]["fast role"] = project_skater(prior, past, fast).xfp if jumped else model
            rows.append(row)
    return rows


def _fit_shift(rows: list[dict], flag) -> float:
    """The games-weighted mean miss (actual - model) of the flagged rows: the additive term."""
    picked = [r for r in rows if flag(r)]
    w = sum(r["win"]["w"][0] for r in picked)
    return sum(r["win"]["w"][0] * (r["win"]["w"][1] - r["xfp"]["model"]) for r in picked) / w if w else 0.0


def backtest_role_jump(horizon_weeks: int = 1) -> None:
    """Does a role jump deserve more than the 6-game ice-time blend gives it? Every
    skater, both seasons; an additive term fit on one season is checked on the other."""
    flags = {"ice-time jump": lambda r: r["toi_jump"], "PP jump": lambda r: r["pp_jump"],
             "either": lambda r: r["toi_jump"] or r["pp_jump"]}
    data = {s: role_jump_records(s, horizon_weeks) for s in ROLE_JUMP_SEASONS}
    for season, rows in data.items():
        other = data[[s for s in ROLE_JUMP_SEASONS if s != season][0]]
        for name, flag in flags.items():
            c = _fit_shift(other, flag)
            for r in rows:
                r["xfp"][f"+{name} shift"] = r["xfp"]["model"] + (c if flag(r) else 0.0)
        print(f"\nROLE JUMPS {season}, next {horizon_weeks} week(s), every skater: {len(rows)} player-weeks")
        for name, flag in flags.items():
            sub = [r for r in rows if flag(r)]
            c = _fit_shift(other, flag)
            print(f"  {name}: {len(sub)} player-weeks, miss here {_fit_shift(rows, flag):+.3f} a game, "
                  f"shift fit on the other season {c:+.3f}")
            for model in ("now role", "fast role", f"+{name} shift"):
                if model.startswith("+") and not model.startswith(f"+{name}"):
                    continue
                base, d, se = paired_mae(sub, "w", model, "model")
                b, bse = mean_bias(sub, "w", model)
                bm, _ = mean_bias(sub, "w", "model")
                pw = paired_pairwise(rows, "w", [model], "model")[model]
                print(f"    {model:<26} MAE {base:.3f} {d:+.4f} ({se:.4f})  bias {bm:+.3f} -> {b:+.3f} ({bse:.3f})"
                      f"  pairwise, all skaters {100 * pw[1]:+.2f}pp ({100 * pw[2]:.2f})")
        for model in ("now role", "fast role", "+either shift"):
            base, d, se = paired_mae(rows, "w", model, "model")
            print(f"  all skaters, {model:<16} MAE {base:.4f} {d:+.5f} ({se:.5f})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--season", type=int, default=TARGET)
    parser.add_argument("--horizon", type=int, default=1, help="weeks ahead to score (the long run looks ~6 ahead)")
    parser.add_argument("--role-grid", action="store_true", help="ice-time half-lives x prior weight, skaters only")
    parser.add_argument("--all-players", action="store_true", help="every skater, not the top 400 by season points")
    parser.add_argument("--environment", action="store_true",
                        help="a league-wide factor per stat on every prior (2024-25 and 2025-26, plus the shifts)")
    parser.add_argument("--shooting", action="store_true",
                        help="goals from projected shots x a regressed shooting %%, every pool, skaters only")
    parser.add_argument("--sh-shots", type=float, default=SH_FIT, help="pseudo shots of the all-goal-stats variant")
    parser.add_argument("--role-jump", action="store_true",
                        help="ice-time and PP jumps: the last 3 games' role, a fast blend, a shift (both seasons)")
    args = parser.parse_args()
    if args.role_jump:
        backtest_role_jump(args.horizon)
        raise SystemExit
    if args.environment:
        backtest_environment()
        raise SystemExit
    if args.shooting:
        backtest_shooting(args.season, args.horizon, args.sh_shots)
        raise SystemExit
    backtest_skaters(args.season, args.horizon, args.role_grid, args.all_players)
    if not args.role_grid:
        backtest_goalie_starts(args.season)
