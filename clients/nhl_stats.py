"""Game-level player stats from the NHL stats REST API (api.nhle.com).

One record per player per game, carrying every stat the league scores:
  skater/summary     -> goals, assists, plusMinus, penaltyMinutes, ppGoals,
                        ppPoints, shGoals, shPoints, gameWinningGoals, shots
  skater/realtime    -> hits, blockedShots
  skater/faceoffwins -> totalFaceoffWins
  skater/timeonice   -> timeOnIce, ppTimeOnIce (seconds)
  goalie/summary     -> gamesStarted, wins, goalsAgainst, saves, shutouts,
                        shotsAgainst

Game-level queries (isGame=true) are capped at 10,000 rows, so a season is
fetched in date windows (20 days ~ 5,400 skater rows). Since 2026-11-20 the API
answers at most 100 rows a request whatever `limit` asks (`limit=-1` had
returned them all), so every query is paged by `start` and checked against
the `total` it reports.

Since 2026-12-18 it also refuses (400 "Unsupported request (REASON)") any query not
written the way nhl.com writes its own; `games_filter`, `season_filter` and `_sort`
are the only places that spell one. What it asks for (found 2026-12-22):
  - conditions in alphabetical order, `<=` before `>=`      (else CANONICAL_ORDER)
  - a range closed at both ends, a season too: `seasonId=X` (SEASON) is refused
  - the last date with its time, "2026-12-20 23:59:59"      (else GAME_DATE)
  - a `sort`, always (PARAM), in JSON without spaces        (else SORT)
If it changes again, `python -m scripts.probe_box` prints its answer with the reason.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import requests

from clients import cache, health, nhl_client, nhl_gamecenter
from clients.cache import DAY, HOUR, cached_json, get

STATS_URL = "https://api.nhle.com/stats/rest/en"
ROW_CAP = 10_000
WINDOW_DAYS = 20
# A window is re-fetched until this many days after it ends (late stat corrections).
SETTLE_DAYS = 2
# How long a fetch of a window still settling is kept: hourly while it holds
# yesterday (a plan run made after the last puck fetches a night whose games may
# not all be in yet: bot.common.nhl_date), else 6 hours.
FRESH_RECENT, FRESH_SETTLING = 1 * HOUR, 6 * HOUR
logger = logging.getLogger(__name__)


class PartialReport(RuntimeError):
    """A window fetched with fewer games than an earlier fetch of it had, or
    fewer rows than the total the API reports."""


# The most rows the API returns a request (2026-11-20 on; `limit` above it is
# ignored). A cached copy of exactly one page is what the silent truncation
# left behind (2026-11-20/21), so it's fetched again.
PAGE_ROWS = 100
PAGE_WORKERS = 6


def _sort(*properties: str) -> str:
    return json.dumps([{"property": p, "direction": "ASC"} for p in properties], separators=(",", ":"))


# An order with no ties, so pages don't overlap or skip rows: by playerId alone, 1,944
# rows came back as asked, 6 of them twice and 6 others never (2026-12-22).
GAME_SORT = _sort("playerId", "gameId")
PLAYER_SORT = _sort("playerId")


def games_filter(start: dt.date, end: dt.date) -> str:
    """The regular season's games from `start` to `end`, as the API wants it written."""
    return f'gameDate<="{end.isoformat()} 23:59:59" and gameDate>="{start.isoformat()}" and gameTypeId=2'


def season_filter(season_id: int) -> str:
    return f"gameTypeId=2 and seasonId<={season_id} and seasonId>={season_id}"


SKATER_REPORTS = ("skater/summary", "skater/realtime", "skater/faceoffwins", "skater/timeonice")

