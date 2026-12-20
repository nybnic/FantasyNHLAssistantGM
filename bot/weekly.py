"""The weekly plan and everything built on its numbers: the add/drop search, the evening
news check, the dashboard, the results log and Monday's report of last week.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import logging
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo


from clients import dfo_lines, goalie_client, nhl_client
from clients.names import normalize_name
from config.league import (PLAYOFF_WEEKS, MAX_ADDS_PER_SEASON, MAX_ADDS_PER_WEEK, MIN_GOALIE_GAMES_PER_WEEK, MY_TEAM, POST_DRAFT_WAIVERS_CLEAR,
                           SEASON_END, TRADE_DEADLINE)
from engine import addprice, availability, briefing, ir, matchup, report, scorecard, season
from engine import plan as plan_mod
from league import teams, weeks
from league import roster as roster_mod
from model import context
from notify import charts, snapshot, telegram
from bot import board, common, messages
from bot.common import CHART_DIR, Outbox, _safe, current_opponent, free_agents, nhl_date

logger = logging.getLogger(__name__)

SITE_DIR = Path("site")  # the dashboard: index.html (ours) and data.json (written by each plan run)




KEEP_FORECASTS = 200  # the plan's moves' forecasts kept (log_forecasts): weeks of plans, ~2-5 new a week
MIN_KNOWN_ROSTER = 10  # a league team's roster counts toward the matchup spread from this many players


WEEKLY_PLAN_TIME = dt.time(12, 0)  # local, on the week's first day: before any NHL game
# Yahoo's fantasy day turns at midnight Pacific (its transaction deadline is 11:59 PM PT):
# the full plan goes out every day in the half hour before (Nico, 2026-10-27). The
# workflow starts runs 30 and 15 min before it (GitHub can start them minutes late).
YAHOO_TIME = ZoneInfo("America/Los_Angeles")
DAILY_PLAN_LEAD = dt.timedelta(minutes=30)


def waiver_days(pool: list, league: dict, date: dt.date) -> dict[int, dt.date]:
    """Free agent id -> the first day he can play for me, for those on waivers:
    dropped in the last day or so, or everyone until the post-draft waivers cleared."""
    days = {pid: day for pid, day in teams.on_waivers(league, date).items()}
    if date < POST_DRAFT_WAIVERS_CLEAR:
        days.update({p.id: max(days.get(p.id, POST_DRAFT_WAIVERS_CLEAR), POST_DRAFT_WAIVERS_CLEAR) for p in pool})
    return days


@dataclass
class WeekInputs:
    """Everything the weekly plan is computed from (also used by
    scripts/explain_week.py)."""
    ctx: object
    days: list[dt.date]
    schedule: dict
    future: dict  # the weeks after this one (matchup.LONG_RUN_WEEKS), for long-run value
    lines: dict
    starters: dict
    me: matchup.TeamWeek
    them: matchup.TeamWeek
    pool: list
    season_used: int
    week_used: int
    max_moves: int
    pace: float | None  # adds a week the budget allows; None when the regular season's share is spent
    later_weight: float  # win probability per later point (addprice.later_weight)
    tau: float  # spread of the league's matchup margins
    weeks_after: int
    available_from: dict  # player id -> first day he can play for me: waivers, or Monday with no adds left
    so_far: tuple | None = None  # my banked points: the latest matchup screenshot's (+ box scores since), else box scores
    live: bool = False  # so_far comes from a matchup screenshot taken today
    # Then Yahoo's score and the box scores' best-lineup score for the same days
    # (how far each manager's real lineups fall short: opponent profiles).
    live_check: dict | None = None
    yahoo_projected: list | None = None  # Yahoo's projected finals, from the same screenshot
    price: addprice.AddPrice | None = None  # set by add_price once the week's moves are known
    strengths: dict | None = None  # team -> (mean, sd) of a typical week's points (team_strengths)
    season_strengths: dict | None = None  # the same over every full week left (season_strengths): the season odds'
    ahead: list = field(default_factory=list)  # matchup.WeekAhead: the next weeks vs their opponents (plan_moves)
    banked: dict | None = None  # the dashboard's race: each finished day's points, mine and theirs (race_days)


def week_inputs(date: dt.date, week: int, players: list, league: dict, state: dict,
                build_context, opponent: str, now: dt.datetime | None = None) -> WeekInputs:
    """`now`: the moment of the run, for Yahoo's lock (`locked`); None locks nobody."""
    ctx = build_context(date)
    days = weeks.days(week)
    schedule = {d: nhl_client.games_on(d) for d in days}
    # Every day left, through the fantasy playoffs: a move's later points count each one as
    # scheduled, times the odds the add is still mine then (matchup.tenure_horizon, Nico 2026-10-23).
    last = weeks.days(PLAYOFF_WEEKS[-1])[-1]
    future_days = [days[-1] + dt.timedelta(days=i) for i in range(1, (last - days[-1]).days + 1)]
    future = {d: nhl_client.games_on(d) for d in future_days if weeks.week_of(d)}
    lines = common.team_lines(nhl_client.current_teams(), state, date)  # with Nico's /dtd, /out tags
    starters = _safe(goalie_client.get_starters, date, default={})
    season_used, week_used = matchup.adds_used(state["adds"], days)
    them_roster = teams.players(league, opponent)
    added_on = {a["id"]: dt.date.fromisoformat(a["date"]) for a in state["adds"] if a["id"] is not None}
    my_days = rosters_by_day(state, "me", roster_mod.active(players), days, date, added_on)
    their_days = rosters_by_day(state, opponent, them_roster, days, date)
    projected = None
    live = state["live_score"]
    # Yahoo's score is the banked total whenever a matchup screenshot of this week has
    # one (Nico, 2026-11-21: "use yahoo screenshots as the main source of data for actual
    # point standings"); box scores only add the nights since it. Before, a screenshot
    # counted only on its own day, so on 21 Nov the box scores alone (cut short by the
    # stats API) banked 3-0 against Yahoo's 149-120.
    anchor = yahoo_anchor(state, week, opponent, date)
    anchored = anchor is not None
    is_live = anchored and anchor is live and live["through"] == date.isoformat()
    box = None
    if anchored:
        through = dt.date.fromisoformat(anchor["through"])
        mine = _banked_since(anchor["score"][0], anchor["goalies"][0], players, ctx, days, through, my_days)
        theirs = _banked_since(anchor["score"][1], anchor["goalies"][1], them_roster, ctx, days, through, their_days)
        projected = (live["projected"] or None) if is_live else None
    else:
        mine = matchup._so_far(roster_mod.active(players), ctx, days, my_days)
        theirs = matchup._so_far(them_roster, ctx, days, their_days)
    floor = mid_games_score(state, week, opponent, date)
    if floor:
        mine = _at_least(mine, floor, 0, players, ctx, days, my_days)
        theirs = _at_least(theirs, floor, 1, them_roster, ctx, days, their_days)
    if is_live:
        box = [sum(matchup._so_far(roster_mod.active(players), ctx, days, my_days)[:2]),
               sum(matchup._so_far(them_roster, ctx, days, their_days)[:2])]
    me = matchup.project(MY_TEAM, players, ctx, schedule, lines, starters, so_far=mine)
    them = matchup.project(opponent, them_roster, ctx, schedule, lines, starters, so_far=theirs)
    remaining = sum(d >= date for d in days)
    pool = free_agents(players, league)
    ctx.replacement_xfp = _safe(replacement_xfp, pool, ctx, default={})
    max_moves = matchup.max_moves(season_used, week_used)
    available_from = waiver_days(pool, league, date)
    ctx.locked = locked(schedule.get(date, []), now, date, roster_mod.active(players) + pool)
    if not max_moves:
        available_from = after_this_week(available_from, pool, days)
    strengths = team_strengths(players, league, ctx, future, lines, starters)
    by_season = _safe(season_strengths, players, league, ctx, future, lines, starters, default=None)
    tau = league_tau(strengths)
    sigma_week = typical_sigma(strengths, math.sqrt((me.variance + them.variance) * 7 / max(remaining, 1)))
    return WeekInputs(
        ctx=ctx, days=days, schedule=schedule, future=future, lines=lines, starters=starters,
        me=me, them=them, tau=tau, strengths=strengths, season_strengths=by_season, later_weight=addprice.later_weight(sigma_week, tau),
        pace=addprice.pace(MAX_ADDS_PER_SEASON - season_used, week),
        so_far=mine, live=is_live, yahoo_projected=projected,
        live_check={"through": date.isoformat(), "yahoo": list(live["score"]), "box": box,
                    "yahoo_projected": list(live["projected"] or [])} if is_live else None,
        pool=pool,
        season_used=season_used, week_used=week_used,
        max_moves=max_moves,
        weeks_after=weeks.LAST_WEEK - week,
        available_from=available_from,
        banked=_safe(lambda: race_days(ctx, days, date, (roster_mod.active(players), my_days, sum(mine[:2])),
                                       (them_roster, their_days, sum(theirs[:2])),
                                       checkpoints=state["results"].get(str(week), {}).get("live", []))),
    )


