"""When do injured players come back after the date their news states?

`availability.news_back` reads DailyFaceoff's injury news ("out about a week",
"four more weeks") as the first day he could be back (`injury_news.out_until`).
Until 2026-12-06 it gave 0% before that day and the return curve of a 3-5 game
absence from it (19% the first 2 days, 29% days 3-6, 41% days 7-13, ...), a
judgment call; this check showed it too slow, and the rule is now fit here
(`availability.NEWS_EARLY`, the 1-2 game curve from a date still ahead). The same
timeline sets how many of an injured goalie's starts go to his teammates
(`availability.absences`), so it decides a backup's value (Wedgewood while
Blackwood is out, 2026-12-06). "previous" below is the old rule, kept to compare.

Here: every injured player (DFO status IR or out) whose archived news states a
timeline (DFO archive, `bot/dfo_archive.py`, news from 2026-10-13), and each of
his team's games from the day the bot first read that news to 42 days after it
last did: did he play? By days from the stated date, against the model's odds.
Each (player, stated date, game) counts once: the model's odds depend only on
the game's distance from the stated date, so the archive's daily repeats add
nothing. "Fresh" news states a date still ahead when the bot first read it;
"stale" news a date already past (a player still out after his timeline, or
last season's news left on the page).

    python -m scripts.check_news_return                         # archive/ or ../FantasyNHLAssistantGM-data
    python -m scripts.check_news_return --archive PATH --season 20262027

Needs the NHL API (players' game logs, teams' schedules), cached 6 hours.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from clients.cache import HOUR, cached_json, get
from clients.dfo_lines import LineInfo
from clients.injury_news import SEASON, out_until
from engine import availability

API = "https://api-web.nhle.com/v1"
HORIZON_DAYS = 42  # as far ahead as a plan reads the curve (weeks +1, +2, then the long run fades)
ARCHIVES = (Path("archive"), Path("../FantasyNHLAssistantGM-data"), Path("../fantasynhlassistantgm-data"))
# Days from the stated date (1 = the stated day itself), as news_back counts them.
BUCKETS = ((None, -7), (-6, 0)) + availability.RETURN_BUCKETS + ((42, None),)


@dataclass(frozen=True)
class Forecast:
    """One player's news-stated return date, as the bot read it."""
    player_id: int
    name: str
    team: str
    goalie: bool
    until: dt.date  # the first day he could be back, by the news
    first_seen: dt.date
    last_seen: dt.date

    @property
    def fresh(self) -> bool:
        return self.until > self.first_seen


@dataclass(frozen=True)
class Row:
    forecast: Forecast
    date: dt.date  # a team game
    played: bool
    started: bool  # goalies

    @property
    def days(self) -> int:
        """Days from the stated date, the stated day being 1 (news_back)."""
        return (self.date - self.forecast.until).days + 1

    @property
    def model(self) -> float:
        info = LineInfo(injury="ir", out_until=self.forecast.until)
        ahead = (self.date - self.forecast.first_seen).days
        return availability.news_back(info, self.forecast.first_seen, ahead)


def bucket_of(days: int) -> tuple[int | None, int | None]:
    return next(b for b in BUCKETS if (b[0] is None or days >= b[0]) and (b[1] is None or days <= b[1]))


def bucket_label(b: tuple[int | None, int | None]) -> str:
    low, high = b
    if low is None:
        return f"{-high}+ d early"
    if high is None:
        return f"{low}+ d after"
    if high <= 0:
        return f"0-{-low} d early"
    return f"day {low}-{high}"


def find_archive(given: str | None) -> Path:
    for path in ([Path(given)] if given else ARCHIVES):
        if (path / "dfo_lines").is_dir():
            return path
    raise SystemExit("No DFO archive: clone nybnic/FantasyNHLAssistantGM-data and pass --archive")


def archive_rows(root: Path) -> list[dict]:
    rows = []
    for path in sorted((root / "dfo_lines").glob("*/*.csv")):
        with path.open(encoding="utf-8") as f:
            rows.extend(csv.DictReader(f))
    return rows


def forecasts(rows: list[dict], goalies: set[int] = frozenset()) -> list[Forecast]:
    """Every (player, stated date) the bot would have read: injured by DFO's
    status (IR, or out: availability._injured), news with a timeline short of
    the season, an NHL id. `goalies`: the ids that are goalies (DFO lists the
    injured in its injury section, whatever their position)."""
    seen: dict[tuple[int, dt.date], dict] = {}
    for r in rows:
        if not r.get("id") or not r.get("news") or not r.get("news_at"):
            continue
        info = LineInfo(groups={r["group"]}, injury=r["injury"] or None)
        if not availability._injured(info):
            continue
        until = out_until(r["news"], dt.date.fromisoformat(r["news_at"][:10]))
        if until is None or until == SEASON:
            continue
        date = dt.date.fromisoformat(r["date"])
        key = (int(r["id"]), until)
        entry = seen.setdefault(key, {"name": r["name"], "team": r["team"], "first": date, "last": date})
        if date >= entry["last"]:
            entry["team"] = r["team"]
        entry["first"], entry["last"] = min(entry["first"], date), max(entry["last"], date)
    return [Forecast(pid, e["name"], e["team"], pid in goalies, until, e["first"], e["last"])
            for (pid, until), e in sorted(seen.items(), key=lambda kv: (kv[1]["first"], kv[0][0]))]


