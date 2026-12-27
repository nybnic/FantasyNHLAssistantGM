"""This season's game rows rebuilt from the NHL's game center (api-web.nhle.com), in
the shape of the stats REST API's rows (`clients/nhl_stats`), for when that API is
down: from Dec 18 2026 it answered every game query "Unsupported request (SEASON)".

Each final regular-season game, from three documents:
  boxscore      -> goals, assists, plusMinus, pim, sog, hits, blockedShots, toi;
                   goalies: starter, decision, goalsAgainst, saves, shotsAgainst
  play-by-play  -> full names and positions; power-play and shorthanded goals and
                   assists (the goal's skaters on ice, an extra attacker not counted);
                   game-winning goals (the winner's goal one past the loser's final
                   score, none in a shootout); faceoff wins
  shiftcharts   -> power-play time on ice: each shift's overlap with the stretches his
                   team had more skaters (from play-by-play's situation codes, each
                   stretch taking the code of the event that ends it). An approximation:
                   a penalty that expires in play is placed to the next event.
                   The charts are empty for some games (Nov 15 and Dec 10 2026, all of
                   them): then it's None, unknown, not zero.

Against the stats API's own rows for Dec 18-20 2026 (936 skater games, 56 goalie games):
every stat the league scores equal; power-play time 24 s off on average in half the games.
"""
from __future__ import annotations

import datetime as dt
import logging
from concurrent.futures import ThreadPoolExecutor

import requests

from clients.cache import DAY, HOUR, cached_json, get

WEB_URL = "https://api-web.nhle.com/v1"
SHIFTS_URL = "https://api.nhle.com/stats/rest/en/shiftcharts"
REGULAR_SEASON = 2
FINAL_STATES = ("OFF", "FINAL")
# A game's rows are kept for good once it's this many days old (stat corrections settle).
SETTLE_DAYS = 2
# A game without its shift chart is asked for again daily until this old, in case it comes.
CHART_DAYS = 14
PERIOD = 1200  # seconds
WORKERS = 6  # games fetched at once (a cold window is ~150 games x 3 documents)
REPORTS = ("skater/summary", "skater/realtime", "skater/faceoffwins", "skater/timeonice", "goalie/summary")
# A document that didn't come, or not in the shape read here.
FAILURES = (requests.RequestException, LookupError, TypeError, ValueError, AttributeError)
logger = logging.getLogger(__name__)


def _seconds(clock: str | None) -> int:
    if not clock:
        return 0
    minutes, seconds = clock.split(":")
    return int(minutes) * 60 + int(seconds)


def _elapsed(period: int, clock: str | None) -> int:
    return (period - 1) * PERIOD + _seconds(clock)


def strengths(code: str | None) -> tuple[int, int] | None:
    """(away, home) skaters from a situation code (away goalie, away skaters, home
    skaters, home goalie), an extra attacker for a pulled goalie not counted."""
    if not code or len(code) != 4 or not code.isdigit():
        return None
    away_g, away_s, home_s, home_g = (int(c) for c in code)
    return away_s - (1 - away_g), home_s - (1 - home_g)


def pp_stretches(plays: list[dict]) -> dict[str, list[tuple[int, int]]]:
    """'away' / 'home' -> the (start, end) seconds that side had more skaters."""
    timed = [(_elapsed(p["periodDescriptor"]["number"], p.get("timeInPeriod")), p.get("situationCode"))
             for p in plays if p["periodDescriptor"].get("periodType") != "SO"]
    out: dict[str, list[tuple[int, int]]] = {"away": [], "home": []}
    for (start, _), (end, code) in zip(timed, timed[1:]):
        s = strengths(code)
        if end <= start or s is None or s[0] == s[1]:
            continue
        side = "away" if s[0] > s[1] else "home"
        if out[side] and out[side][-1][1] == start:
            out[side][-1] = (out[side][-1][0], end)
        else:
            out[side].append((start, end))
    return out


def _overlap(start: int, end: int, stretches: list[tuple[int, int]]) -> int:
    return sum(max(0, min(end, b) - max(start, a)) for a, b in stretches)