def yahoo_anchor(state: dict, week: int, opponent: str | None, date: dt.date) -> dict | None:
    """The Yahoo score the banked points start from ({"through", "score", "goalies"}):
    the latest matchup screenshot's, when it says which days its score covers; else
    the latest one of this week that did (results[week]["live"]). A screenshot taken
    while games are on covers part of a day (through None), so it can't anchor, but
    it mustn't throw Yahoo's score away either (2026-11-27: one at 20:33 Helsinki,
    mid-games, dropped the anchor of 89.85-108.0 and the box scores alone banked
    103.9-108.0)."""
    live = state["live_score"]
    if not (live and live.get("week") == week and live.get("opponent") == opponent):
        live = None
    if live and live.get("through") and live["through"] <= date.isoformat():
        return live
    entry = state["results"].get(str(week)) or {}
    if entry.get("opponent") != opponent:
        return None  # the checkpoints are another matchup's
    marks = [c for c in entry.get("live", []) if c.get("through") and c.get("yahoo")
             and c["through"] <= date.isoformat()]
    if not marks:
        return None
    last = max(marks, key=lambda c: c["through"])
    return {"through": last["through"], "score": list(last["yahoo"]), "goalies": [None, None]}


def mid_games_score(state: dict, week: int, opponent: str | None, date: dt.date) -> dict | None:
    """The latest matchup screenshot, when it was taken while games were on (through
    None) on a day before `date`: Yahoo's score then is a floor for the points banked
    through that day ({"day", "score", "goalies"}). 2026-12-01, 23:04 in New York:
    Yahoo said 71.65 - 65.75 with Tuesday's late games on; the plan had turned to
    Wednesday, Tuesday's box scores held only its finished games, and the bot banked
    69.1 - 43.85."""
    live = state["live_score"]
    if not (live and live.get("week") == week and live.get("opponent") == opponent
            and live.get("through") is None and live.get("score") and live.get("at")):
        return None
    day = dt.datetime.fromisoformat(live["at"]).astimezone(common.NHL_TIME).date()
    if day >= date:
        return None  # today's games still count as to come: Yahoo's part of them would count twice
    return {"day": day, "score": list(live["score"]), "goalies": list(live.get("goalies") or [None, None])}


def _at_least(banked: tuple, floor: dict, k: int, roster: list, ctx, days: list[dt.date],
              history: dict | None) -> tuple[float, float, int]:
    """Side k's banked points, at least Yahoo's mid-games score plus the box scores
    of the finished days after it (Yahoo is right when they disagree)."""
    later = matchup._so_far(roster_mod.active(roster), ctx, [d for d in days if d > floor["day"]], history)
    least = floor["score"][k] + later[0] + later[1]
    if sum(banked[:2]) >= least:
        return banked
    goalie = banked[1] if floor["goalies"][k] is None else floor["goalies"][k] + later[1]
    return least - goalie, goalie, banked[2]


def race_days(ctx, days: list[dt.date], date: dt.date, *sides, checkpoints: list[dict] = ()) -> dict:
    """Each finished day's points for each side ((roster, rosters by day, the
    banked total)), for the dashboard's race. Anchored on Yahoo's own score
    wherever a matchup screenshot gave it (`checkpoints`, results[week]["live"]:
    "through" D = the score of the days before D) and on the banked total; the
    box scores (that day's best lineup, as the banked total) only split a gap
    between two anchors across its days (evenly when they show nothing)."""
    done = [d for d in days if d < date]
    out = {"days": [d.isoformat() for d in done]}
    for k, (name, (roster, history, total)) in enumerate(zip(("me", "them"), sides)):
        box = [sum(matchup._so_far(roster, ctx, [d], history)[:2]) for d in done]
        anchors = {i: c for i, c in yahoo_anchors(done, checkpoints, k).items() if i < len(done)}
        out[name] = [round(x, 1) for x in spread(box, anchors | {len(done): total})]
    return out


def yahoo_anchors(days: list[dt.date], checkpoints, k: int) -> dict[int, float]:
    """Side k's Yahoo score after the first i of `days`, by i, from matchup
    screenshots (results[week]["live"]: "through" D = the score of the days before D)."""
    anchors = {0: 0.0}
    for c in checkpoints:
        i = sum(d.isoformat() < c["through"] for d in days)  # days before its date
        if 0 < i <= len(days) and c.get("yahoo"):
            anchors[i] = c["yahoo"][k]
    return anchors


def spread(box: list[float], anchors: dict[int, float]) -> list[float]:
    """Each day's points with the anchors' totals kept: the box scores only
    split a gap between two anchors across its days (evenly when they show
    nothing); days after the last anchor are the box scores' own."""
    marks, pts = sorted(anchors.items()), []
    for (i0, c0), (i1, c1) in zip(marks, marks[1:]):
        span = box[i0:i1]
        pts += [(c1 - c0) * (x / sum(span) if sum(span) > 0 else 1 / len(span)) for x in span]
    return pts + list(box[marks[-1][0]:])


def replacement_xfp(pool: list, ctx) -> dict[str, float]:
    """A replacement-level player's points per game by group ("C" for
    forwards, "D"): the best REPLACEMENT_SAMPLE free agents' average. What
    a missed game by one of mine is streamed at (matchup.durability)."""
    out = {}
    for group, is_d in (("C", False), ("D", True)):
        xs = sorted((ctx.skater(p.id, group).xfp for p in pool
                     if not p.is_goalie and (p.positions == ["D"]) == is_d), reverse=True)[:matchup.REPLACEMENT_SAMPLE]
        if xs:
            out[group] = sum(xs) / len(xs)
    return out


def locked(games: list, now: dt.datetime | None, date: dt.date, players: list) -> dict[int, dt.date]:
    """Player id -> tomorrow, for each player whose team's game today (`games`) has
    started: Yahoo locks him until the day ends, so he can't be dropped and an add of
    him scores nothing today (matchup.first_day; Nico 2026-12-20, Knight)."""
    if now is None:
        return {}
    started = {t for g in games if now >= g.start for t in (g.home, g.away)}
    tomorrow = date + dt.timedelta(days=1)
    return {p.id: tomorrow for p in players if p.team in started}


def after_this_week(available_from: dict, pool: list, days: list[dt.date]) -> dict[int, dt.date]:
    """With this week's adds spent, nobody joins before Monday: every free
    agent's first day moves to next week's first (or his waiver day, if later)."""
    monday = days[-1] + dt.timedelta(days=1)
    return {p.id: max(available_from.get(p.id, monday), monday) for p in pool}


def team_strengths(players: list, league: dict, ctx, future: dict, lines: dict, starters: dict
                   ) -> dict[str, tuple[float, float]]:
    """Team -> (mean, sd) of its points in a typical week: its best lineup over
    the next full week (long run: durability in), for every team whose roster
    is known (MIN_KNOWN_ROSTER players), mine included."""
    week = {d: future[d] for d in sorted(future)[:7]}
    if len(week) < 7:
        return {}
    rosters = {MY_TEAM: players} | {t: teams.players(league, t) for t in league["teams"]}
    out = {}
    for team, roster in rosters.items():
        if len(roster_mod.active(roster)) >= MIN_KNOWN_ROSTER:
            projected = matchup.project(team, roster, ctx, week, lines, starters, True)
            out[team] = (projected.expected, math.sqrt(projected.variance))
    return out


def season_strengths(players: list, league: dict, ctx, future: dict, lines: dict, starters: dict
                     ) -> dict[str, tuple[float, float]]:
    """Team -> (mean, sd) of its points in a typical week, over every full
    fantasy week left through the playoffs (`future`): the season odds' input.
    `team_strengths` reads next week alone, which on 23 Nov 2026 put me at 287
    a week (league ~220; I had never been projected over 241): my roster has
    53 player-games in week 10 against 40 in week 9, and that one week stood
    in for all 15 left and the playoffs, so the odds read playoffs 100%, title
    59% (from this week's forecasts: 91% and 21%). A bug fix: the odds' input
    is meant to be a typical week. Per 7 days, so the double week counts twice."""
    by_week: dict[int, list[dt.date]] = {}
    for d in future:
        by_week.setdefault(weeks.week_of(d), []).append(d)
    days = sorted(d for w, ds in by_week.items() if w and len(ds) == len(weeks.days(w)) for d in ds)
    if not days:
        return {}
    span = {d: future[d] for d in days}
    per = len(days) / 7
    rosters = {MY_TEAM: players} | {t: teams.players(league, t) for t in league["teams"]}
    out = {}
    for team, roster in rosters.items():
        if len(roster_mod.active(roster)) >= MIN_KNOWN_ROSTER:
            projected = matchup.project(team, roster, ctx, span, lines, starters, True)
            out[team] = (projected.expected / per, math.sqrt(projected.variance / per))
    return out


def league_tau(strengths: dict[str, tuple[float, float]]) -> float:
    """The spread of matchup margins: how far apart two of the league's teams
    usually project in a week (the margin's spread is sqrt(2) times the teams'),
    at the size projected margins realize (matchup.MARGIN_REALIZES: a typical
    week's margin is known as well as this week's is on its Monday)."""
    totals = [mean for mean, _ in strengths.values()]
    if len(totals) < 4:
        return addprice.DEFAULT_TAU
    mean = sum(totals) / len(totals)
    return matchup.MARGIN_REALIZES * math.sqrt(2 * sum((t - mean) ** 2 for t in totals) / (len(totals) - 1))


def typical_sigma(strengths: dict[str, tuple[float, float]], fallback: float) -> float:
    """The spread of a typical week's result for me: my full week's sd and an
    average team's, combined (the later points' worth, addprice.later_weight).
    It was this week's days left scaled to seven, right on a Monday but 0.57 of
    a typical week's on Sunday 11 Oct (one light night left), which made later
    points weigh 1.5x and the add price rise with them. `fallback` without
    known rosters."""
    if MY_TEAM not in strengths or len(strengths) < 4:
        return fallback
    others = [sd * sd for team, (_, sd) in strengths.items() if team != MY_TEAM]
    return math.sqrt(strengths[MY_TEAM][1] ** 2 + sum(others) / len(others))


