"""Do DailyFaceoff's line and power-play promotions predict points beyond the projection?

The open question in model/CLAUDE.md: after a role jump the model under-projects by
~0.25-0.3 pts a game next week, but box-score ice time is too noisy to act on faster.
DFO's line charts (archived daily since 2026-10-03, the private data repo's `dfo_lines/`)
are the cleaner signal. Roadmap item 6, "the DFO promotion test".

Every Monday from Oct 13 (the archive's first full week before it) whose next `--days` are
played: every skater who plays in them, projected as the bot does (`season_skater_priors`:
history aged and blended with DFO's preseason set, then this season's games before the
Monday). His DFO role that Monday (the latest chart on or before it) against a week before:
- line up / down: his forward line (f1-f4) or D pair (d1-d3) moved; "to the top": now f1 or d1
- PP1 up / down: onto PP1 from PP2 or none, or off it
- levels: on PP1, top line or pair, PP2, no PP (no change needed)
For each, the miss (actual - projected, a game, weighted by games) of the flagged rows against
everyone else's, SE clustered by player; on every skater and the add/drop band (ranks 120-450
by projection that Monday among those who play). Then the decision test: a shift for the
flag, fit on one half of the Mondays and scored on the other (both ways), MAE and pairwise
against the model, paired by player. A promotion earns a term only if it gains in both halves.

    python -m scripts.check_promotion --archive ../FantasyNHLAssistantGM-data
    python -m scripts.check_promotion --archive ../FantasyNHLAssistantGM-data --days 14 --asof 2026-12-20

Reads DFO data from the private archive (third-party: nothing of it is written here) and the
NHL stats (cached; the game center when the stats API is down: clients/nhl_gamecenter).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from clients import dfo_projections, nhl_client, nhl_stats
from model.context import current_season_id, skater_ages
from model.projections import project_skater, season_skater_priors
from scripts.backtest import paired_mae, paired_pairwise, role_jump, skater_fp

FIRST_MONDAY = dt.date(2026, 10, 13)
BAND = (120, 450)
LINE_RANK = {"f1": 1, "f2": 2, "f3": 3, "f4": 4, "d1": 1, "d2": 2, "d3": 3}
FLAGS = ("to the top", "line up", "line down", "PP1 up", "PP1 down", "on PP1", "top line", "PP2", "no PP")
CHANGES = ("to the top", "line up", "line down", "PP1 up", "PP1 down")


@dataclass(frozen=True)
class Role:
    line: str | None  # f1-f4, d1-d3
    pp: str | None  # pp1, pp2


def load_lines(archive: Path, year: int) -> dict[dt.date, dict[int, Role]]:
    """Date -> NHL id -> his DFO role (healthy players with an id only)."""
    out = {}
    for path in sorted((archive / "dfo_lines" / str(year)).glob("*.csv")) + sorted(
            (archive / "dfo_lines" / str(year + 1)).glob("*.csv")):
        day = dt.date.fromisoformat(path.stem)
        line, pp = {}, {}
        with path.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if not r["id"] or r.get("injury"):
                    continue
                pid = int(r["id"])
                if r["group"] in LINE_RANK:
                    line[pid] = r["group"]
                elif r["group"] in ("pp1", "pp2"):
                    pp.setdefault(pid, r["group"])
        out[day] = {pid: Role(line.get(pid), pp.get(pid)) for pid in set(line) | set(pp)}
    return out


def role_on(lines: dict[dt.date, dict[int, Role]], day: dt.date) -> dict[int, Role]:
    dates = [d for d in lines if d <= day]
    return lines[max(dates)] if dates else {}


def flags(now: Role | None, before: Role | None) -> set[str]:
    out = set()
    if now is None:
        return out
    if now.pp == "pp1":
        out.add("on PP1")
    elif now.pp == "pp2":
        out.add("PP2")
    else:
        out.add("no PP")
    if now.line in ("f1", "d1"):
        out.add("top line")
    if before is None:
        return out
    if now.line and before.line and now.line[0] == before.line[0]:
        if LINE_RANK[now.line] < LINE_RANK[before.line]:
            out.add("line up")
            if now.line in ("f1", "d1"):
                out.add("to the top")
        elif LINE_RANK[now.line] > LINE_RANK[before.line]:
            out.add("line down")
    if now.pp == "pp1" and before.pp != "pp1":
        out.add("PP1 up")
    if before.pp == "pp1" and now.pp != "pp1":
        out.add("PP1 down")
    return out


def mondays(first: dt.date, last_game: dt.date, days: int) -> list[dt.date]:
    out, day = [], first
    while day + dt.timedelta(days=days - 1) <= last_game:
        out.append(day)
        day += dt.timedelta(days=7)
    return out


def _snapshot(asof: dt.date) -> Path:
    from scripts.check_preseason import SNAPSHOTS, preseason_file
    return preseason_file([Path(p) for p in SNAPSHOTS], current_season_id(asof) // 10_000)


def records(archive: Path, asof: dt.date, days: int) -> list[dict]:
    season = current_season_id(asof)
    past_ids = [season - 10_001 * i for i in (1, 2, 3)]
    past = []
    for s in past_ids:
        try:
            past.append(nhl_stats.skater_games(s))
        except Exception:  # noqa: BLE001 - a season the cache lacks and no source serves
            print(f"(season {s} unavailable: priors from {len(past)} seasons)")
            break
    registry = nhl_client.current_rosters() + [
        {"id": g.player_id, "name": g.name, "team": g.team, "position": g.position} for g in past[0]]
    snapshot = json.loads(_snapshot(asof).read_text(encoding="utf-8"))
    rows = {pid: r for pid, r in dfo_projections.match_to_nhl_ids(snapshot["skaters"], registry).items()
            if r["position"] != "G"}
    try:
        ages = skater_ages(registry, past_ids[:len(past)], season)
    except Exception:  # noqa: BLE001 - the stats API's bios: the rosters' birth dates alone
        ages = skater_ages(registry, [], season)
    priors, fallback = season_skater_priors(past, rows, ages=ages)
    by_player = defaultdict(list)
    for g in nhl_stats.skater_games(season, today=asof):
        if g.date < asof:
            by_player[g.player_id].append(g)
    last_game = max(g.date for gs in by_player.values() for g in gs)
    lines = load_lines(archive, season // 10_000)
    out = []
    for monday in mondays(FIRST_MONDAY, last_game, days):
        end = monday + dt.timedelta(days=days)
        now, before = role_on(lines, monday), role_on(lines, monday - dt.timedelta(days=7))
        week = []
        for pid, gs in by_player.items():
            upcoming = [g for g in gs if monday <= g.date < end]
            if not upcoming:
                continue
            past_games = [g for g in gs if g.date < monday]
            group = "D" if gs[0].position == "D" else "F"
            prior = priors.get(pid) or fallback[group]
            week.append({"pid": pid, "monday": monday, "group": group,
                         "win": {"w": (len(upcoming), sum(skater_fp(g) for g in upcoming) / len(upcoming))},
                         "xfp": {"model": project_skater(prior, past_games).xfp},
                         "flags": flags(now.get(pid), before.get(pid)), "toi jump": role_jump(past_games)})
        ranked = sorted(week, key=lambda r: -r["xfp"]["model"])
        for i, r in enumerate(ranked, 1):
            r["band"] = BAND[0] <= i <= BAND[1]
        out += week
    return out


def miss_gap(rows: list[dict], flag: str) -> tuple[int, float, float, float]:
    """(flagged player-weeks, their mean miss, everyone else's, the gap's SE clustered by player)."""
    def miss(r):
        n, actual = r["win"]["w"]
        return n, actual - r["xfp"]["model"]
    sums = {True: [0.0, 0.0], False: [0.0, 0.0]}
    for r in rows:
        n, m = miss(r)
        sums[flag in r["flags"]][0] += n * m
        sums[flag in r["flags"]][1] += n
    if not sums[True][1] or not sums[False][1]:
        return 0, 0.0, 0.0, float("nan")
    m1, m0 = sums[True][0] / sums[True][1], sums[False][0] / sums[False][1]
    # The gap's SE: each player's residual contributions, clustered.
    contrib = defaultdict(float)
    for r in rows:
        n, m = miss(r)
        f = flag in r["flags"]
        contrib[r["pid"]] += n * ((m - m1) / sums[True][1] if f else -(m - m0) / sums[False][1])
    se = math.sqrt(sum(v * v for v in contrib.values()))
    return sum(1 for r in rows if flag in r["flags"]), m1, m0, se


def _shift(rows: list[dict], flag: str) -> float:
    _, m1, m0, _ = miss_gap(rows, flag)
    return m1 - m0


def report(rows: list[dict], days: int) -> None:
    mondays_ = sorted({r["monday"] for r in rows})
    print(f"\nDFO PROMOTIONS: next {days} days, {len(mondays_)} Mondays ({mondays_[0]} - {mondays_[-1]}), "
          f"{len(rows)} player-weeks, {sum(r['band'] for r in rows)} in the band")
    for pool_name, pool in (("every skater", rows), ("the band (ranks 120-450)", [r for r in rows if r["band"]])):
        print(f"\n  {pool_name}: miss a game (actual - projected), flagged vs the rest")
        for flag in FLAGS:
            n, m1, m0, se = miss_gap(pool, flag)
            if n:
                print(f"    {flag:<12} {n:>5}  {m1:+.3f} vs {m0:+.3f}: gap {m1 - m0:+.3f} ({se:.3f})")
        for flag in ("line up", "PP1 up"):
            sub = [r for r in pool if flag in r["flags"]]
            for jumped in (True, False):
                part = [r for r in sub if r["toi jump"] == jumped]
                if part:
                    w = sum(r["win"]["w"][0] for r in part)
                    m = sum(r["win"]["w"][0] * (r["win"]["w"][1] - r["xfp"]["model"]) for r in part) / w
                    print(f"      {flag}, box-score ice time {'jumped' if jumped else 'did not jump'} too: "
                          f"{len(part)} rows, miss {m:+.3f}")
    half = mondays_[len(mondays_) // 2]
    halves = {"first half": [r for r in rows if r["monday"] < half], "second half": [r for r in rows if r["monday"] >= half]}
    print(f"\n  A shift per flag, fit on one half of the Mondays, scored on the other (split at {half}):")
    for flag in CHANGES + ("on PP1",):
        cells = []
        for fit_name, check_name in (("first half", "second half"), ("second half", "first half")):
            c = _shift(halves[fit_name], flag)
            check = halves[check_name]
            for r in check:
                r["xfp"]["shift"] = r["xfp"]["model"] + (c if flag in r["flags"] else 0.0)
            base, d, se = paired_mae(check, "w", "shift", "model")
            pw = paired_pairwise(check, "w", ["shift"], "model")["shift"]
            band = [r for r in check if r["band"]]
            _, db, seb = paired_mae(band, "w", "shift", "model")
            cells.append(f"{check_name}: +{c:.2f}" if c >= 0 else f"{check_name}: {c:.2f}")
            cells[-1] += (f" MAE {d:+.4f} ({se:.4f}), band {db:+.4f} ({seb:.4f}), "
                          f"pairwise {100 * pw[1]:+.2f}pp ({100 * pw[2]:.2f})")
        print(f"    {flag:<12} " + " | ".join(cells))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, default=Path("../FantasyNHLAssistantGM-data"))
    parser.add_argument("--asof", type=dt.date.fromisoformat, default=dt.date.today())
    parser.add_argument("--days", type=int, nargs="+", default=[7, 28])
    args = parser.parse_args()
    for days in args.days:
        report(records(args.archive, args.asof, days), days)


if __name__ == "__main__":
    main()