# Settled windows, kept in the private data repo too (`archive_settled`): the Actions
# cache was their only copy, and refetching three past seasons is ~7,000 requests, or
# impossible while the API refuses us. Only the columns read below.
ARCHIVE_DIR = Path("archive/nhl_stats")
_COMMON = ("playerId", "gameId", "gameDate")
ARCHIVE_COLUMNS = {
    "skater/summary": (*_COMMON, "skaterFullName", "positionCode", "teamAbbrev", "opponentTeamAbbrev", "goals",
                       "assists", "plusMinus", "penaltyMinutes", "ppGoals", "ppPoints", "shGoals", "shPoints",
                       "gameWinningGoals", "shots"),
    "skater/realtime": (*_COMMON, "hits", "blockedShots"),
    "skater/faceoffwins": (*_COMMON, "totalFaceoffWins"),
    "skater/timeonice": (*_COMMON, "timeOnIce", "ppTimeOnIce"),
    "goalie/summary": (*_COMMON, "goalieFullName", "teamAbbrev", "opponentTeamAbbrev", "gamesStarted", "homeRoad",
                       "wins", "goalsAgainst", "saves", "shutouts", "shotsAgainst"),
}


@dataclass
class SkaterGame:
    player_id: int
    name: str
    position: str  # C, L, R or D
    team: str
    opponent: str
    date: dt.date
    game_id: int
    stats: dict[str, float] = field(default_factory=dict)
    toi: float = 0.0  # seconds
    pp_toi: float = 0.0


@dataclass
class GoalieGame:
    player_id: int
    name: str
    team: str
    opponent: str
    date: dt.date
    game_id: int
    started: bool
    home: bool
    stats: dict[str, float] = field(default_factory=dict)
    shots_against: float = 0.0


def season_window(season_id: int) -> tuple[dt.date, dt.date]:
    """Calendar span that contains a regular season, e.g. 20252026."""
    first_year = season_id // 10_000
    return dt.date(first_year, 9, 25), dt.date(first_year + 1, 4, 30)


def _windows(start: dt.date, end: dt.date) -> list[tuple[dt.date, dt.date]]:
    windows = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + dt.timedelta(days=WINDOW_DAYS - 1), end)
        windows.append((cursor, window_end))
        cursor = window_end + dt.timedelta(days=1)
    return windows


def _all_rows(report: str, params: dict, sort: str) -> list[dict]:
    """Every row of a query, page by page. Raises if the pages don't add up to
    the total the API reports, so a short answer is never cached as complete
    (cached_json then keeps a recent copy, and the health check says so)."""
    def page(start: int) -> dict:
        return get(f"{STATS_URL}/{report}", {**params, "sort": sort, "start": start, "limit": PAGE_ROWS}).json()

    first = page(0)
    rows, total = list(first["data"]), first.get("total")
    if total is None:
        total = len(rows)
    if total > len(rows) > 0:  # step by what one request got, should the cap change again
        starts = range(len(rows), total, len(rows))
        with ThreadPoolExecutor(PAGE_WORKERS) as pool:
            for body in pool.map(page, starts):
                rows += body["data"]
    if len(rows) != total:
        raise PartialReport(f"{report}: {len(rows)} rows read, the API reports {total}")
    # The right count can still hold a row twice and miss another (pages of a loose sort).
    if (distinct := len({(r["playerId"], r.get("gameId")) for r in rows})) != total:
        raise PartialReport(f"{report}: {total - distinct} of {total} rows came twice, so as many are missing")
    return rows