def season_odds(state: dict, wk: WeekInputs, week: int) -> tuple[season.SeasonOdds | None, str]:
    """Playoff and title odds and this week's leverage (engine/season.py),
    from the latest standings (state["standings"], League > Standings
    screenshots), else from an even start, with this week's pairings when an
    All Matchups screenshot gave them; and a note on the standings' age."""
    strengths = getattr(wk, "season_strengths", None) or wk.strengths
    odds = season.simulate(strengths, MY_TEAM, week, matchup.win_prob(wk.me, wk.them),
                           (state.get("standings") or {}).get("teams"),
                           pairs=state.get("league_weeks", {}).get(str(week), {}).get("pairs"))
    through = (state.get("standings") or {}).get("week")
    if odds:  # the inputs, in the run's log: the odds are only as good as these
        print("Season odds from:", ", ".join(f"{t} {m:.0f}+-{sd:.0f}" for t, (m, sd) in
                                             sorted(strengths.items(), key=lambda kv: -kv[1][0])))
    note = (" (No standings yet: everyone starts even.)" if through is None
            else f" (Standings through week {through}: send a new screenshot.)" if through < week - 1 else "")
    return odds, note


def add_price(week: int, wk: WeekInputs) -> addprice.AddPrice | None:
    """The add's price (addprice.pacing_price): a fixed bar times how the season's
    budget stands, so it moves only when adds are made or saved. None when the
    regular season's share is spent."""
    lam = addprice.pacing_price(MAX_ADDS_PER_SEASON - wk.season_used, week)
    return None if lam is None else addprice.AddPrice(lam, wk.later_weight, wk.pace)


def _banked(total: float, goalie: float | None, roster: list, ctx, days: list[dt.date],
            history: dict | None = None) -> tuple[float, float, int]:
    """(skater points, goalie points, goalie games) so far: Yahoo's score,
    split by the G-slot rows (else by box scores); goalie games from box scores."""
    skater_bs, goalie_bs, goalie_games = matchup._so_far(roster_mod.active(roster), ctx, days, history)
    goalie = goalie_bs if goalie is None else goalie
    return total - goalie, goalie, goalie_games


def _banked_since(total: float, goalie: float | None, roster: list, ctx, days: list[dt.date],
                  through: dt.date, history: dict | None = None) -> tuple[float, float, int]:
    """Points so far: Yahoo's score of the days before `through` (a matchup
    screenshot's), plus box scores of the finished days from `through` on."""
    before = [d for d in days if d < through]
    skater, goalie, goalie_games = _banked(total, goalie, roster, ctx, before, history)
    later = matchup._so_far(roster_mod.active(roster), ctx, [d for d in days if d >= through], history)
    return skater + later[0], goalie + later[1], goalie_games + later[2]


def snapshot_rosters(state: dict, players: list, league: dict, now: dt.datetime) -> None:
    """Keep today's rosters, mine and my opponent's, as they are until the
    day's first puck: points banked later this week are scored with the
    players each team had that day, so a mid-week add or drop doesn't move them."""
    date = nhl_date(now)
    week = weeks.week_of(date)
    if week is None or not players:
        return
    games = nhl_client.games_on(date)
    if games and now >= games[0].start:
        return  # lineups are locking: today's snapshot stays as it was
    opponent = current_opponent(state, week)
    mine = roster_mod.active(players)
    state["my_days"][date.isoformat()] = [p.id for p in mine]  # the scoreboard's record, kept all season
    for p in mine:
        state["my_players"][str(p.id)] = {"name": p.name, "team": p.team, "positions": list(p.positions)}
    state["day_rosters"][date.isoformat()] = {
        "me": [asdict(p) for p in roster_mod.active(players)],
        "them": {"team": opponent, "players": [asdict(p) for p in teams.players(league, opponent)]}
        if opponent else None,
    }


def rosters_by_day(state: dict, side: str, current: list, days: list[dt.date], today: dt.date,
                   added_on: dict[int, dt.date] | None = None) -> dict[dt.date, list]:
    """Each finished day's roster for `side` ("me" or the opponent's name):
    that day's snapshot plus today's players (a correction since may have
    shown someone the snapshot missed), less anyone added after that day
    (`added_on`: my adds ledger; the opponent's adds are unknown)."""
    out = {}
    for d in (d for d in days if d < today):
        snap = state["day_rosters"].get(d.isoformat()) or {}
        if side == "me":
            saved = snap.get("me") or []
        else:
            them = snap.get("them") or {}
            saved = them.get("players", []) if them.get("team") == side else []
        players = {p["id"]: roster_mod.RosterPlayer(**p) for p in saved}
        for p in current:
            if not (added_on and added_on.get(p.id, d) > d):
                players.setdefault(p.id, p)
        out[d] = list(players.values())
    return out


def my_history(state: dict, players: list, days: list[dt.date], today: dt.date) -> dict[dt.date, list]:
    """Each finished day's roster of mine: the season's record (my_days), else
    the day's snapshot as the week's score has it (rosters_by_day)."""
    added_on = {a["id"]: dt.date.fromisoformat(a["date"]) for a in state["adds"] if a["id"] is not None}
    out = rosters_by_day(state, "me", roster_mod.active(players), days, today, added_on)
    known = state.get("my_players", {})
    for d in out:
        ids = state.get("my_days", {}).get(d.isoformat())
        if ids and all(str(i) in known for i in ids):
            out[d] = [roster_mod.RosterPlayer(i, **known[str(i)]) for i in ids]
    return out


def drafted_roster(state: dict) -> list:
    return [roster_mod.RosterPlayer(**p) for p in state.get("draft_roster", [])]


def moves_value(state: dict, week: int, players: list, theirs: float, ctx, finished: bool = True) -> dict | None:
    """The scoreboard's week (engine/scorecard.week_value): my real rosters vs
    the drafted one, against the opponent's `theirs` points. None without a
    drafted roster or before the week's first finished day."""
    days = [d for d in weeks.days(week) if d < ctx.today]
    if not days or not state.get("draft_roster"):
        return None
    first = state["results"].get(str(week), {}).get("first")
    return scorecard.week_value(my_history(state, players, days, ctx.today), drafted_roster(state), theirs, ctx,
                                days, first, finished)


def official_margin(value: dict | None, official: list[float] | None) -> dict | None:
    """The scoreboard's week with Yahoo's final margin when a screenshot gave it:
    whether the moves decided the week follows the real result (my points stay
    the box scores', as the drafted roster's are)."""
    if value and official:
        value["margin"] = round(official[0] - official[1], 2)
    return value


def season_values(state: dict, players: list, week: int, ctx) -> list[dict]:
    """Every finished week's scoreboard up to `week`, computed once and kept in
    results[w]["value"] (a week before the daily record, or before its result,
    is skipped)."""
    out = []
    for w in range(1, week + 1):
        entry = state["results"].get(str(w), {})
        if "value" not in entry and "final" in entry and all(
                d.isoformat() in state.get("my_days", {}) for d in weeks.days(w)):
            entry["value"] = official_margin(moves_value(state, w, players, entry["final"]["score"][1], ctx),
                                             (entry.get("yahoo_final") or {}).get("score"))
        if entry.get("value"):
            out.append(entry["value"])
    return out


def _known_drops(state: dict) -> dict[int, int]:
    """Each add's drop where one was named: a Done tap's, else the plan's move with him."""
    known = {d["add"]: d["drop"] for d in state["decisions"]
             if d["type"] == "add" and d.get("decision") == "done" and d.get("add") and d.get("drop")}
    for key in state.get("move_forecasts", {}):
        add, drop = (int(x) for x in key.split(":")[:2])
        if drop:
            known.setdefault(add, drop)
    return known


def made_moves(state: dict, players: list) -> list:
    """Every add I made with the player he replaced (engine/scorecard.made_moves)."""
    on_ir = {p.id for p in players if p.slot in roster_mod.IR_SLOTS}
    return scorecard.made_moves(state["adds"], state.get("my_days", {}), state.get("my_players", {}), on_ir,
                                _known_drops(state))


def move_by_week(state: dict, m, spans: list[int], ctx) -> list[dict] | None:
    """One move week by week over `spans` (finished weeks with every day's roster
    recorded), against the team just before it; None if a week can't be scored."""
    my_days, names = state.get("my_days", {}), state.get("my_players", {})
    wk_days = [(w, weeks.days(w)) for w in spans]
    if not all(d < ctx.today and d.isoformat() in my_days for _, ds in wk_days for d in ds):
        return None
    if not all(str(i) in names for _, ds in wk_days for d in ds for i in my_days[d.isoformat()]):
        return None
    history = {d: [roster_mod.RosterPlayer(i, **names[str(i)]) for i in my_days[d.isoformat()]]
               for _, ds in wk_days for d in ds}
    people = {i: roster_mod.RosterPlayer(i, **names[str(i)]) for i in (m.drop, m.cut) if i and str(i) in names}
    firsts = {w: state["results"].get(str(w), {}).get("first") for w in spans}
    return scorecard.move_weeks(m, history, people, ctx, firsts, wk_days)


