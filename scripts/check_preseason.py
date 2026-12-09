"""DailyFaceoff's preseason projections, scored against this season's results.

Three judgment calls in `model/` rest on DFO's preseason projection and were
untested because the projections weren't archived (model/CLAUDE.md):
`PROJECTION_WEIGHT` 0.5 (the DFO / history blend), newcomers taking DFO whole
with an implied PP time, and durability = DFO projected GP. The preseason set
(`data/projections/dfo_<date>.json`, kept by `clients.dfo_projections.fetch`;
also in the private data repo, `dfo_projections/<year>/`) is now scored on the
season it projected. Out of sample: the priors use only past seasons and that
file. Scored as of a date (default today), on the games before it.

1. The blend weight. Skaters with NHL history and a DFO row (the only ones the
   weight touches), the bot's prior (history, aged, blended at w = 0 .. 1).
   a) Season so far (10+ GP): the preseason prior's points a game vs his points a
      game, weighted by games; MAE and pairwise (within F / D), each weight minus
      0.5 with a paired SE (clustered by player). Also the add/drop band: ranks
      120-450 by the 0.5 prior among skaters who have played.
   b) In season, what decides moves: on the opening night and every Monday after,
      the bot's projection (`project_skater`, the prior + this season's games before
      it) under each weight, scored on the next week and the next 4 weeks, as
      `scripts/backtest.py` scores (MAE weighted by games, pairwise within
      cutoff x F / D among 2+ games), all such skaters and the band (ranks 120-450
      that cutoff by the 0.5 projection among skaters active in the 30 days before;
      in the season's first 14 days, everyone with a DFO row too).
2. Newcomers (no NHL game in the 3 seasons before, a DFO row): the live prior
   (DFO whole, implied PP time) vs the position fallback (what a newcomer without a
   DFO row gets) and DFO whole without the implied PP time, season so far and in
   season. Then the PP rate the implied PP time assumes: newcomers' PP points per
   60 PP minutes vs veterans', and their projected vs actual PP time and PP points.
3. Durability: every DFO skater row matched to an NHL id, DFO's GP / 82 vs his share
   of his team's games so far (his teams' games while he was on them; 0 for
   someone who hasn't played, on his DFO team), by bin, with the slope of played on
   projected. No games-played filter.
4. League environment: actual / predicted per stat, by month, every skater who
   played (the bot's preseason prior at 0.5; newcomers DFO or the fallback), and the
   same for the in-season projection a week ahead.

    python -m scripts.check_preseason                          # as of today
    python -m scripts.check_preseason --asof 2026-12-09 --archive ../FantasyNHLAssistantGM-data
    python -m scripts.check_preseason --projections data/projections/dfo_Sept_23_2026.json

Needs the NHL stats API (cached) and DFO's team list (cached 30 days). The DFO
rows themselves stay out of this public repo (data/projections/ is gitignored).
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import re
from collections import defaultdict
from pathlib import Path

import numpy as np

from clients import dfo_lines, dfo_projections, nhl_client, nhl_stats
from config.league import SKATER_WEIGHTS, fantasy_points
from model.context import GAMES_PER_SEASON, HEALTHY_SHARE, current_season_id, skater_ages
from model.projections import (
    PP_STATS,
    PROJECTION_WEIGHT,
    SKATER_STATS,
    project_skater,
    season_skater_priors,
    skater_priors,
    with_projection,
)

WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
BASE = PROJECTION_WEIGHT
BAND = (120, 450)  # projected-xFP ranks: the adds and drops (check_gaps)
WINDOWS = {"next week": 7, "next 4 weeks": 28}
ACTIVE_DAYS = 30
OPENING_DAYS = 14  # before this, the band's pool also holds every DFO row (few have played)
MIN_GP_SEASON = 10
THIN_HISTORY = 30  # NHL games in the 3 seasons before: a rookie's few call-up games, regressed hard
MIN_GAMES_PAIRWISE = 2  # as scripts/backtest.py
MIN_PP_SECONDS = 30 * 60  # PP rates only for skaters with 30+ PP minutes
DURABILITY_BINS = (0.0, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 1.01)
SNAPSHOTS = (dfo_projections.SNAPSHOT_DIR, Path("archive/dfo_projections"),
             Path("../FantasyNHLAssistantGM-data/dfo_projections"), Path("../fantasynhlassistantgm-data/dfo_projections"))
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
NEWCOMER_MODELS = ("dfo whole", "dfo, no implied pp", "fallback")


# ---------------------------------------------------------------- the snapshot

def snapshot_date(updated: str | None) -> dt.date | None:
    """DFO's "Sept. 23, 2026" -> a date (None if unreadable)."""
    m = re.search(r"([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", updated or "")
    if not m or m.group(1).title() not in MONTHS:
        return None
    return dt.date(int(m.group(3)), MONTHS.index(m.group(1).title()) + 1, int(m.group(2)))