def _why(exc: Exception) -> str:
    """The failure in a few words, with the API's own reason when it gave one."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return "incomplete answer" if isinstance(exc, PartialReport) else type(exc).__name__
    try:
        message = resp.json().get("message")
    except (ValueError, AttributeError):
        message = None
    return f"{resp.status_code} {message}" if message else str(resp.status_code)


def _report_rows(report: str, season_id: int, start: dt.date, end: dt.date, today: dt.date) -> list[dict]:
    def fetch() -> list[dict]:
        params = {"isAggregate": "false", "isGame": "true", "cayenneExp": games_filter(start, end)}
        rows = _all_rows(report, params, GAME_SORT)
        if len(rows) >= ROW_CAP:
            raise RuntimeError(f"{report} {start}..{end} hit the {ROW_CAP}-row cap; shrink WINDOW_DAYS")
        for copy_end, copy in earlier:
            if (n := _games_through(rows, copy_end)) < len(copy):
                raise PartialReport(f"{report} {start}..{end}: {n} games through {copy_end}, {len(copy)} before")
        return rows

    settled = end + dt.timedelta(days=SETTLE_DAYS) < today
    recent = end >= today - dt.timedelta(days=1)
    prefix = f"{report.replace('/', '_')}_{season_id}_{start.isoformat()}"
    name = f"nhl_stats/{prefix}_{end.isoformat()}"
    if settled:
        _restore(name, report)
    earlier = _earlier_copies(prefix, end)
    # A settled window is kept for good, but only a copy made once its last night was in:
    # one from before it (the API down since) would leave those games out all season.
    if settled and not _made_early(name, end):
        max_age = None
    else:
        max_age = FRESH_RECENT if recent else FRESH_SETTLING
    failure = None
    try:  # not an old copy as it is (stale_ok): the box scores since then are added below
        rows = cached_json(name, max_age, fetch, valid=_not_one_page, stale_ok=False)
    except (PartialReport, requests.RequestException) as exc:
        failure, rows = exc, None
    # The API answered with games missing (from the night of Nov 19-20: 100 rows of each
    # query, so no skater games after Nov 3 and some goalies' missing, 0 goalie games this
    # week and a false "goalie minimum at risk"): a window's games only ever grow, so the
    # fullest copy wins. Checked after the cache too: a short answer saved before this
    # check (or kept by cached_json's fallback) mustn't stand or become the bar.
    if rows is None or any(_games_through(rows, copy_end) < len(copy) for copy_end, copy in earlier):
        copy_end, rows = max(earlier, key=lambda c: len(c[1])) if earlier else (None, [])
        box_rows, missing = _from_gamecenter(report, start, min(end, today), copy_end, rows)
        rows = rows + box_rows
        if not rows and failure is not None:
            raise failure
        why = _why(failure) if failure is not None else "incomplete answer"
        source = f"the copy through {copy_end:%d %b}, box scores after" if copy_end else "box scores"
        logger.warning("NHL stats %s failed (%s); using %s%s", name, why, source,
                       f"; MISSING {missing}" if missing else "")
        # A dropped connection with a copy from yesterday or today and no game lost is routine.
        blip = (isinstance(failure, requests.RequestException) and cache.retryable(failure) and not missing
                and copy_end is not None and copy_end >= min(end, today) - dt.timedelta(days=1))
        if not blip:
            health.report(name, f"stats API failed ({why}), so games come from {source}"
                                + (f", but {missing} couldn't be read" if missing else ", none missing"))
    return rows


def _made_early(name: str, end: dt.date) -> bool:
    """Whether a window's cached copy was saved before its last night was surely in
    (a restored one is saved now, and only settled ones are archived)."""
    path = cache.CACHE_DIR / f"{name}.json"
    if not path.exists():
        return False
    saved = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).date()
    return saved < end + dt.timedelta(days=SETTLE_DAYS)


def _restore(name: str, report: str) -> None:
    """A settled window's archived copy into the cache, if the cache has lost it."""
    path, kept = cache.CACHE_DIR / f"{name}.json", ARCHIVE_DIR / f"{Path(name).name}.json.gz"
    if report not in ARCHIVE_COLUMNS or path.exists() or not kept.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.decompress(kept.read_bytes()))