def check_moves(state: dict, players: list, week: int, ctx) -> list[dict]:
    """Moves whose first weeks (scorecard.CHECK_WEEKS) are over by `week`,
    each checked once against the team just before it and the plan's forecast,
    kept in moves_checked; returns the new ones."""
    checked = state.setdefault("moves_checked", {})
    new = []
    for m in made_moves(state, players):
        tag = f"{m.key}@{m.day.isoformat()}"
        start = weeks.week_of(m.day)
        if tag in checked or start is None or start + scorecard.CHECK_WEEKS - 1 > week:
            continue
        by_week = move_by_week(state, m, list(range(start, start + scorecard.CHECK_WEEKS)), ctx)
        if by_week is None:
            continue
        checked[tag] = scorecard.move_check(m, by_week, state.get("move_forecasts", {}).get(m.key),
                                            state.get("my_players", {}))
        new.append(checked[tag])
    return new


def log_forecasts(state: dict, b: dict) -> None:
    """The plan's moves as its Board values them, kept by move: a move made
    later is checked against the plan's last forecast before it (check_moves)."""
    price = (b["header"].get("price") or {}).get("lam")
    rows = {r["key"]: r for r in b["moves"]}
    saved = state.setdefault("move_forecasts", {})
    for q in b["plan"]["moves"]:
        r = rows.get(q["key"])
        if r:
            saved[q["key"]] = {"date": b["date"], "at": b["at"], "value": r["value"], "now_wins": r["now_wins"],
                               "ahead_wins": r.get("ahead_wins") or [], "week_pts": r["week_pts"],
                               "ahead_week_pts": r.get("ahead_week_pts") or [], "later_wins": r["later_wins"],
                               "price": price}
    for key in sorted(saved, key=lambda k: saved[k]["at"])[:-KEEP_FORECASTS]:
        del saved[key]


def week_result(state: dict, week: int, players: list, league: dict, ctx) -> dict | None:
    """The week's result as report.result_view has it, scored from box scores
    with each day's roster (days before ctx.today only). None without an opponent."""
    opponent = current_opponent(state, week)
    if not opponent:
        return None
    days = [d for d in weeks.days(week) if d < ctx.today]
    finished = days == weeks.days(week)  # else the goalie minimum isn't settled yet
    added_on = {a["id"]: dt.date.fromisoformat(a["date"]) for a in state["adds"] if a["id"] is not None}

    def daily(side: str, current: list, added: dict | None) -> tuple[list[float], bool]:
        history = rosters_by_day(state, side, current, days, ctx.today, added)
        rows = [matchup._so_far(current, ctx, [d], history) for d in days]
        made = sum(r[2] for r in rows) >= MIN_GOALIE_GAMES_PER_WEEK or not finished
        return [round(sk + (g if made else 0.0), 2) for sk, g, _ in rows], made

    mine, my_min = daily("me", roster_mod.active(players), added_on)
    theirs, their_min = daily(opponent, teams.players(league, opponent), None)
    first, last = weeks.days(week)[0].isoformat(), weeks.days(week)[-1].isoformat()
    adds = [a for a in state["adds"] if first <= a["date"] <= last]
    skipped = sum(1 for d in state["decisions"]
                  if d["type"] == "add" and d["decision"] == "skip" and first <= d["date"] <= last)
    entry = state["results"].get(str(week), {})
    plan = entry.get("first")
    official = (entry.get("yahoo_final") or {}).get("score") if finished else None
    source = "yahoo" if official else "box scores"
    if not official:
        # Yahoo's latest score from a matchup screenshot decides it, the box
        # scores only add the days after it: they guess the opponent's lineup
        # (week 5 2026: 53 pts high by Saturday, today's players on every day).
        anchors = [yahoo_anchors(days, entry.get("live") or [], k) for k in (0, 1)]
        shown = max(anchors[0])
        if shown:
            mine, theirs = spread(mine, anchors[0]), spread(theirs, anchors[1])
            source = "yahoo" if shown == len(weeks.days(week)) else f"yahoo through {days[shown - 1].isoformat()}"
            official = [round(sum(mine), 2), round(sum(theirs), 2)]
    value = official_margin(_safe(moves_value, state, week, players, official[1] if official else sum(theirs),
                                  ctx, finished), official)
    text = None
    if finished:
        season = (_safe(season_values, state, players, week - 1, ctx) or []) + ([value] if value else [])
        checked = _safe(check_moves, state, players, week, ctx) or []
        lines = ([scorecard.check_line(c) for c in checked]
                 + [scorecard.checks_line(list(state.get("moves_checked", {}).values())) if checked else None,
                    scorecard.value_line(value, season)])
        text = "\n".join(x for x in lines if x) or None
    return report.result_view(week, opponent, days, mine, theirs, [my_min, their_min], plan, adds, skipped,
                              report.budget_view(state["adds"], week), finished,
                              scorecard.line(scorecard.score(state["decisions"], ctx, ctx.today)), value, text,
                              official, source) | ({"corrects": entry["corrects"]} if entry.get("corrects") else {})


def report_step(state: dict, players: list, league: dict, now: dt.datetime, outbox: Outbox,
                build_context=context.build, week: int | None = None) -> None:
    """Last week's result, from noon on the new week's first day (before its
    plan): only then are all its games in the box scores. `week` reports that
    week now (a dry run's --report), finished or not."""
    date = nhl_date(now)
    if week is None:
        this = weeks.week_of(date)
        week = this - 1 if this else (weeks.LAST_WEEK if date > SEASON_END else None)
        if not week or "final" in state["results"].get(str(week), {}) or not roster_mod.active(players):
            return
        if briefing.quiet(now) or now.astimezone(briefing.LOCAL).time() < WEEKLY_PLAN_TIME:
            return
    view = week_result(state, week, players, league, build_context(date))
    if view is None:
        logger.info("No opponent known for week %s; no result to report", week)
        return
    outbox.send(report.result_text(view))
    png = _safe(snapshot.card_png, view, snapshot.PAGE, "result") or _safe(charts.result_chart, view)  # no browser: the chart
    if png:
        outbox.send_photo(png)
    if not view["finished"]:
        return  # a dry run's look at a week still in progress
    entry = state["results"].setdefault(str(week), {"opponent": view["opponent"]})
    entry["final"] = {"score": [round(x, 2) for x in view["final"]], "goalie_min": view["goalie_min"],
                      "at": now.isoformat(timespec="minutes"), "source": view["source"]}
    entry.pop("corrects", None)
    if view.get("value"):
        entry["value"] = view["value"]


def _week_schedule(week: int) -> dict[dt.date, list]:
    return {d: nhl_client.games_on(d) for d in weeks.days(week)}


@dataclass
class NextWeek:
    """The week after this one: the streamer horizon and the grid's second half."""
    week: int | None
    schedule: dict
    mine: matchup.TeamWeek | None


def next_week(week: int, players: list, wk: WeekInputs) -> NextWeek:
    if week >= weeks.LAST_WEEK:
        return NextWeek(None, {}, None)
    sched = _week_schedule(week + 1)
    return NextWeek(week + 1, sched, matchup.project(MY_TEAM, players, wk.ctx, sched, wk.lines, wk.starters, True))


def weeks_ahead(state: dict, league: dict, week: int, roster: list, wk: WeekInputs) -> list[matchup.WeekAhead]:
    """The next matchup.AHEAD_WEEKS weeks as my roster would play them against
    each week's opponent (the schedule in config/league.py; playoff weeks'
    only once named with /opp)."""
    out = []
    for w in range(week + 1, min(week + matchup.AHEAD_WEEKS, weeks.LAST_WEEK) + 1):
        sched = {d: games for d, games in wk.future.items() if weeks.week_of(d) == w}
        if not sched:
            break
        opponent = current_opponent(state, w)
        mine = matchup.project(MY_TEAM, roster, wk.ctx, sched, wk.lines, wk.starters, True)
        theirs = (matchup.project(opponent, teams.players(league, opponent), wk.ctx, sched, wk.lines, wk.starters,
                                  True) if opponent and teams.players(league, opponent) else None)
        out.append(matchup.week_ahead(w, sched, mine, theirs, opponent, w - week))
    return out


def add_candidates(wk: WeekInputs, nxt: NextWeek) -> list:
    """Free agents to judge: the best by their points over this week's days left
    and the next matchup.AHEAD_WEEKS (the days a move is valued on), including
    streamers whose games fall on nights my lineup has their slot open, this
    week and next (also scripts/explain_week.py)."""
    open_days = matchup.open_positions(wk.me) | (matchup.open_positions(nxt.mine) if nxt.mine else {})
    this = weeks.week_of(wk.days[0]) or 0
    ahead = {d: g for d, g in wk.future.items() if this < (weeks.week_of(d) or 0) <= this + matchup.AHEAD_WEEKS}
    return matchup.shortlist(wk.pool, wk.ctx, wk.schedule, wk.lines, wk.starters, wk.available_from,
                             open_days, wk.schedule | nxt.schedule, ahead)