def preseason_file(dirs: list[Path], first_year: int) -> Path:
    """The earliest snapshot dated in `first_year` (the season's first year) found in
    `dirs` or their `<year>/` subfolders: the set DFO showed before the season."""
    found = []
    for root in dirs:
        for folder in (root / str(first_year), root):
            if not folder.is_dir():
                continue
            for path in folder.glob("*.json"):
                try:
                    day = snapshot_date(json.loads(path.read_text(encoding="utf-8")).get("updated"))
                except (ValueError, OSError):
                    continue
                if day and day.year == first_year:
                    found.append((day, str(path), path))
    if not found:
        raise SystemExit(f"No DFO projection snapshot for {first_year}: pass --projections or --archive")
    return min(found)[2]


# ---------------------------------------------------------------- scoring

def _cluster_se(weights: list[float], values: list[float], ids: list, mean: float) -> float:
    by_id = defaultdict(float)
    for w, v, i in zip(weights, values, ids):
        by_id[i] += w * (v - mean)
    total = sum(weights)
    return math.sqrt(sum(s * s for s in by_id.values())) / total if total else math.nan


def mae_table(records: list[dict], models: tuple, base) -> dict:
    """model -> (MAE, bias, MAE - base's, its SE clustered by player), weighted by games."""
    n = [r["n"] for r in records]
    ids = [r["pid"] for r in records]
    total = sum(n)
    out = {}
    base_err = [abs(r["proj"][base] - r["actual"]) for r in records]
    for m in models:
        err = [abs(r["proj"][m] - r["actual"]) for r in records]
        diff = [e - b for e, b in zip(err, base_err)]
        d = sum(w * x for w, x in zip(n, diff)) / total
        out[m] = (sum(w * e for w, e in zip(n, err)) / total,
                  sum(w * (r["proj"][m] - r["actual"]) for w, r in zip(n, records)) / total,
                  d, _cluster_se(n, diff, ids, d))
    return out


def _concordance(proj: np.ndarray, sa: np.ndarray) -> np.ndarray:
    """1 where the projection orders a pair as the result does, 0.5 on a projected tie."""
    sp = np.sign(proj[:, None] - proj[None, :])
    return np.where(sp == sa, 1.0, np.where(sp == 0, 0.5, 0.0))


