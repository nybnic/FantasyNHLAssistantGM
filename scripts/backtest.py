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
    python -m scripts.backtest --shooting --season 20242025 --horizon 4
      (goals as projected shots x a regressed shooting %, instead of a goals
      rate of their own; scored on the top 400, every skater, the add/drop band
      and after a role jump, with paired standard errors)
"""
from __future__ import annotations

import argparse
import datetime as dt
from collections import defaultdict
from statistics import mean

import numpy as np

from clients import nhl_stats
from config.league import GOALIE_WEIGHTS, SKATER_WEIGHTS, fantasy_points
from model import games as games_model
from model.projections import (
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


def paired_pairwise(records: list[dict], base: str, model: str, min_games: int = 2) -> tuple[float, float, float]:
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
            pw, dpw, sepw = paired_pairwise(rows, "model", model)
            g_mae, dg, seg = paired_error(rows, "goals", "goals_proj", "model", model)
            g_mse, dsq, sesq = paired_error(rows, "goals", "goals_proj", "model", model, square=True)
            bias = sum(r["n"] * (r["xfp"][model] - r["actual"]) for r in rows) / w
            g_bias = sum(r["n"] * (r["goals_proj"][model] - r["goals"]) for r in rows) / w
            print(f"{model:<32}{mae:>7.3f}{d:>+9.4f}{se:>8.4f}{pw:>8.2%}{100 * dpw:>+8.2f}{100 * sepw:>6.2f}"
                  f"{bias:>+8.3f}{g_mae:>9.4f}{dg:>+9.5f}{seg:>8.5f}{g_mse:>9.5f}{dsq:>+10.6f}{sesq:>9.6f}{g_bias:>+8.4f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--season", type=int, default=TARGET)
    parser.add_argument("--horizon", type=int, default=1, help="weeks ahead to score (the long run looks ~6 ahead)")
    parser.add_argument("--role-grid", action="store_true", help="ice-time half-lives x prior weight, skaters only")
    parser.add_argument("--all-players", action="store_true", help="every skater, not the top 400 by season points")
    parser.add_argument("--shooting", action="store_true",
                        help="goals from projected shots x a regressed shooting %%, every pool, skaters only")
    parser.add_argument("--sh-shots", type=float, default=SH_FIT, help="pseudo shots of the all-goal-stats variant")
    args = parser.parse_args()
    if args.shooting:
        backtest_shooting(args.season, args.horizon, args.sh_shots)
        raise SystemExit
    backtest_skaters(args.season, args.horizon, args.role_grid, args.all_players)
    if not args.role_grid:
        backtest_goalie_starts(args.season)