def week_views(state: dict, players: list, league: dict, week: int, wk: WeekInputs, nxt: NextWeek,
               ranked: list, moves: list, plan: list = ()) -> dict:
    """The dashboard's schedule grid (this week and the next two: my best lineup
    each night as is and with the plan, the best streamer per position), the
    streaming schedule (every team, this week and the next two), the add budget
    and the breakout watch's list."""
    spans = [(week, current_opponent(state, week), wk.me, wk.them)]
    if nxt.week:
        opp = current_opponent(state, nxt.week)
        theirs = matchup.project(opp or "?", teams.players(league, opp) if opp else [], wk.ctx, nxt.schedule,
                                 wk.lines, wk.starters, True)
        spans.append((nxt.week, opp or "?", nxt.mine, theirs))
        if sched := third_schedule(wk, nxt):
            opp = current_opponent(state, nxt.week + 1)
            mine = matchup.project(MY_TEAM, players, wk.ctx, sched, wk.lines, wk.starters, True)
            theirs = matchup.project(opp or "?", teams.players(league, opp) if opp else [], wk.ctx, sched,
                                     wk.lines, wk.starters, True)
            spans.append((nxt.week + 1, opp or "?", mine, theirs))
    streams = matchup.streamers(players, ranked, wk.ctx, wk.schedule, nxt.schedule, wk.lines, wk.starters, wk.so_far,
                                wk.available_from, third_schedule(wk, nxt))
    plan_entries, after = plan_weeks(players, plan, wk, nxt)
    from bot import watch
    return {"schedule": report.schedule_view(players, spans, streams, moves, plan_entries, after),
            "streaming": streaming(state, players, plan, week, wk, nxt, after),
            "budget": report.budget_view(state["adds"], week), "watch": watch.watch_view(state, wk.ctx.today),
            "playoffs": report.playoff_view(wk.future, players),
            "season": _safe(rest_of_season, state, players, league, week, wk),
            "trades": (state.get("trade_market") or {}).get("latest")}


def season_weeks(state: dict, players: list, league: dict, week: int, wk: WeekInputs,
                 paths: dict | None = None) -> list[dict]:
    """Every week left, current rosters, no moves (report.rest_of_season_view's input):
    this week as the plan reads it (live), each later week against its opponent
    with the margin shrunk as the weeks ahead are (matchup.week_ahead), and each
    playoff week against every team I could meet there (`paths`, season.playoff_opponents:
    each with its odds), else the report.SEASON_CONTENDERS strongest other teams."""
    out = [{"week": week, "opponent": current_opponent(state, week), "win": matchup.win_prob(wk.me, wk.them),
            "me": wk.me, "them": wk.them, "days": len(wk.days), "live": True}]
    ranked = sorted((wk.season_strengths or wk.strengths or {}).items(), key=lambda kv: -kv[1][0])
    contenders = [t for t, _ in ranked if t != MY_TEAM and teams.players(league, t)][:report.SEASON_CONTENDERS]
    for w in range(week + 1, weeks.LAST_WEEK + 1):
        sched = {d: g for d, g in wk.future.items() if weeks.week_of(d) == w}
        if not sched:
            break
        mine = matchup.project(MY_TEAM, players, wk.ctx, sched, wk.lines, wk.starters, True)
        opponent = current_opponent(state, w)
        single = bool(opponent and teams.players(league, opponent))
        odds = (paths or {}).get(w, {}).get("opponents") or {}
        rivals = ([opponent] if single else [t for t in odds if teams.players(league, t)] or contenders)
        them = [matchup.project(t, teams.players(league, t), wk.ctx, sched, wk.lines, wk.starters, True) for t in rivals]
        wins = []
        for t, theirs in zip(rivals, them):
            a = matchup.week_ahead(w, sched, mine, theirs, t, w - week)
            wins.append(matchup._phi(a.margin / a.sd))
        entry = {"week": w, "opponent": opponent if single else None, "win": wins[0] if single else wins,
                 "me": mine, "them": them[0] if single else them, "days": len(sched)}
        if not single:
            entry["rivals"] = rivals
            if odds and set(rivals) <= set(odds):
                entry["odds"] = [odds[t] for t in rivals]
                entry["playing"] = paths[w]["playing"]
        out.append(entry)
    return out


def playoff_paths(state: dict, wk: WeekInputs, week: int) -> dict | None:
    """Whom I'd meet each playoff week (season.playoff_opponents), from the same
    inputs as the season odds (season_odds)."""
    return season.playoff_opponents(getattr(wk, "season_strengths", None) or wk.strengths, MY_TEAM, week,
                                    matchup.win_prob(wk.me, wk.them), (state.get("standings") or {}).get("teams"),
                                    pairs=state.get("league_weeks", {}).get(str(week), {}).get("pairs"))


def rest_of_season(state: dict, players: list, league: dict, week: int, wk: WeekInputs) -> dict:
    paths = _safe(playoff_paths, state, wk, week)
    entries = season_weeks(state, players, league, week, wk, paths)
    view = report.rest_of_season_view(entries)
    view["playoff_roster"] = _safe(report.playoff_roster_view, entries, players, TRADE_DEADLINE, wk.ctx.today)
    view["all_play"] = _safe(all_play_view, state, week)
    view["standings"] = _safe(standings_view, state, wk, week)
    return view


def standings_view(state: dict, wk: WeekInputs, week: int) -> dict | None:
    """The projected final standings (season.standings_table), from the same simulated
    seasons as the season odds (season_odds), and the week the standings they start from run through."""
    rows = season.standings_table(getattr(wk, "season_strengths", None) or wk.strengths, MY_TEAM, week,
                                  matchup.win_prob(wk.me, wk.them), (state.get("standings") or {}).get("teams"),
                                  pairs=state.get("league_weeks", {}).get(str(week), {}).get("pairs"))
    if rows is None:
        return None
    return {"through": (state.get("standings") or {}).get("week"), "week": week,
            "rows": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()} for r in rows]}


def all_play_view(state: dict, week: int) -> dict | None:
    """The all-play record (season.all_play) over the finished weeks whose every score
    the Standings screenshots give."""
    scores = season.weekly_scores(state.get("league_weeks", {}), state.get("results", {}), MY_TEAM)
    view = season.all_play({w: s for w, s in scores.items() if w < week}, MY_TEAM, state.get("results", {}))
    if view is not None:  # the record over every week, as the standings have it (all-play counts fewer)
        view["season_wins"] = ((state.get("standings") or {}).get("teams", {}).get(MY_TEAM) or {}).get("w")
    return view


def streaming(state: dict, players: list, plan: list, week: int, wk: WeekInputs, nxt: NextWeek,
              after: list) -> dict:
    """The dashboard's streaming schedule: every team's games this week and the
    next two against my open slots, with the plan's moves made (else my roster)."""
    mine = [after[0] if after else wk.me, (after[1] if after else None) or nxt.mine]
    spans = [(week, current_opponent(state, week), wk.schedule, mine[0])]
    if nxt.week:
        spans.append((nxt.week, current_opponent(state, nxt.week), nxt.schedule, mine[1]))
        if sched := third_schedule(wk, nxt):
            third = (after[2] if len(after) > 2 and after[2] else  # plan_weeks projected it with the plan made
                     matchup.project(MY_TEAM, plan_roster(players, plan, drops=True), wk.ctx, sched, wk.lines,
                                     wk.starters, True))
            spans.append((nxt.week + 1, current_opponent(state, nxt.week + 1), sched, third))
    return report.streaming_view(spans, wk.ctx.today)


def third_schedule(wk: WeekInputs, nxt: NextWeek) -> dict:
    """The NHL games of the week after next (wk.future holds the weeks ahead)."""
    return {d: g for d, g in wk.future.items() if weeks.week_of(d) == nxt.week + 1} if nxt.week else {}


def plan_roster(players: list, plan: list, drops: bool = False) -> list:
    """My roster with the plan's adds in (the lineup is solved each night).
    Their drops stay (plan_weeks leaves each from his day) unless `drops`."""
    roster = players
    for q in plan:
        roster = matchup._swap(roster, q.move.add, q.move.drop if drops else None, q.move.ir_slot or roster_mod.BENCH)
    return roster


def plan_weeks(players: list, plan: list, wk: WeekInputs, nxt: NextWeek) -> tuple[list[dict], list]:
    """My roster with the whole plan made, each move from its day (an add
    counts from then, his drop until then), projected over this week and the
    next two: each planned add's grid row, and the weeks for the grid's "with the plan"."""
    if not plan:
        return [], []
    roster, joins, leaves = plan_roster(players, plan), {}, {}
    for q in plan:
        m = q.move
        joins[m.add.id] = max(q.when, m.plays_from or q.when)
        if m.drop:
            leaves[m.drop.id] = joins[m.add.id]
    this_week = matchup.project(MY_TEAM, roster, wk.ctx, wk.schedule, wk.lines, wk.starters, joins=joins,
                                so_far=wk.so_far, leaves=leaves)
    next_week_ = (matchup.project(MY_TEAM, roster, wk.ctx, nxt.schedule, wk.lines, wk.starters, True, joins,
                                  leaves=leaves) if nxt.week else None)
    sched = third_schedule(wk, nxt)
    third = (matchup.project(MY_TEAM, roster, wk.ctx, sched, wk.lines, wk.starters, True, joins, leaves=leaves)
             if sched else None)
    entries = [{"move": q.move, "this_week": this_week, "next_week": next_week_, "third_week": third, "when": q.when}
               for q in plan]
    return entries, [this_week, next_week_, third]


DASHBOARD_MOVES = 60  # the move table's rows (the Board keeps every one)