def pairwise_table(records: list[dict], models: tuple, base, min_games: int = MIN_GAMES_PAIRWISE) -> dict:
    """model -> (pairwise accuracy, minus base's, its SE). Pairs within a record's
    `bucket` with different actuals; a projected tie counts half. The SE is dyadic
    (Fafchamps-Gubert): pairs sharing a player, in any bucket, are correlated."""
    buckets = defaultdict(list)
    for r in records:
        if r["n"] >= min_games:
            buckets[r["bucket"]].append(r)
    agree = {m: 0.0 for m in models}
    total = 0
    sums = {m: defaultdict(float) for m in models}  # per player: sum of (z_m - z_base) over his pairs
    count = defaultdict(float)  # per player: his pairs
    dsum = {m: 0.0 for m in models}
    dsq = {m: 0.0 for m in models}
    for rows in buckets.values():
        if len(rows) < 2:
            continue
        actual = np.array([r["actual"] for r in rows])
        sa = np.sign(actual[:, None] - actual[None, :])
        valid = (sa != 0) & ~np.eye(len(rows), dtype=bool)
        npairs = valid.sum() / 2
        total += npairs
        per_player = valid.sum(axis=1)
        for r, c in zip(rows, per_player):
            count[r["pid"]] += c
        zb = _concordance(np.array([r["proj"][base] for r in rows]), sa)
        for m in models:
            zm = zb if m == base else _concordance(np.array([r["proj"][m] for r in rows]), sa)
            agree[m] += (zm * valid).sum() / 2
            d = (zm - zb) * valid
            dsum[m] += d.sum() / 2
            dsq[m] += (d * d).sum() / 2
            for r, s in zip(rows, d.sum(axis=1)):
                sums[m][r["pid"]] += s
    out = {}
    for m in models:
        if not total:
            out[m] = (math.nan, math.nan, math.nan)
            continue
        mean = dsum[m] / total
        h2 = sum((sums[m][p] - mean * count[p]) ** 2 for p in count)
        e2 = dsq[m] - 2 * mean * dsum[m] + total * mean * mean
        out[m] = (agree[m] / total, mean, math.sqrt(max(h2 - e2, 0.0)) / total)
    return out


def print_scores(title: str, records: list[dict], models: tuple, base, labels=None) -> None:
    labels = labels or {m: m for m in models}
    players = len({r["pid"] for r in records})
    print(f"\n{title}: {len(records)} rows, {players} players, {sum(r['n'] for r in records):.0f} games")
    if not records:
        return
    mae, pair = mae_table(records, models, base), pairwise_table(records, models, base)
    print(f"  {'':22}{'MAE':>7}{'- base (SE)':>18}{'bias':>8}{'pairwise':>10}{'- base (SE)':>18}")
    for m in models:
        e, b, d, se = mae[m]
        p, pd_, pse = pair[m]
        dm = "" if m == base else f"{d:+.4f} ({se:.4f})"
        dp = "" if m == base else f"{pd_ * 100:+.2f}pp ({pse * 100:.2f})"
        print(f"  {labels[m]:22}{e:7.3f}{dm:>18}{b:+8.3f}{p:10.1%}{dp:>18}")


# ---------------------------------------------------------------- durability

def played_share(games: list, team_dates: dict[str, list[dt.date]], team: str | None) -> tuple[int, int]:
    """(games he played, his teams' games while he was on them), both before the
    as-of date `team_dates` holds. A team date belongs to the team of his latest game
    on or before it (before his first game: his first team). No games: his `team`'s."""
    if not games:
        return 0, len(team_dates.get(team, ())) if team else 0
    dates = [g.date for g in games]
    owned = 0
    for t in {g.team for g in games}:
        for d in team_dates.get(t, ()):
            i = bisect.bisect_right(dates, d) - 1
            owner = games[max(i, 0)].team
            owned += owner == t
    return len(games), max(owned, len(games))