def game_rows(box: dict, pbp: dict, shifts: list[dict]) -> dict[str, list[dict]]:
    """Report -> rows, keyed as the stats API's (`clients/nhl_stats`)."""
    game_id, date = box["id"], box["gameDate"]
    sides = {"away": box["awayTeam"], "home": box["homeTeam"]}
    team_side = {sides[s]["id"]: s for s in sides}
    abbrev = {s: sides[s]["abbrev"] for s in sides}
    other = {"away": "home", "home": "away"}
    names = {r["playerId"]: (f'{r["firstName"]["default"]} {r["lastName"]["default"]}', r["positionCode"])
             for r in pbp.get("rosterSpots", [])}
    plays = sorted(pbp.get("plays", []), key=lambda p: p.get("sortOrder", 0))

    pp, ppa, sh, sha, gwg, fow = ({} for _ in range(6))
    goals = [p for p in plays if p["typeDescKey"] == "goal" and p["periodDescriptor"].get("periodType") != "SO"]
    winner = "away" if sides["away"]["score"] > sides["home"]["score"] else "home"
    shootout = (box.get("gameOutcome") or {}).get("lastPeriodType") == "SO"
    winners_goals = 0
    for p in goals:
        d = p["details"]
        side = team_side.get(d.get("eventOwnerTeamId"))
        s = strengths(p.get("situationCode"))
        scorer, helpers = d.get("scoringPlayerId"), [d.get(k) for k in ("assist1PlayerId", "assist2PlayerId")]
        helpers = [h for h in helpers if h]
        if side and s and s[0] != s[1]:
            mine, theirs = (s[0], s[1]) if side == "away" else (s[1], s[0])
            goal_tally, assist_tally = (pp, ppa) if mine > theirs else (sh, sha)
            if scorer:
                goal_tally[scorer] = goal_tally.get(scorer, 0) + 1
            for h in helpers:
                assist_tally[h] = assist_tally.get(h, 0) + 1
        if side == winner:
            winners_goals += 1
            loser_score = sides[other[winner]]["score"]
            if not shootout and winners_goals == loser_score + 1 and scorer:
                gwg[scorer] = 1
    for p in plays:
        if p["typeDescKey"] == "faceoff" and (w := p["details"].get("winningPlayerId")):
            fow[w] = fow.get(w, 0) + 1

    stretches = pp_stretches(plays)
    pp_toi: dict[int, int] = {}
    charted: set[int] = set()  # players with at least one shift
    for r in shifts:
        if r.get("typeCode") != 517 or not r.get("duration"):
            continue
        side = team_side.get(r.get("teamId"))
        if side is None:
            continue
        start, end = _elapsed(r["period"], r["startTime"]), _elapsed(r["period"], r["endTime"])
        charted.add(r["playerId"])
        pp_toi[r["playerId"]] = pp_toi.get(r["playerId"], 0) + _overlap(start, end, stretches[side])

    out: dict[str, list[dict]] = {r: [] for r in REPORTS}
    for side in sides:
        team = box["playerByGameStats"][f"{side}Team"]
        common = {"gameId": game_id, "gameDate": date, "teamAbbrev": abbrev[side],
                  "opponentTeamAbbrev": abbrev[other[side]], "homeRoad": "H" if side == "home" else "R"}
        for player in team.get("forwards", []) + team.get("defense", []):
            pid = player["playerId"]
            toi = _seconds(player.get("toi"))
            if not toi:
                continue
            name, position = names.get(pid, (player["name"]["default"], player.get("position", "C")))
            base = {**common, "playerId": pid}
            out["skater/summary"].append({
                **base, "skaterFullName": name, "positionCode": position,
                "goals": player.get("goals", 0), "assists": player.get("assists", 0),
                "plusMinus": player.get("plusMinus", 0), "penaltyMinutes": player.get("pim", 0),
                "ppGoals": pp.get(pid, 0), "ppPoints": pp.get(pid, 0) + ppa.get(pid, 0),
                "shGoals": sh.get(pid, 0), "shPoints": sh.get(pid, 0) + sha.get(pid, 0),
                "gameWinningGoals": gwg.get(pid, 0), "shots": player.get("sog", 0),
            })
            out["skater/realtime"].append({**base, "hits": player.get("hits", 0),
                                           "blockedShots": player.get("blockedShots", 0)})
            out["skater/faceoffwins"].append({**base, "totalFaceoffWins": fow.get(pid, 0)})
            out["skater/timeonice"].append({**base, "timeOnIce": toi, 
                                            "ppTimeOnIce": pp_toi[pid] if pid in charted else None})
        goalies = [g for g in team.get("goalies", []) if _seconds(g.get("toi"))]
        for g in goalies:
            pid = g["playerId"]
            won = g.get("decision") == "W"
            alone = len(goalies) == 1
            out["goalie/summary"].append({
                **common, "playerId": pid, "goalieFullName": names.get(pid, (g["name"]["default"], "G"))[0],
                "gamesStarted": 1 if g.get("starter") else 0, "wins": 1 if won else 0,
                "goalsAgainst": g.get("goalsAgainst", 0), "saves": g.get("saves", 0),
                "shutouts": 1 if won and alone and not g.get("goalsAgainst") else 0,
                "shotsAgainst": g.get("shotsAgainst", 0),
            })
    return out