def dashboard_data(b: dict, p: PlanMoves, views: dict | None, date: dt.date, changed: str,
                   forecast: dict | None = None) -> dict:
    """site/data.json: the Board's numbers plus the plan in the message's own
    words (bot/messages.py), so the dashboard, its Telegram card and the plan
    message can't disagree. `forecast`: the week's first plan (record_plan), for
    the race's line through the days already played."""
    wk = p.wk
    h = b["header"]
    weeks_shown = [{"week": b["week"], "opponent": b["opponent"], "win": h["win"],
                    "margin": round(matchup.margin(wk.me, wk.them), 1)}]
    weeks_shown += [{"week": w["week"], "opponent": w["opponent"], "win": w["win"],
                     "margin": w["margin"]} for w in h["ahead"]]
    # With the plan made: each week's odds plus what the planned moves add to them (each judged
    # with the earlier ones made, as the plan weighs them), for the dashboard's "with the plan".
    planned = [q.move for q in p.plan]
    gains = [sum(m.win_after - m.win_before for m in planned)] + [
        sum(m.ahead_wins[k] for m in planned if k < len(m.ahead_wins)) for k in range(len(weeks_shown) - 1)]
    for w, g in zip(weeks_shown, gains):
        w["win_plan"] = None if w["win"] is None else round(min(max(w["win"] + g, 0.0), 1.0), 4)
    return {
        "generated": b["at"], "date": b["date"], "week": b["week"], "opponent": b["opponent"], "days": b["days"],
        "header": h,
        "plan": messages.activation_items(p.activations, date) + messages.plan_items(p.plan, date),
        "plan_empty": messages.empty_text(wk.max_moves),
        "changed": changed,
        "this_week_line": messages.this_week_line(matchup.biggest_swing(p.ranked), p.plan,
                                                  wk.price if wk.max_moves else None, wk.max_moves),
        "weeks": weeks_shown,
        "moves": sorted(b["moves"], key=lambda r: -r["value"])[:DASHBOARD_MOVES],
        "teams": b.get("teams"), "players": b.get("players"), "games": b.get("games"),
        "race": getattr(wk, "banked", None),
        "forecast": ({k: forecast[k] for k in ("at", "so_far", "expected", "final", "by_day")}
                     if forecast and "by_day" in forecast else None),
        **(views or {}),
    }


def write_dashboard(data: dict, dry_run: bool) -> Path:
    """site/data.json for the dashboard (site/index.html), published to GitHub
    Pages by the workflow. A dry run writes it next to its charts instead,
    with a copy of the page, to preview locally."""
    folder = CHART_DIR if dry_run else SITE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    if dry_run:
        (folder / "index.html").write_bytes((SITE_DIR / "index.html").read_bytes())
    path = folder / "data.json"
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def patch_dashboard(fields: dict, dry_run: bool) -> None:
    """Update a few of data.json's fields between plan runs (the breakout
    watch's list); nothing before a plan run has written it."""
    path = (CHART_DIR if dry_run else SITE_DIR) / "data.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(fields)
        path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def player_details(p: PlanMoves, players: list, league: dict, opponent: str) -> dict:
    """The Board's breakdowns: both teams' rest of week player by player and by
    stat group, the per-game numbers of everyone on either roster and every
    add and drop the dashboard shows, and every team's games this week and the
    weeks ahead (engine/report.py)."""
    wk = p.wk
    them_roster = teams.players(league, opponent)
    shown = sorted(p.ranked, key=lambda m: -m.value)[:DASHBOARD_MOVES] + p.moves
    people = [(q, "me") for q in players] + [(q, "them") for q in them_roster]
    people += [(m.add, "fa") for m in shown] + [(m.drop, "me") for m in shown if m.drop]
    details = {}
    for q, owner in people:
        if q.id not in details:
            details[q.id] = report.player_view(q, wk.ctx, wk.lines, wk.starters, wk.schedule, owner, wk.future)
    week = weeks.week_of(wk.days[0])
    spans = [(week, wk.schedule)] + [
        (w, {d: g for d, g in wk.future.items() if weeks.week_of(d) == w})
        for w in range(week + 1, week + matchup.AHEAD_WEEKS + 1)]
    return {"teams": {"me": report.team_view(wk.me, players, wk.ctx),
                      "them": report.team_view(wk.them, them_roster, wk.ctx)},
            "players": details, "games": report.team_games(spans, wk.ctx.today)}


def save_board(p: PlanMoves, week: int, opponent: str, now: dt.datetime, date: dt.date,
               odds_note: tuple | None, dry_run: bool, changed: str = "", details: dict | None = None) -> dict:
    """The plan's Board (bot/board.py) to state/board.json (a dry run's next
    to its charts); returns it."""
    odds, note = odds_note or (None, "")
    b = board.build(p, week, opponent, now, date, odds, note, changed, details)
    board.save(b, CHART_DIR / "board.json" if dry_run else board.BOARD_FILE)
    return b


def plan_due(record: dict | None, date: dt.date, week: int) -> bool:
    """The plan goes out once at the start of a week and once from mid-week."""
    if record is None:
        return True
    return date >= weeks.midweek(week) and "midweek" not in record


def record_plan(state: dict, week: int, opponent: str, me: matchup.TeamWeek, them: matchup.TeamWeek,
                now: dt.datetime) -> None:
    """Log the plan's numbers for the week's result to be checked against:
    the first plan of the week, and the latest. The first keeps each night's
    projection too, and the final score as the odds read it: the dashboard's race
    draws it through the days already played."""
    plan = {"at": now.isoformat(timespec="minutes"),
            "expected": [round(me.expected, 2), round(them.expected, 2)],
            "so_far": [round(me.so_far, 2), round(them.so_far, 2)],
            "sd": [round(math.sqrt(me.variance), 2), round(math.sqrt(them.variance), 2)],
            "win": round(matchup.win_prob(me, them), 4)}
    entry = state["results"].setdefault(str(week), {"opponent": opponent})
    entry.setdefault("first", {**plan, "final": [round(x, 2) for x in matchup.final_scores(me, them)],
                               "by_day": [{d.isoformat(): round(v, 2) for d, v in sorted(t.by_day.items())}
                                          for t in (me, them)]})
    entry["last"] = plan


def record_drafted(state: dict, week: int, wk: WeekInputs) -> None:
    """The drafted roster's projected week at the week's first plan, next to
    mine: what the moves since the draft were forecast to add that week (the
    scoreboard, engine/scorecard.week_value)."""
    entry = state["results"].get(str(week), {})
    first = entry.get("first")
    if not first or "drafted" in first or first["at"] != entry["last"]["at"] or not state.get("draft_roster"):
        return  # only alongside the first plan: a later one has other days banked
    t = matchup.project(MY_TEAM, drafted_roster(state), wk.ctx, wk.schedule, wk.lines, wk.starters)
    first["drafted"] = round(t.expected, 2)


def record_league(state: dict, league: dict, week: int, opponent: str, wk: WeekInputs, now: dt.datetime) -> None:
    """Our projection of all 16 teams' weeks at the week's first plan, kept
    next to Yahoo's from All Matchups screenshots (league_weeks), so both can
    be checked against the results: 16 team-weeks a week, not 2."""
    entry = state["league_weeks"].setdefault(str(week), {"pairs": [], "scores": {}})
    if "ours" in entry:
        return
    projected = {MY_TEAM: wk.me, opponent: wk.them}
    for team in league["teams"]:
        if team not in projected:
            projected[team] = matchup.project(team, teams.players(league, team), wk.ctx, wk.schedule, wk.lines,
                                              wk.starters)
    through = teams.moves_through(league)
    entry["ours"] = {
        "at": now.isoformat(timespec="minutes"), "moves_through": through.isoformat() if through else None,
        "teams": {t: {"expected": round(w.expected, 2), "sd": round(math.sqrt(w.variance), 2),
                      "so_far": round(w.so_far, 2)} for t, w in projected.items()},
    }


def _plan_sent(state: dict, key: str, now: dt.datetime, midweek: bool) -> None:
    stamp = now.isoformat(timespec="minutes")
    record = state["weeks"].setdefault(key, {"sent": stamp})
    if midweek:
        record["midweek"] = stamp
    state["week_requested"] = False
    state["plan_check"] = False


def daily_plan_due(state: dict, now: dt.datetime) -> bool:
    """In the last half hour of Yahoo's day, and not yet sent for it."""
    yahoo = now.astimezone(YAHOO_TIME)
    rollover = dt.datetime.combine(yahoo.date() + dt.timedelta(days=1), dt.time(0), YAHOO_TIME)
    return rollover - now <= DAILY_PLAN_LEAD and state["daily_plan"] != yahoo.date().isoformat()


def weekly_step(state: dict, players: list, league: dict, now: dt.datetime, force: bool, outbox: Outbox,
                build_context=context.build) -> None:
    """The plan message: from noon local on the week's first day, again from
    noon on its Wednesday, every day before Yahoo's day turns, and whenever you send /week."""
    date = nhl_date(now)
    week = weeks.week_of(date)
    requested = state["week_requested"]
    daily = daily_plan_due(state, now)
    if week is None or not roster_mod.active(players):
        if requested:
            outbox.send("No roster yet." if not players else "No fantasy week in progress.")
        state["week_requested"] = False
        return
    key = str(week)
    if not (force or requested or daily):
        if not plan_due(state["weeks"].get(key), date, week) or briefing.quiet(now) \
                or now.astimezone(briefing.LOCAL).time() < WEEKLY_PLAN_TIME:
            return
    is_midweek = date >= weeks.midweek(week)
    opponent = current_opponent(state, week)
    if not opponent:
        outbox.send(f"Week {week} is a playoff week: who are you playing? Send /opp Team Name.")
        _plan_sent(state, key, now, is_midweek)  # asked once; /opp then /week brings the plan
        if daily:
            state["daily_plan"] = now.astimezone(YAHOO_TIME).date().isoformat()
        return
    run_plan(state, players, league, now, outbox, build_context, "full")
    # Only now: a run that fails before this (an NHL or DailyFaceoff outage) leaves
    # the plan due, so the next run sends it.
    _plan_sent(state, key, now, is_midweek)
    if daily:
        state["daily_plan"] = now.astimezone(YAHOO_TIME).date().isoformat()