def calibration(pairs: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(slope of y on x, its robust (HC1) SE, intercept), unweighted OLS."""
    n = len(pairs)
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    b = sum((x - mx) * (y - my) for x, y in pairs) / sxx
    a = my - b * mx
    v = sum(((x - mx) * (y - a - b * x)) ** 2 for x, y in pairs) / sxx ** 2 * n / max(n - 2, 1)
    return b, math.sqrt(v), a


def durability_bins(pairs: list[tuple[float, float]], edges=DURABILITY_BINS) -> list[tuple]:
    """[(lo, hi, n, mean projected, mean played, SE of played, n who played 0)]"""
    out = []
    for lo, hi in zip(edges, edges[1:]):
        ys = [(x, y) for x, y in pairs if lo <= x < hi]
        if not ys:
            continue
        n = len(ys)
        my = sum(y for _, y in ys) / n
        sd = math.sqrt(sum((y - my) ** 2 for _, y in ys) / (n - 1)) if n > 1 else math.nan
        out.append((lo, hi, n, sum(x for x, _ in ys) / n, my, sd / math.sqrt(n), sum(y == 0 for _, y in ys)))
    return out


# ---------------------------------------------------------------- data

def fp(game) -> float:
    return fantasy_points(game.stats, SKATER_WEIGHTS)


def cutoffs(first: dt.date, asof: dt.date, days: int) -> list[dt.date]:
    """Opening night, then every Monday after it, with `days` of results before `asof`."""
    out = [first]
    day = first + dt.timedelta(days=(7 - first.weekday()) % 7 or 7)
    while day <= asof:
        out.append(day)
        day += dt.timedelta(days=7)
    return [d for d in out if d + dt.timedelta(days=days) <= asof]


def load(asof: dt.date, projections: Path) -> dict:
    season = current_season_id(asof)
    past_ids = [season - 10_001 * i for i in (1, 2, 3)]
    past = [nhl_stats.skater_games(s) for s in past_ids]
    registry = nhl_client.current_rosters() + [
        {"id": g.player_id, "name": g.name, "team": g.team, "position": g.position} for g in past[0]]
    snapshot = json.loads(projections.read_text(encoding="utf-8"))
    rows = dfo_projections.match_to_nhl_ids(snapshot["skaters"], registry)
    rows = {pid: r for pid, r in rows.items() if r["position"] != "G"}
    ages = skater_ages(registry, past_ids, season)
    history, fallback = skater_priors(past)
    history_gp = defaultdict(int)
    for season_games in past:
        for g in season_games:
            history_gp[g.player_id] += 1
    priors = {w: season_skater_priors(past, rows, weight=w, ages=ages)[0] for w in WEIGHTS}
    newcomer = {}
    for pid, row in rows.items():
        if pid not in history:
            base = fallback["D" if row["position"] == "D" else "F"]
            newcomer[pid] = {"dfo whole": priors[BASE][pid], "dfo, no implied pp": with_projection(base, row, 1.0),
                             "fallback": base}
    by_player = defaultdict(list)
    team_dates = defaultdict(set)
    for g in nhl_stats.skater_games(season, today=asof):
        if g.date < asof:
            by_player[g.player_id].append(g)
            team_dates[g.team].add(g.date)
    nickname = {}
    for t in dfo_lines.teams():
        nickname[t["name"].split(" ")[-1].lower()] = t["code"]
        nickname[t["name"].lower()] = t["code"]
    return {"season": season, "snapshot": snapshot, "rows": rows, "history": set(history), "fallback": fallback,
            "thin": {p for p in history if history_gp[p] < THIN_HISTORY},
            "priors": priors, "newcomer": newcomer, "by_player": dict(by_player),
            "team_dates": {t: sorted(d) for t, d in team_dates.items()}, "nickname": nickname}


def group_of(position: str) -> str:
    return "D" if position == "D" else "F"


def prior_of(data: dict, pid: int, position: str, w: float = BASE):
    return data["priors"][w].get(pid) or data["fallback"][group_of(position)]


# ---------------------------------------------------------------- 1, 2: accuracy

def season_records(data: dict, pids, models_of) -> list[dict]:
    """Season so far: preseason per-game points vs actual, MIN_GP_SEASON+ games."""
    out = []
    for pid in pids:
        gs = data["by_player"].get(pid, [])
        if len(gs) < MIN_GP_SEASON:
            continue
        out.append({"pid": pid, "bucket": group_of(gs[0].position), "n": len(gs),
                    "actual": sum(fp(g) for g in gs) / len(gs),
                    "proj": {m: project_skater(p, []).xfp for m, p in models_of(pid).items()}})
    return out


def season_band(data: dict) -> set[int]:
    """Ranks BAND by the 0.5 preseason prior among every skater who has played."""
    ranked = sorted(data["by_player"], key=lambda p: -project_skater(
        prior_of(data, p, data["by_player"][p][0].position), []).xfp)
    return set(ranked[BAND[0] - 1:BAND[1]])


def inseason_records(data: dict, asof: dt.date, days: int) -> tuple[list[dict], list[dict], dict]:
    """(rows for skaters with history and a DFO row, rows for newcomers with a DFO
    row, per-stat sums for every skater: (month of the cutoff, stat) -> [pred, actual]).
    One row per cutoff x skater who plays in the window."""
    by_player, rows_, history, newcomer = data["by_player"], data["rows"], data["history"], data["newcomer"]
    first = min(g.date for gs in by_player.values() for g in gs)
    blended, new, env = [], [], defaultdict(lambda: [0.0, 0.0])
    dates = {pid: [g.date for g in gs] for pid, gs in by_player.items()}
    for cut in cutoffs(first, asof, days):
        end = cut + dt.timedelta(days=days)
        week = []
        for pid, gs in by_player.items():
            lo, hi = bisect.bisect_left(dates[pid], cut), bisect.bisect_left(dates[pid], end)
            past, ahead = gs[:lo], gs[lo:hi]
            active = (past and (cut - past[-1].date).days <= ACTIVE_DAYS) or (
                (cut - first).days < OPENING_DAYS and pid in rows_)
            if not (active or ahead):
                continue
            position = gs[0].position
            base = project_skater(prior_of(data, pid, position), past)
            row = {"pid": pid, "cut": cut, "bucket": (cut, group_of(position)), "n": len(ahead),
                   "actual": sum(fp(g) for g in ahead) / len(ahead) if ahead else None,
                   "active": bool(active), "x": base.xfp}
            if ahead:
                for s in SKATER_STATS:
                    acc = env[(cut.month, s)]
                    acc[0] += base.per_game[s] * len(ahead)
                    acc[1] += sum(g.stats.get(s, 0.0) for g in ahead)
                env[(cut.month, "_games")][1] += len(ahead)
                if pid in rows_ and pid in history:
                    row["proj"] = {w: base.xfp if w == BASE else project_skater(data["priors"][w][pid], past).xfp
                                   for w in WEIGHTS}
                    blended.append(row)
                elif pid in newcomer:
                    row["proj"] = {m: project_skater(p, past).xfp for m, p in newcomer[pid].items()}
                    new.append(row)
            week.append(row)
        ranked = sorted((r for r in week if r["active"]), key=lambda r: -r["x"])
        band = {r["pid"] for r in ranked[BAND[0] - 1:BAND[1]]}
        for r in week:
            r["band"] = r["pid"] in band
    return blended, new, env


# ---------------------------------------------------------------- 2: PP rates

def pp_rates(data: dict) -> None:
    by_player, history, newcomer = data["by_player"], data["history"], data["newcomer"]
    print("\nPP points per 60 PP minutes this season (skaters with 30+ PP minutes), pooled")
    print(f"  {'':28}{'players':>8}{'PP min':>9}{'PP pts':>8}{'per 60':>8}")
    for group in ("F", "D"):
        for label, keep in (("veterans", lambda p: p in history), ("newcomers, DFO row", lambda p: p in newcomer),
                            ("newcomers, no DFO row", lambda p: p not in history and p not in newcomer)):
            pts = sec = n = 0
            for pid, gs in by_player.items():
                if group_of(gs[0].position) != group or not keep(pid):
                    continue
                s = sum(g.pp_toi for g in gs)
                if s < MIN_PP_SECONDS:
                    continue
                n += 1
                sec += s
                pts += sum(g.stats.get(x, 0.0) for g in gs for x in PP_STATS)
            if n:
                print(f"  {group} {label:26}{n:8d}{sec / 60:9.0f}{pts:8.0f}{pts / sec * 3600:8.2f}")
        rate = sum(data["fallback"][group].per_toi[s] for s in PP_STATS) * 3600
        print(f"  {group} the implied PP time's rate (the position's 3-season average): {rate:.2f}")
    print("\nNewcomers with a DFO row, per game, weighted by games (projected = the live prior, no games)")
    print(f"  {'':10}{'players':>8}{'PP min proj':>12}{'actual':>8}{'PP pts proj':>12}{'actual':>8}"
          f"{'no implied':>11}")
    for group in ("F", "D"):
        acc = [0.0] * 7
        for pid, priors in newcomer.items():
            gs = by_player.get(pid, [])
            if not gs or group_of(gs[0].position) != group:
                continue
            n = len(gs)
            live, plain = project_skater(priors["dfo whole"], []), project_skater(priors["dfo, no implied pp"], [])
            acc[0] += 1
            acc[1] += n
            acc[2] += n * live.pp_toi / 60
            acc[3] += sum(g.pp_toi for g in gs) / 60
            acc[4] += n * sum(live.per_game[s] for s in PP_STATS)
            acc[5] += sum(g.stats.get(s, 0.0) for g in gs for s in PP_STATS)
            acc[6] += n * sum(plain.per_game[s] for s in PP_STATS)
        if acc[1]:
            plain_pp = acc[6] / acc[1]
            print(f"  {group:10}{acc[0]:8.0f}{acc[2] / acc[1]:12.2f}{acc[3] / acc[1]:8.2f}"
                  f"{acc[4] / acc[1]:12.3f}{acc[5] / acc[1]:8.3f}{plain_pp:11.3f}")


# ---------------------------------------------------------------- 3: durability

def bot_expects(projected_share: float) -> float:
    """The share of his team's games the bot's long run counts on (healthy, no news):
    HEALTHY_SHARE x durability = min(GP / 82, HEALTHY_SHARE)."""
    return HEALTHY_SHARE * min(projected_share / HEALTHY_SHARE, 1.0)


def durability(data: dict) -> None:
    pairs, sub = [], defaultdict(list)
    unmatched = 0
    for pid, row in data["rows"].items():
        team = data["nickname"].get(row["team"].lower())
        gs = data["by_player"].get(pid, [])
        played, team_games = played_share(gs, data["team_dates"], team)
        if not team_games:
            unmatched += 1
            continue
        x, y = row["gp"] / GAMES_PER_SEASON, played / team_games
        pairs.append((x, y))
        sub["history" if pid in data["history"] else "newcomers"].append((x, y))
        if played:
            sub["played 1+"].append((x, y))
        if played >= MIN_GP_SEASON:
            sub[f"played {MIN_GP_SEASON}+ (selected)"].append((x, y))
    print(f"\nDurability: DFO GP / {GAMES_PER_SEASON} vs share of his teams' games played, every DFO skater row "
          f"({len(pairs)}; {unmatched} without a team)")
    print(f"  {'projected':12}{'n':>5}{'projected':>11}{'bot':>7}{'played':>9}{'(SE)':>8}{'played 0':>10}")
    for lo, hi, n, mx, my, se, zero in durability_bins(pairs):
        bot = sum(bot_expects(x) for x, _ in pairs if lo <= x < hi) / n
        print(f"  {lo:.2f}-{min(hi, 1.0):.2f}  {n:5d}{mx:11.3f}{bot:7.3f}{my:9.3f}{se:8.3f}{zero:10d}")
    print(f"  {'subset':28}{'n':>5}{'projected':>11}{'bot':>7}{'played':>9}{'- bot (SE)':>16}{'slope (SE)':>14}")
    for name, ps in [("all", pairs), *sorted(sub.items())]:
        if len(ps) < 3:
            continue
        b, se, _ = calibration(ps)
        gaps = [y - bot_expects(x) for x, y in ps]
        g = sum(gaps) / len(gaps)
        gse = math.sqrt(sum((v - g) ** 2 for v in gaps) / (len(gaps) - 1) / len(gaps))
        mx, my = sum(x for x, _ in ps) / len(ps), sum(y for _, y in ps) / len(ps)
        bot = sum(bot_expects(x) for x, _ in ps) / len(ps)
        print(f"  {name:28}{len(ps):5d}{mx:11.3f}{bot:7.3f}{my:9.3f}{g:+9.3f} ({gse:.3f}){b:7.2f} ({se:.2f})")
    print(f"  (bot: durability min(GP / (82 x {HEALTHY_SHARE}), 1) x {HEALTHY_SHARE} healthy = min(GP / 82, "
          f"{HEALTHY_SHARE}), the long run's share of games)")


# ---------------------------------------------------------------- 4: environment

def environment(data: dict, inseason_env: dict) -> None:
    pre = defaultdict(lambda: [0.0, 0.0])
    toi = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for pid, gs in data["by_player"].items():
        proj = project_skater(prior_of(data, pid, gs[0].position), [])
        for g in gs:
            for key in (g.date.month, "all"):
                for s in SKATER_STATS:
                    pre[(key, s)][0] += proj.per_game[s]
                    pre[(key, s)][1] += g.stats.get(s, 0.0)
                t = toi[key]
                t[0] += proj.toi
                t[1] += g.toi
                t[2] += proj.pp_toi
                t[3] += g.pp_toi
    ins = defaultdict(lambda: [0.0, 0.0])
    for (m, s), (p, a) in inseason_env.items():
        for key in (m, "all"):
            ins[(key, s)][0] += p
            ins[(key, s)][1] += a
    counts = {id(pre): sum(len(g) for g in data["by_player"].values()), id(ins): ins[("all", "_games")][1]}
    months = sorted({k for k, _ in pre if k != "all"}, key=lambda m: (m < 7, m)) + ["all"]
    imonths = sorted({k for k, _ in ins if k != "all"}, key=lambda m: (m < 7, m)) + ["all"]
    label = lambda m: MONTHS[m - 1] if m != "all" else "all"  # noqa: E731
    for title, acc, ms in (("Preseason prior (0.5), every skater-game, by month of the game", pre, months),
                           ("In-season projection a week ahead (0.5), every skater, by month of the Monday",
                            ins, imonths)):
        print(f"\n{title}: actual / predicted per stat (pts/game effect of the miss, all)")
        print(f"  {'stat':6}{'weight':>7}" + "".join(f"{label(m):>8}" for m in ms) + f"{'pts/g':>8}")
        games = counts[id(acc)]
        for s in (*SKATER_STATS, "fpts"):
            cells = []
            for m in ms:
                if s == "fpts":
                    p = sum(SKATER_WEIGHTS[x] * acc[(m, x)][0] for x in SKATER_STATS)
                    a = sum(SKATER_WEIGHTS[x] * acc[(m, x)][1] for x in SKATER_STATS)
                else:
                    p, a = acc[(m, s)]
                cells.append(f"{a / p:8.3f}" if p else f"{'':>8}")
            if s == "fpts":
                effect = ""
            else:
                p, a = acc[("all", s)]
                effect = f"{SKATER_WEIGHTS[s] * (a - p) / games:+8.3f}" if games else ""
            w = f"{SKATER_WEIGHTS[s]:7g}" if s != "fpts" else f"{'':7}"
            print(f"  {s:6}{w}" + "".join(cells) + effect)
    print("\n  TOI (min/game)  " + "  ".join(
        f"{label(m)} {toi[m][1] / toi[m][0]:.3f}" for m in months) + "  (actual / preseason prior)")
    print("  PP TOI          " + "  ".join(
        f"{label(m)} {toi[m][3] / toi[m][2]:.3f}" for m in months))


# ---------------------------------------------------------------- main

def main_() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--asof", type=dt.date.fromisoformat, default=dt.date.today(),
                        help="score the games before this date (default today)")
    parser.add_argument("--archive", help="the private data repo (dfo_projections/<year>/ inside)")
    parser.add_argument("--projections", help="a DFO snapshot file (clients.dfo_projections.parse output)")
    args = parser.parse_args()
    season = current_season_id(args.asof)
    if args.projections:
        path = Path(args.projections)
    else:
        dirs = [Path(args.archive) / "dfo_projections", Path(args.archive)] if args.archive else list(SNAPSHOTS)
        path = preseason_file(dirs, season // 10_000)
    data = load(args.asof, path)
    print(f"DFO projections '{data['snapshot']['updated']}' ({path.name}), season {season}, games before "
          f"{args.asof}: {sum(len(g) for g in data['by_player'].values())} skater-games")
    rows, history = data["rows"], data["history"]
    both = [p for p in rows if p in history]
    print(f"DFO skater rows matched: {len(rows)}; with NHL history {len(both)}, newcomers {len(data['newcomer'])}")

    print("\n=== 1. The blend weight (PROJECTION_WEIGHT; base 0.5). Skaters with history and a DFO row ===")
    models = WEIGHTS
    labels = {w: f"weight {w:g}" for w in WEIGHTS}
    season_rows = season_records(data, both, lambda p: {w: data["priors"][w][p] for w in WEIGHTS})
    print_scores(f"Season so far, preseason prior vs points a game ({MIN_GP_SEASON}+ GP)", season_rows, models, BASE,
                 labels)
    band = season_band(data)
    print_scores(f"  the band (ranks {BAND[0]}-{BAND[1]} by the 0.5 prior)",
                 [r for r in season_rows if r["pid"] in band], models, BASE, labels)
    print_scores(f"  thin history (<{THIN_HISTORY} NHL games in the 3 seasons before)",
                 [r for r in season_rows if r["pid"] in data["thin"]], models, BASE, labels)
    windows = {}
    for name, days in WINDOWS.items():
        windows[name] = inseason_records(data, args.asof, days)
        blended = windows[name][0]
        cuts = sorted({r["cut"] for r in blended})
        span = f"{len(cuts)} cutoffs {cuts[0]} .. {cuts[-1]}" if cuts else "no cutoffs"
        print_scores(f"In season, {name} ({span})", blended, models, BASE, labels)
        print_scores(f"  the band (ranks {BAND[0]}-{BAND[1]} that cutoff)", [r for r in blended if r["band"]],
                     models, BASE, labels)
        early = [r for r in blended if r["cut"] < cuts[0] + dt.timedelta(days=28)] if cuts else []
        print_scores("  the first 4 weeks' cutoffs", early, models, BASE, labels)
        print_scores(f"  thin history (<{THIN_HISTORY} NHL games)", [r for r in blended if r["pid"] in data["thin"]],
                     models, BASE, labels)

    print("\n=== 2. Newcomers (no NHL game in the 3 seasons before; a DFO row). Base: DFO whole ===")
    new_season = season_records(data, list(data["newcomer"]), lambda p: data["newcomer"][p])
    print_scores(f"Season so far ({MIN_GP_SEASON}+ GP)", new_season, NEWCOMER_MODELS, "dfo whole")
    for name in WINDOWS:
        print_scores(f"In season, {name}", windows[name][1], NEWCOMER_MODELS, "dfo whole")
    pp_rates(data)

    print("\n=== 3. Durability ===")
    durability(data)

    print("\n=== 4. League environment ===")
    environment(data, windows["next week"][2])


if __name__ == "__main__":
    main_()