def score(fcs: list[Forecast], team_games: dict[str, list[dt.date]],
          played: dict[int, dict[dt.date, bool]], through: dt.date) -> list[Row]:
    """Each forecast's team games after the bot first read it, to HORIZON_DAYS
    after it last did (and through the last finished night). `played`: player
    -> {date: started}."""
    out = []
    for fc in fcs:
        end = min(fc.last_seen + dt.timedelta(days=HORIZON_DAYS), through)
        mine = played.get(fc.player_id, {})
        for d in team_games.get(fc.team, []):
            if fc.first_seen < d <= end:
                out.append(Row(fc, d, d in mine, bool(mine.get(d))))
    return out


def rate_and_se(rows: list[Row], value) -> tuple[float, float]:
    """The share of rows with value(row) true, and its SE clustered by player
    (one player's games aren't independent)."""
    n = len(rows)
    if not n:
        return float("nan"), float("nan")
    rate = sum(value(r) for r in rows) / n
    by_player: dict[int, float] = defaultdict(float)
    for r in rows:
        by_player[r.forecast.player_id] += value(r) - rate
    return rate, math.sqrt(sum(v * v for v in by_player.values())) / n


def previous_rule(row: Row) -> float:
    """The rule until 2026-12-06: 0 before the stated date, then the return
    curve of a 3-5 game absence."""
    if row.days < 1:
        return 0.0
    return availability.ahead(availability.return_curve(availability.IR_MIN_MISSED), row.days, 0.0)


CANDIDATES = (("live", lambda r: r.model), ("previous (3-5 game curve)", previous_rule))


def table(rows: list[Row], title: str) -> list[str]:
    lines = [title, f"{'days from the stated date':26}{'played':>8}{'(SE)':>8}{'live':>7}{'previous':>10}"
                    f"{'games':>7}{'players':>8}"]
    groups: dict[tuple, list[Row]] = defaultdict(list)
    for r in rows:
        groups[bucket_of(r.days)].append(r)
    for b in BUCKETS:
        cell = groups.get(b, [])
        if not cell:
            continue
        rate, se = rate_and_se(cell, lambda r: r.played)
        live = sum(r.model for r in cell) / len(cell)
        short = sum(previous_rule(r) for r in cell) / len(cell)
        players = len({r.forecast.player_id for r in cell})
        lines.append(f"{bucket_label(b):26}{rate:8.2f}{f'({se:.2f})':>8}{live:7.2f}{short:10.2f}"
                     f"{len(cell):7}{players:8}")
    return lines


def brier(rows: list[Row]) -> list[str]:
    """Each candidate's Brier score from 7 days before the stated date, and its
    difference from the live rule with an SE clustered by player (lower is better)."""
    after = [r for r in rows if r.days >= -6]
    if not after:
        return []
    n = len(after)
    live = [(r.model - r.played) ** 2 for r in after]
    lines = [f"Brier from 7 days before the stated date ({n} games, {len({r.forecast.player_id for r in after})} players):"]
    for name, odds in CANDIDATES:
        scores = [(odds(r) - r.played) ** 2 for r in after]
        diffs = [a - b for a, b in zip(scores, live)]
        mean = sum(diffs) / n
        by_player: dict[int, float] = defaultdict(float)
        for r, d in zip(after, diffs):
            by_player[r.forecast.player_id] += d - mean
        se = math.sqrt(sum(v * v for v in by_player.values())) / n
        lines.append(f"  {name:24}{sum(scores) / n:7.3f}   vs live {mean:+.4f} ({se:.4f})")
    return lines