def plan_check_step(state: dict, players: list, league: dict, now: dt.datetime, outbox: Outbox,
                    build_context=context.build) -> None:
    """The plan again between plan messages: right after a screenshot or a
    Taken or Skip tap (a reply either way), once an evening before the
    first puck, and on goalie news 19-22 local (bot/goalie_news.py) (a message
    only if the plan changed: an injury, a confirmed goalie, a player taken)."""
    date = nhl_date(now)
    week = weeks.week_of(date)
    if week is None or not roster_mod.active(players) or not current_opponent(state, week):
        state["plan_check"] = state["goalie_recheck"] = False
        return
    if state.get("plan_check"):
        run_plan(state, players, league, now, outbox, build_context, "check")
        state["plan_check"] = state["goalie_recheck"] = False
        return
    games = nhl_client.games_on(date)
    if state["goalie_recheck"]:
        run_plan(state, players, league, now, outbox, build_context, "quiet")
        state["goalie_recheck"] = False
        if games and now >= briefing.briefing_due(date, games[0].start):
            state["news_checked"] = date.isoformat()  # it was the evening's check too
        return
    if not games or state["news_checked"] == date.isoformat():
        return
    if now < briefing.briefing_due(date, games[0].start) or briefing.quiet(now) or now >= games[0].start:
        return
    record = state["weeks"].get(str(week), {})
    if any(record.get(k, "")[:10] == now.date().isoformat() for k in ("sent", "midweek")):
        return  # the plan went out today
    state["news_checked"] = date.isoformat()
    run_plan(state, players, league, now, outbox, build_context, "quiet")


@dataclass
class PlanMoves:
    """A week's add/drop search and its plan (engine/plan.py)."""
    wk: WeekInputs
    nxt: NextWeek
    ranked: list  # every move weighed, on today's roster
    plan: list  # plan.Planned: the moves to make and when, best first
    ir_moves: list  # IR moves the adds assume (each frees a spot)
    planned: list  # the roster with them made
    open_spots: int  # spots open before any IR move
    held: bool = False  # keepers that do nothing this week wait for the mid-week plan
    activations: list = field(default_factory=list)  # [(player back from IR, the drop that makes room)]

    @property
    def moves(self) -> list:
        return [p.move for p in self.plan]


def plan_moves(state: dict, players: list, league: dict, date: dt.date, week: int, opponent: str,
               build_context, extra_ids: set | frozenset = frozenset(), exclude: set | frozenset = frozenset(),
               now: dt.datetime | None = None) -> PlanMoves:
    """`extra_ids`: free agents to judge besides the shortlist (the plan's adds,
    explain_week --add); `exclude`: move keys not to plan (skipped); `now`: for Yahoo's lock."""
    wk = week_inputs(date, week, players, league, state, build_context, opponent, now)
    ir_moves = ir.moves(players, wk.lines)
    planned = ir.after(players, ir_moves)  # the adds assume the IR moves are made: a free spot each
    nxt = next_week(week, players, wk)
    candidates = add_candidates(wk, nxt)
    candidates += [p for p in wk.pool if p.id in extra_ids and p not in candidates]

    def costs(roster: list) -> dict[int, float]:
        return matchup.cut_costs(roster, wk.them, wk.ctx, wk.schedule, wk.lines, wk.starters, wk.future,
                                 wk.weeks_after, candidates, wk.so_far, wk.later_weight,
                                 weeks_ahead(state, league, week, roster, wk))

    # A player back from IR takes an active spot first: Yahoo allows no other move until he has one.
    planned, activations = activate_returns(planned, ir.returning(players, wk.lines), costs)
    wk.ahead = weeks_ahead(state, league, week, planned, wk)
    ranked = matchup.candidate_moves(planned, wk.them, candidates, wk.ctx, wk.schedule, wk.lines, wk.starters,
                                     wk.future, wk.weeks_after, wk.available_from, wk.so_far,
                                     wk.later_weight, wk.ahead)
    wk.price = add_price(week, wk)
    held = matchup.holds_keepers(date, week, matchup.win_prob(wk.me, wk.them))
    season_left = MAX_ADDS_PER_SEASON - wk.season_used - wk.max_moves
    monday_slots = min(MAX_ADDS_PER_WEEK, max(season_left, 0)) if week < weeks.LAST_WEEK else 0
    composed = plan_mod.search(planned, wk.them, candidates, wk.ctx, wk.schedule, wk.lines, wk.starters, wk.future,
                               wk.weeks_after, wk.price, wk.max_moves, date, wk.days[-1] + dt.timedelta(days=1),
                               weeks.midweek(week), held, wk.available_from, wk.so_far, wk.ahead,
                               monday_slots, exclude, ranked)
    composed = plan_mod.time_moves(composed, planned, wk.ctx, wk.schedule, nxt.schedule, wk.lines, wk.starters,
                                   wk.so_far, wk.days[-1] + dt.timedelta(days=1))

    def revalue(move, starter: str) -> float | None:
        """The move's value with `starter` confirmed in his team's net tonight."""
        confirmed = {**wk.starters, move.add.team: {"goalie_name": starter, "confirmed": True}}
        again = matchup.candidate_moves(planned, wk.them, candidates, wk.ctx, wk.schedule, wk.lines, confirmed,
                                        wk.future, wk.weeks_after, wk.available_from, wk.so_far,
                                        wk.later_weight, wk.ahead, only={move.add.id})
        return next((m.value for m in again if plan_mod.key(m) == plan_mod.key(move)), None)

    composed = plan_mod.starter_conditions(composed, ranked, revalue, partial(goalie_partner, wk.ctx), wk.starters,
                                           date, wk.schedule, wk.price)
    return PlanMoves(wk, nxt, ranked, composed, ir_moves, planned,
                     max(0, matchup.ACTIVE_SPOTS - len(roster_mod.active(players))), held, activations)


def goalie_partner(ctx, team: str, goalie_id: int) -> str:
    """The goalie who'd start for `team` if `goalie_id` doesn't: the most
    starts of the last 10 among the others."""
    recent = [pid for _, pid in ctx.team_starts.get(team, [])[-availability.RECENT_STARTS:] if pid != goalie_id]
    best = max(set(recent), key=recent.count, default=None)
    return dict(ctx.team_goalies(team)).get(best, "his partner")


def activate_returns(roster: list, back: list, costs) -> tuple[list, list]:
    """The roster with the players back from IR in active spots, each taking
    the spot of the active player cheapest to lose when the roster is full
    (`costs`: roster -> id -> cost, matchup.cut_costs: this week's nights, the
    next two weeks' against their opponents, later points; never a goalie
    below MIN_GOALIES); and the steps, [(player back, the drop or None)]. The
    plan's adds are built on it (until 2026-10-11 they assumed Celebrini still
    on IR+, and the plan dropped Lindell, the one his return had to cut; the
    cut was the lowest points a game until Nico asked for the schedule)."""
    roster, steps = list(roster), []
    for p in back:
        roster = [roster_mod.RosterPlayer(q.id, q.name, q.team, q.positions, roster_mod.BENCH if q.id == p.id else q.slot)
                  for q in roster]
        drop = None
        mine = roster_mod.active(roster)
        if len(mine) > matchup.ACTIVE_SPOTS:
            cost = costs(roster)
            goalies = sum(q.is_goalie for q in mine)
            # He can be the drop himself (Nico, 2026-12-18): Yahoo drops a player off IR like any other.
            drop = min((q for q in mine if not (q.is_goalie and goalies <= matchup.MIN_GOALIES)),
                       key=lambda q: cost.get(q.id, math.inf))
            roster = [q for q in roster if q.id != drop.id]
        steps.append((p, drop))
    return roster, steps


def skipped(state: dict, date: dt.date) -> set[str]:
    """Moves Nico skipped in the last week: not planned again."""
    since = (date - dt.timedelta(days=7)).isoformat()
    return {f"{d['add']}:{d.get('drop') or 0}" for d in state["decisions"]
            if d["type"] == "add" and d["decision"] == "skip" and d.get("add") and d["date"] >= since}


def _stored(p: plan_mod.Planned, old: dict | None) -> dict:
    m = p.move
    return {"key": p.key, "add": {"id": m.add.id, "name": m.add.name, "team": m.add.team,
                                  "positions": m.add.positions},
            "drop": {"id": m.drop.id, "name": m.drop.name} if m.drop else None,
            **({"ir_first": m.ir_first.moving()} if m.ir_first else {}),
            "when": p.when.isoformat(), "why": p.why, "value": round(m.value, 4),
            "rec_id": (old or {}).get("rec_id"), "message_id": (old or {}).get("message_id"),
            **({"if_starts": {"team": p.condition.team, "goalie": p.condition.goalie, "other": p.condition.other}}
               if p.condition else {})}