def archive_settled(root: Path, today: dt.date) -> list[Path]:
    """Copy every settled window the cache holds that the archive lacks. Written once each,
    byte for byte the same from the same rows (no timestamp), so the repo doesn't churn."""
    copied = []
    for report, columns in ARCHIVE_COLUMNS.items():
        prefix = report.replace("/", "_")
        for path in sorted((cache.CACHE_DIR / "nhl_stats").glob(f"{prefix}_*_*_*.json")):
            season, start, end = path.stem[len(prefix) + 1:].split("_")
            window = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
            target = root / f"{path.stem}.json.gz"
            if (target.exists() or window not in _windows(*season_window(int(season)))
                    or window[1] + dt.timedelta(days=SETTLE_DAYS) >= today
                    or _made_early(f"nhl_stats/{path.stem}", window[1])):
                continue
            rows = json.loads(path.read_text(encoding="utf-8"))
            if not _not_one_page(rows):
                continue
            slim = json.dumps([{c: r.get(c) for c in columns} for r in rows], separators=(",", ":"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(gzip.compress(slim.encode("utf-8"), mtime=0))
            copied.append(target)
    return copied


def _from_gamecenter(report: str, start: dt.date, end: dt.date, copy_end: dt.date | None,
                     copy: list[dict]) -> tuple[list[dict], str]:
    """The window's games the copy lacks, rebuilt from the game center (`clients/nhl_gamecenter`):
    from the day before the copy's end (its last night may have been in progress), every final
    game it doesn't hold. With what the game center failed to give, in words ("" if nothing)."""
    first = max(start, copy_end - dt.timedelta(days=1)) if copy_end else start
    if report not in nhl_gamecenter.REPORTS:
        return [], f"{report} since {first:%d %b}"
    return nhl_gamecenter.report_rows(report, first, end, skip={r.get("gameId") for r in copy})


def _not_one_page(rows: list) -> bool:
    return len(rows) != PAGE_ROWS


def _earlier_copies(prefix: str, end: dt.date) -> list[tuple[dt.date, list[dict]]]:
    """Every cached fetch of the same window (same report and start) with an end up to
    `end`, as (its end, its rows): the window's end moves with today."""
    out = []
    for path in (cache.CACHE_DIR / "nhl_stats").glob(f"{prefix}_*.json"):
        try:
            copy_end = dt.date.fromisoformat(path.stem[len(prefix) + 1:])
            if copy_end <= end:
                out.append((copy_end, json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    return out


def _games_through(rows: list[dict], end: dt.date) -> int:
    return sum(1 for r in rows if r["gameDate"][:10] <= end.isoformat())


def skater_birth_dates(season_id: int) -> dict[int, dt.date]:
    """Birth date of every skater who played in a season (skater/bios)."""

    def fetch() -> list[dict]:
        params = {"isAggregate": "false", "isGame": "false", "cayenneExp": season_filter(season_id)}
        return [{"id": r["playerId"], "born": r["birthDate"]}
                for r in _all_rows("skater/bios", params, PLAYER_SORT) if r.get("birthDate")]

    try:
        rows = cached_json(f"nhl_stats/skater_bios_{season_id}", None, fetch, valid=_not_one_page)
    except (PartialReport, requests.RequestException):
        logger.warning("NHL stats skater/bios %s failed; birth dates from the teams' rosters", season_id)
        rows = _roster_birth_dates(season_id)
    return {r["id"]: dt.date.fromisoformat(r["born"]) for r in rows}


def _roster_birth_dates(season_id: int) -> list[dict]:
    """Birth dates from api-web's season rosters (every team, Arizona before Utah), for when the
    stats API's bios fail (2026-12-18 on). Kept a day for a season in progress, for good after."""

    def fetch() -> list[dict]:
        out = {}
        for team in sorted({*nhl_client.current_teams(), "ARI"}):
            try:
                roster = get(f"{nhl_client.BASE_URL}/roster/{team}/{season_id}").json()
            except requests.RequestException:
                continue  # no such team that season
            for group in ("forwards", "defensemen"):
                for p in roster.get(group, []):
                    if p.get("birthDate"):
                        out[p["id"]] = {"id": p["id"], "born": p["birthDate"]}
        return list(out.values())

    settled = season_window(season_id)[1] < dt.date.today()
    return cached_json(f"nhl_rosters/births_{season_id}", None if settled else DAY, fetch)


def _span(season_id: int, start: dt.date | None, end: dt.date | None, today: dt.date):
    season_start, season_end = season_window(season_id)
    start = max(start or season_start, season_start)
    end = min(end or season_end, season_end, today)
    return _windows(start, end) if start <= end else []


def skater_games(
    season_id: int,
    start: dt.date | None = None,
    end: dt.date | None = None,
    today: dt.date | None = None,
) -> list[SkaterGame]:
    today = today or dt.date.today()
    games: dict[tuple[int, int], SkaterGame] = {}
    unknown_pp: list[SkaterGame] = []
    for w_start, w_end in _span(season_id, start, end, today):
        rows = {r: _report_rows(r, season_id, w_start, w_end, today) for r in SKATER_REPORTS}
        for row in rows["skater/summary"]:
            key = (row["playerId"], row["gameId"])
            games[key] = SkaterGame(
                player_id=row["playerId"],
                name=row["skaterFullName"],
                position=row["positionCode"],
                team=row["teamAbbrev"],
                opponent=row["opponentTeamAbbrev"],
                date=dt.date.fromisoformat(row["gameDate"][:10]),
                game_id=row["gameId"],
                stats={
                    "g": row["goals"],
                    "a": row["assists"],
                    "pm": row["plusMinus"],
                    "pim": row["penaltyMinutes"],
                    "ppg": row["ppGoals"],
                    "ppa": row["ppPoints"] - row["ppGoals"],
                    "shg": row["shGoals"],
                    "sha": row["shPoints"] - row["shGoals"],
                    "gwg": row["gameWinningGoals"],
                    "sog": row["shots"],
                },
            )
        for row in rows["skater/realtime"]:
            game = games.get((row["playerId"], row["gameId"]))
            if game:
                game.stats["hit"] = row["hits"] or 0
                game.stats["blk"] = row["blockedShots"] or 0
        for row in rows["skater/faceoffwins"]:
            game = games.get((row["playerId"], row["gameId"]))
            if game:
                game.stats["fow"] = row["totalFaceoffWins"] or 0
        for row in rows["skater/timeonice"]:
            game = games.get((row["playerId"], row["gameId"]))
            if game:
                game.toi = row["timeOnIce"] or 0.0
                game.pp_toi = row["ppTimeOnIce"] or 0.0
                if row["ppTimeOnIce"] is None:
                    unknown_pp.append(game)
    _estimate_pp_toi(list(games.values()), unknown_pp)
    return sorted(games.values(), key=lambda g: (g.date, g.game_id, g.player_id))


def _estimate_pp_toi(games: list[SkaterGame], unknown: list[SkaterGame]) -> None:
    """Power-play time where it isn't known (a game rebuilt while the NHL's shift charts are
    empty): his usual share of his ice time in the other games loaded. Zero would read as
    losing his power-play spot."""
    if not unknown:
        return
    missing = {id(g) for g in unknown}
    toi: dict[int, float] = {}
    pp: dict[int, float] = {}
    for g in games:
        if id(g) not in missing:
            toi[g.player_id] = toi.get(g.player_id, 0.0) + g.toi
            pp[g.player_id] = pp.get(g.player_id, 0.0) + g.pp_toi
    for g in unknown:
        if toi.get(g.player_id):
            g.pp_toi = g.toi * pp[g.player_id] / toi[g.player_id]


def goalie_games(
    season_id: int,
    start: dt.date | None = None,
    end: dt.date | None = None,
    today: dt.date | None = None,
) -> list[GoalieGame]:
    today = today or dt.date.today()
    games = []
    for w_start, w_end in _span(season_id, start, end, today):
        for row in _report_rows("goalie/summary", season_id, w_start, w_end, today):
            games.append(
                GoalieGame(
                    player_id=row["playerId"],
                    name=row["goalieFullName"],
                    team=row["teamAbbrev"],
                    opponent=row["opponentTeamAbbrev"],
                    date=dt.date.fromisoformat(row["gameDate"][:10]),
                    game_id=row["gameId"],
                    started=bool(row["gamesStarted"]),
                    home=row["homeRoad"] == "H",
                    stats={
                        "gs": row["gamesStarted"],
                        "w": row["wins"],
                        "ga": row["goalsAgainst"],
                        "sv": row["saves"],
                        "so": row["shutouts"],
                    },
                    shots_against=row["shotsAgainst"] or 0.0,
                )
            )
    return sorted(games, key=lambda g: (g.date, g.game_id, g.player_id))