def first_games_back(rows: list[Row], through: dt.date) -> list[str]:
    """Per fresh forecast whose stated date is 13+ days before `through` (so a
    late return would show as well as an early one): the first game he played,
    in days from the stated date."""
    by_fc: dict[Forecast, list[Row]] = defaultdict(list)
    for r in rows:
        if r.forecast.fresh and r.forecast.until + dt.timedelta(days=13) <= through:
            by_fc[r.forecast].append(r)
    firsts = [min((r.days for r in rs if r.played), default=None) for rs in by_fc.values()]
    total = len(firsts)
    if not total:
        return []
    share = lambda low, high: sum(d is not None and low <= d <= high for d in firsts) / total
    return [f"\nFresh news, first game back ({total} cases, the stated date 13+ days ago): "
            f"in the 6 days before the stated day {share(-6, 0):.0%} (earlier {share(-999, -7):.0%}), "
            f"days 1-2 {share(1, 2):.0%}, 3-6 {share(3, 6):.0%}, 7-13 {share(7, 13):.0%}, "
            f"later {share(14, 999):.0%}, not yet {sum(d is None for d in firsts) / total:.0%}"]


def calibration(rows: list[Row]) -> list[str]:
    """Played against predicted, pooled, before and from the stated day."""
    lines = []
    for label, part in (("in the 6 days before the stated day", [r for r in rows if -6 <= r.days <= 0]),
                        ("from the stated day on", [r for r in rows if r.days >= 1])):
        if not part:
            continue
        rate, se = rate_and_se(part, lambda r: r.played)
        pred = sum(r.model for r in part) / len(part)
        short = sum(previous_rule(r) for r in part) / len(part)
        lines.append(f"Pooled {label}: played {rate:.2f} ({se:.2f}), live {pred:.2f}, previous {short:.2f}"
                     f" ({len(part)} games)")
    return lines


def _season_days(season: int) -> tuple[dt.date, dt.date]:
    return dt.date(season // 10_000, 9, 1), dt.date(season // 10_000 + 1, 7, 1)


def team_schedule(team: str, season: int) -> list[dt.date]:
    """Dates of the team's finished regular-season games."""
    data = cached_json(f"news_return_schedule_{team}_{season}", 6 * HOUR,
                       lambda: get(f"{API}/club-schedule-season/{team}/{season}").json())
    return sorted(dt.date.fromisoformat(g["gameDate"]) for g in data.get("games", [])
                  if g.get("gameType") == 2 and g.get("gameState") in ("FINAL", "OFF"))


def player_games(player_id: int, season: int) -> dict[dt.date, bool]:
    """{date: started} for his regular-season games."""
    data = cached_json(f"news_return_gamelog_{player_id}_{season}", 6 * HOUR,
                       lambda: get(f"{API}/player/{player_id}/game-log/{season}/2").json())
    return {dt.date.fromisoformat(g["gameDate"]): bool(g.get("gamesStarted")) for g in data.get("gameLog", [])}


def is_goalie(player_id: int) -> bool:
    data = cached_json(f"news_return_position_{player_id}", None,
                       lambda: {"position": get(f"{API}/player/{player_id}/landing").json().get("position")})
    return data.get("position") == "G"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive")
    parser.add_argument("--season", type=int, default=20262027)
    args = parser.parse_args()
    root = find_archive(args.archive)
    rows_ = archive_rows(root)
    ids = sorted({fc.player_id for fc in forecasts(rows_)})
    fcs = forecasts(rows_, {pid for pid in ids if is_goalie(pid)})
    first, last = _season_days(args.season)
    fcs = [fc for fc in fcs if first <= fc.first_seen < last]
    teams = sorted({fc.team for fc in fcs})
    team_games = {t: team_schedule(t, args.season) for t in teams}
    through = max((d for ds in team_games.values() for d in ds), default=first)
    played = {pid: player_games(pid, args.season) for pid in sorted({fc.player_id for fc in fcs})}
    rows = score(fcs, team_games, played, through)
    fresh = [r for r in rows if r.forecast.fresh]
    stale = [r for r in rows if not r.forecast.fresh]
    print(f"{len(fcs)} stated dates ({sum(fc.fresh for fc in fcs)} fresh), "
          f"{len({fc.player_id for fc in fcs})} players, team games through {through}\n")
    for lines in (table(fresh, "Fresh news (the stated date still ahead when first read): P(plays)"),
                  calibration(fresh),
                  brier(fresh),
                  first_games_back(rows, through),
                  table(stale, "\nStale news (the stated date already past when first read): P(plays)"),
                  brier(stale),
                  table([r for r in rows if r.forecast.goalie],
                        "\nGoalies, fresh and stale (played = appeared; few cases)")):
        if lines:
            print("\n".join(lines))
    goalie_rows = [r for r in rows if r.forecast.goalie]
    for fc in sorted({r.forecast for r in goalie_rows}, key=lambda fc: fc.first_seen):
        games = [r for r in goalie_rows if r.forecast == fc]
        marks = " ".join(f"{r.days:+d}{'S' if r.started else 'p' if r.played else '-'}" for r in games)
        print(f"  {fc.name} ({fc.team}), stated {fc.until}, read {fc.first_seen}: {marks}")


if __name__ == "__main__":
    main()