def run_plan(state: dict, players: list, league: dict, now: dt.datetime, outbox: Outbox, build_context,
             mode: str) -> PlanMoves:
    """Compose the plan, keep the one Nico has seen unless it must change
    (engine/plan.decide), and say what's needed. `mode`: "full" (the plan
    message), "check" (a screenshot or tap: the score, or the change),
    "quiet" (the evening: only a change)."""
    date = nhl_date(now)
    week = weeks.week_of(date)
    opponent = current_opponent(state, week)
    old = state.get("plan") or {}
    mine = {p.id for p in players}
    old_open = [o for o in old.get("moves", []) if o["add"]["id"] not in mine]  # the rest were made
    skips = skipped(state, date)
    # The plan's adds are always scored again, and so are the free agents the
    # breakout watch is asking about (bot/watch.py).
    p = plan_moves(state, players, league, date, week, opponent, build_context,
                   {o["add"]["id"] for o in old_open} | set(state.get("watch_score") or []), skips, now=now)
    wk = p.wk
    current = {plan_mod.key(m): m for m in p.ranked}
    pool = {x.id for x in wk.pool}
    problems = {}
    locks = getattr(getattr(wk, "ctx", None), "locked", None) or {}  # Yahoo's lock (week_inputs)
    for o in old_open:
        if o["key"] in skips:
            problems[o["key"]] = "you skipped it"
        elif o["add"]["id"] not in pool:
            problems[o["key"]] = "someone took him"
        elif o.get("drop") and o["drop"]["id"] not in mine:
            problems[o["key"]] = f"{o['drop']['name']} is no longer on your roster"
        elif o.get("drop") and (made_room := next((b for b, d in p.activations if d and d.id == o["drop"]["id"]),
                                                  None)):
            problems[o["key"]] = f"{o['drop']['name']} makes room for {made_room.name}, back from IR"
        elif o["when"] <= date.isoformat() and (who := next(
                (x["name"] for x in (o.get("drop"), o["add"]) if x and x["id"] in locks), None)):
            problems[o["key"]] = f"{who}'s game today has started, so it can't be made today (locked in Yahoo)"
        elif (c := o.get("if_starts")) and o["when"] == date.isoformat() and (
                s := wk.starters.get(c["team"]) or {}).get("confirmed") and \
                normalize_name(s["goalie_name"]) != normalize_name(c["goalie"]):
            # Made only if he started tonight (plan.starter_conditions): he doesn't.
            problems[o["key"]] = f"{s['goalie_name']} starts for {c['team']} tonight"
    verdict = plan_mod.decide(old_open, p.plan, current, problems, wk.price)
    if verdict.keep and old_open:
        dated = {q.key: q for q in p.plan}
        p.plan = sorted((dated.get(o["key"]) or plan_mod.Planned(current[o["key"]],
                                                                  max(date, dt.date.fromisoformat(o["when"]),
                                                                      current[o["key"]].plays_from or date),
                                                                  o.get("why", "now"))
                         for o in old_open), key=lambda q: q.when)
    by_key = {o["key"]: o for o in old_open}
    changed = verdict.reason if not verdict.keep and old_open else ""
    odds_note = _safe(season_odds, state, wk, week)
    details = _safe(player_details, p, players, league, opponent)
    b = _safe(save_board, p, week, opponent, now, date, odds_note, outbox.settings.dry_run, changed, details)
    if b:
        _safe(log_forecasts, state, b)
    views = _safe(week_views, state, p.planned, league, week, wk, p.nxt, p.ranked, p.moves, p.plan)
    data = _safe(dashboard_data, b, p, views, date, changed,
                 state["results"].get(str(week), {}).get("first")) if b else None
    if data:
        _safe(write_dashboard, data, outbox.settings.dry_run)

    if mode == "full":
        ir_text = ir.text(p.ir_moves, [])  # players back from IR are the plan's first step
        odds = odds_note[0] if odds_note else None
        outbox.send(messages.plan_text(
            week, opponent, wk.me, wk.them, p.plan, date, wk.max_moves, wk.season_used, wk.ahead,
            matchup.biggest_swing(p.ranked), wk.price if wk.max_moves else None, odds, wk.yahoo_projected,
            [f"Changed since the last plan: {changed}." if changed else "",
             messages.league_warning(teams.moves_through(league), teams.updated(league, opponent), date),
             ir_text], activations=p.activations, html=True), html=True)
        record_plan(state, week, opponent, wk.me, wk.them, now)
        _safe(record_league, state, league, week, opponent, wk, now)
        _safe(record_drafted, state, week, wk)
        png = _safe(snapshot.card_png, data) if data else None
        if png:
            outbox.send_photo(png, "Everything weighed: tap Dashboard.")
        elif views and (png := _safe(charts.schedule_chart, views["schedule"])):  # no browser: the old chart
            outbox.send_photo(png, "Schedule, this week and next. Everything weighed: tap Dashboard.")
    elif changed:
        outbox.send(messages.change_text(old_open, p.plan, changed, date, wk.max_moves, p.activations, html=True),
                    html=True)
    elif p.plan and not old_open:  # moves where there were none: say so before any card
        outbox.send(messages.new_plan_text(p.plan, date, wk.max_moves, *((wk.me, wk.them) if mode == "check" else ()),
                                           html=True), html=True)
    elif mode == "check":
        outbox.send(messages.score_text(wk.me, wk.them, p.plan, date, html=True), html=True)
    if not changed:  # a move made only if its goalie started tonight: he does, so go (once: then it's plain)
        for o in old_open:
            c = o.get("if_starts")
            s = (wk.starters.get(c["team"]) or {}) if c and o["when"] == date.isoformat() else {}
            if s.get("confirmed") and normalize_name(s["goalie_name"]) == normalize_name(c["goalie"]):
                outbox.send(messages.confirmed_text(o, html=True), html=True)
    if wk.live_check:  # one per screenshot day (a later plan the same day replaces it)
        entry = state["results"].setdefault(str(week), {"opponent": opponent})
        entry["live"] = [c for c in entry.get("live", []) if c["through"] != wk.live_check["through"]] + [wk.live_check]

    keys = {q.key for q in p.plan}
    label = ("Replaced: " + ("; ".join(messages.swap(q.move) for q in p.plan) or "no add"))[:60]
    for o in old_open:  # replaced cards lose their buttons (pending keeps them for the scorecard)
        if o["key"] not in keys and o.get("message_id"):
            outbox.mark(o["message_id"], label)
    if state.get("plan") is None:  # the first plan: the earlier system's cards this week are replaced
        for rec in state["pending"].values():
            if (rec["type"] == "add" and rec.get("message_id") and rec["date"] >= wk.days[0].isoformat()
                    and rec["add"]["id"] not in mine):  # a card whose add was made isn't replaced
                outbox.mark(rec["message_id"], label)
    stored = [_stored(q, by_key.get(q.key)) for q in p.plan]
    send_cards(state, p, stored, date, now, outbox, data)
    state["plan"] = {"week": week, "at": now.isoformat(timespec="minutes"), "moves": stored,
                     "activations": [{"back": b.id, "drop": d.id, "drop_name": d.name} for b, d in p.activations if d]}
    return p


def send_cards(state: dict, p: PlanMoves, stored: list[dict], date: dt.date, now: dt.datetime,
               outbox: Outbox, data: dict | None = None) -> None:
    """Each planned move due today as its own message with Done / Taken /
    Skip, once (`stored`: the plan as kept, its card's ids written back): the
    move's card (site/index.html?card=move, from the dashboard's `data`) with
    the words as its caption, or the words alone when it can't be drawn; and a
    "Why?" link to the move's sheet on the dashboard."""
    due = [(q, s) for q, s in zip(p.plan, stored) if q.when <= date]
    for i, (q, s) in enumerate(due):
        if s["rec_id"]:
            continue  # its card is out
        move = q.move
        rec_id = f"add-{date.isoformat()}-{now:%H%M}-{move.add.id}"  # unique even for two runs in a minute
        buttons = [("Done", f"done:{rec_id}"), ("Other drop", f"other:{rec_id}"), ("Taken", f"taken:{rec_id}"),
                   ("Skip", f"skip:{rec_id}")]
        if move.ir_slot:  # a stash drops nobody now
            buttons = [b for b in buttons if b[0] != "Other drop"]
        # An add without a drop fills a spot already open, else the next IR move's
        # (an IR stash fills his IR slot instead).
        k = sum(m.drop is None and not m.ir_slot and not m.ir_first
                for m in [d[0].move for d in due[:i]]) - p.open_spots
        opens = (move.ir_first if move.ir_first
                 else p.ir_moves[k] if move.drop is None and not move.ir_slot and 0 <= k < len(p.ir_moves)
                 else None)
        text = messages.card_text(q, date, matchup.move_text(move, opens.moving() if opens else None))
        links = [(messages.WHY_BUTTON, f"{telegram.dashboard_link()}#move={q.key}")]
        drawn = data and any(r["key"] == q.key for r in data.get("moves", []))
        png = _safe(snapshot.card_png, data, snapshot.PAGE, "move", q.key) if drawn else None
        message_id = (outbox.send_photo(png, text, buttons, html=True, links=links) if png
                      else outbox.send(text, buttons, html=True, links=links))
        s["rec_id"], s["message_id"] = rec_id, message_id
        state["pending"][rec_id] = {"type": "add", "date": date.isoformat(), "add": asdict(move.add),
                                    "drop": move.drop.id if move.drop else None,
                                    "drop_name": move.drop.name if move.drop else None, "message_id": message_id,
                                    "ir": ({str(opens.player.id): opens.slot}
                                           | ({str(opens.slide.id): "IR"} if opens.slide else {})) if opens
                                          else {str(move.ir_slide.id): "IR"} if move.ir_slide else {},
                                    "add_slot": move.ir_slot}