def final_games(date: dt.date) -> list[int]:
    """The day's final regular-season games (NHL dates)."""
    def fetch() -> list[dict]:
        return [{"id": g["id"], "type": g.get("gameType"), "state": g.get("gameState")}
                for g in get(f"{WEB_URL}/score/{date.isoformat()}").json().get("games", [])]
    settled = date + dt.timedelta(days=SETTLE_DAYS) < dt.date.today()
    games = cached_json(f"nhl_gamecenter/score_{date.isoformat()}", None if settled else HOUR, fetch)
    return [g["id"] for g in games if g["type"] == REGULAR_SEASON and g["state"] in FINAL_STATES]


def dressed_goalies(games: list) -> dict[str, dict[dt.date, set[int]]]:
    """team -> game date -> the ids of the goalies dressed, backups who never played
    included (the stats API lists only those who did), for the `games` (GoalieGame
    rows) given, from their box scores: kept for good, a file per date. A game that
    can't be read is left out."""
    by_date: dict[dt.date, set[int]] = {}
    for g in games:
        by_date.setdefault(g.date, set()).add(g.game_id)

    def one(game_id: int) -> dict[str, list[int]]:
        box = get(f"{WEB_URL}/gamecenter/{game_id}/boxscore").json()
        sides = {box[s]["abbrev"]: [g["playerId"] for g in box["playerByGameStats"][s]["goalies"]]
                 for s in ("awayTeam", "homeTeam")}
        if not all(sides.values()):
            raise ValueError(f"no goalies in game {game_id}'s box score")
        return sides

    def day(date: dt.date) -> dict[str, dict[str, list[int]]]:
        ids = by_date[date]
        try:
            return cached_json(f"nhl_gamecenter/dressed_{date.isoformat()}", None,
                               lambda: {str(i): one(i) for i in sorted(ids)},
                               valid=lambda d: {str(i) for i in ids} <= set(d))
        except FAILURES:
            logger.warning("Game center: the goalies dressed on %s failed", date, exc_info=True)
            return {}

    out: dict[str, dict[dt.date, set[int]]] = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        for date, rows in zip(by_date, pool.map(day, by_date)):
            for sides in rows.values():
                for team, goalies in sides.items():
                    out.setdefault(team, {})[date] = set(goalies)
    return out


def rows_for_game(game_id: int, date: dt.date) -> dict[str, list[dict]]:
    def fetch() -> dict[str, list[dict]]:
        box = get(f"{WEB_URL}/gamecenter/{game_id}/boxscore").json()
        pbp = get(f"{WEB_URL}/gamecenter/{game_id}/play-by-play").json()
        shifts = get(SHIFTS_URL, {"cayenneExp": f"gameId={game_id}"}).json().get("data", [])
        return game_rows(box, pbp, shifts)
    name, age = f"nhl_gamecenter/game_{game_id}", dt.date.today() - date
    rows = cached_json(name, None if age.days > SETTLE_DAYS else 6 * HOUR, fetch)
    if SETTLE_DAYS < age.days <= CHART_DAYS and any(r["ppTimeOnIce"] is None for r in rows["skater/timeonice"]):
        rows = cached_json(name, DAY, fetch)
    return rows


def report_rows(report: str, start: dt.date, end: dt.date, skip: set[int] = frozenset()) -> tuple[list[dict], str]:
    """`report`'s rows for the final games from `start` to `end`, less the games in `skip`, and
    what couldn't be read, in words ("" if nothing): one bad game doesn't cost the others."""
    def rows_of(game: tuple[int, dt.date]) -> list[dict] | None:
        try:
            return rows_for_game(*game)[report]
        except FAILURES:
            logger.warning("Game center: game %d (%s) failed", *game, exc_info=True)
            return None

    games, bad_days = [], []
    day = start
    while day <= end:
        try:
            games += [(game_id, day) for game_id in final_games(day) if game_id not in skip]
        except FAILURES:
            logger.warning("Game center: the games of %s failed", day, exc_info=True)
            bad_days.append(day)
        day += dt.timedelta(days=1)
    with ThreadPoolExecutor(WORKERS) as pool:
        per_game = list(pool.map(rows_of, games))
    missing = [f"every game of {d:%d %b}" for d in bad_days]
    if failed := sum(rows is None for rows in per_game):
        missing.append(f"{failed} game{'s' if failed > 1 else ''}")
    return [row for rows in per_game for row in rows or []], ", ".join(missing)
