"""This week's head-to-head matchup: both teams' expected points, your
chance of winning, the 3-goalie-game minimum, and the add/drops that help.

The goal is winning the week, not piling up points, so moves are judged by
what they do to P(win):
- Each team's rest-of-week total is its best lineup on each remaining game
  day (the opponent is assumed to set an optimal lineup every day).
- Points so far come from box scores, with the lineup a sensible manager
  would have set that day (best by projection). Yahoo's score can differ by
  the bench decisions actually made.
- Uncertainty: per-game variance is ~2.5 x xFP for skaters and ~21 per
  goalie start (2025-26 game logs), plus an allowance for model error.
  P(win) treats the point difference as normal.
- Missing the goalie minimum zeroes all goalie points, so they count only
  in proportion to the chance of reaching it.
- A move's value, in win probability, is this week's change in P(win) plus
  its later points times what a point is worth in a typical week. It is made
  when that beats the add's price (engine/addprice.py), which paces the 36
  adds, some kept back for the playoffs. Later points are the same
  whole-lineup projection run over every day left in the season (so an empty
  D slot or thin goalie depth counts), each day's gain times the odds the
  add is still mine then (engine/tenure.py: by where he'd sit on my roster)
  and the share of a gap that far ahead that shows up (tenure_horizon).
- A move that costs points this week, or a keeper that gains little this
  week, waits for next week's adds. Two goalies or three is judged by
  value too: each week's goalie minimum is priced, never less than two kept.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import math
from dataclasses import dataclass, field

from clients.dfo_lines import LineInfo
from clients.names import normalize_name
from clients.nhl_client import ScheduledGame
from config.league import (PLAYOFF_WEEKS, BENCH_SLOTS, GOALIE_WEIGHTS, MAX_ADDS_PER_SEASON, MAX_ADDS_PER_WEEK,
                           MIN_GOALIE_GAMES_PER_WEEK, REGULAR_SEASON_WEEKS, SKATER_WEIGHTS, STARTERS,
                           fantasy_points)
from engine import availability, ir, lineup, tenure
from engine.addprice import PLAYOFF_RESERVE, AddPrice
from league import weeks
from league.roster import BENCH, IR_SLOTS, RosterPlayer, active

SKATER_VARIANCE_PER_XFP = 2.5
GOALIE_START_VARIANCE = 21.0
TYPICAL_START_XFP = 8.8  # 2025-26 average points per goalie start
# A relief appearance counts toward the goalie minimum (Yahoo's goalie games
# are games played), so a finished day's lineup keeps him in a G slot over an
# empty one, behind a starter. Only the order matters: a judgment call.
RELIEF_SHARE = 0.5
MODEL_SD_SHARE = 0.08  # projection error, as a share of a team's rest-of-week points (a guess)

ACTIVE_SPOTS = sum(STARTERS.values()) + BENCH_SLOTS
# Projected margins between teams realize at 0.77 (2024-25) / 0.84 (2025-26)
# of their size (scripts/check_sigma.py, aged priors), the spread of results
# around them right (x0.94 / x0.97): P(win) reads the part still to play at
# the average, 0.80. Points already banked count in full.
MARGIN_REALIZES = 0.80
# Projected 1 or 2 weeks before (check_sigma --ahead): 0.76 / 0.74 a week
# before, 0.67 / 0.73 two weeks before, spread x0.97-1.03. The weeks ahead's
# margins are read at the averages.
MARGIN_REALIZES_AHEAD = {1: 0.75, 2: 0.70}
# A projected gap between two fringe skaters (ranks 120-450, the adds and
# drops) realizes at 1.02 this week, 0.95 next week and 0.89 the week after
# (scripts/check_gaps.py, 2024-25 / 2025-26 averaged, +/- 0.02); a move's gain
# in the weeks ahead is counted at that size. Weeks 3-6: 0.84, 7-20: ~0.75,
# which the long run's discount already covers (below).
GAP_REALIZES = {0: 1.0, 1: 0.95, 2: 0.89}
# The weeks after this one played out against their real opponents (Nico,
# 2026-10-09): a move's points there count by what they do to that week's P(win).
AHEAD_WEEKS = 2
# The rule to 2026-10-23 (the 6-week rate x the weeks left, the keep share, the
# streaming hold), kept for scripts/replay.py's reference variants and the
# simulations; the live plan uses tenure_horizon since (roadmap item 8).
# Injuries, role changes and later adds make a long-run edge worth less
# than it projects to. Calibration alone takes ~0.75-0.84 of it out to 20
# weeks (check_gaps); the rest of the 0.5 is for swaps that end the hold early
# (a judgment call). Replayed (scripts/replay.py, 2025-26, 2026-10-11): 0.35
# instead +0.05 wins a season (+/- 0.04), no difference.
LONG_RUN_DISCOUNT = 0.5
# The long run is judged on the weeks after this one: averaged over 6 (one
# week's schedule swings a swap by 5-10 pts; 2 weeks times the season turned
# that noise into "-55 pts", 2026-10-01), while the add rule's "pays off soon"
# test and streaming use the next 2 (STREAM_WEEKS) as scheduled.
LONG_RUN_WEEKS = 6
STREAM_WEEKS = 2
# My streaming spots: the skaters closest to what waivers offer at their
# position. A player added into one is swapped out again within the time it
# takes the add pace to cycle the spots (3 spots at ~1.3 adds a week: ~2.3
# weeks, see hold_weeks), so the swap is credited its scheduled gain over that
# hold only, never the season (Nico, 2026-10-01). Replayed (scripts/replay.py,
# 2025-26, 2026-10-11): 2, 4 or 5 spots -0.07 / +0.08 / -0.05 wins a season
# vs 3 (+/- 0.13): no difference, so 3 stays.
STREAMING_SPOTS = 3
# Plus a third goalie, when I carry one: he's swapped goalie for goalie like
# any streaming spot. Two goalies are both core (the minimum rests on them).
GOALIE_STREAMING_SPOTS = 1
# Between a streaming spot and a keeper, a skater swap's later points are a
# blend (keep_share, Nico 2026-10-11): the season's share grows from 0 at the
# streaming line (my 3rd skater from waiver level) to 1 at KEEP_RAMP points a
# game above it, judged on the lower of the add and the drop (the swap lasts
# until either would be streamed). It replaced an on/off switch: Samuelsson,
# 0.003 a game above the line, was credited 22 weeks and McBain on it 3. The
# width: 1.0 makes Scheifele and Tuch keepers, Larsson 42%. Replayed
# (scripts/replay.py, 2025-26, 2026-10-11): 0.5 / 2.0 -0.07 / +0.03 wins a
# season vs 1.0 (+/- 0.07), the old switch +0.00 (+/- 0.12): the width doesn't
# matter. Counting every swap the season was +0.24 (+/- 0.13, +1.5 pts a
# week), every swap only the hold -0.11 (+/- 0.08): no sign later points weigh
# too much.
KEEP_RAMP = 1.0
REPLACEMENT_SAMPLE = 3  # free agents averaged for a position's replacement level
# Drops tried: your lowest long-run players per group (forwards, D, goalies).
# Per group, because per-player value ranks D low (fewer points a game), so a
# plain bottom 4 was mostly D and never tried a weak forward (Schenn, 2026-10-01).
DROPS_PER_GROUP = 2
# Every goalie of mine is tried as a drop, not only the 2 cheapest to lose
# (bug fix, Nico 2026-12-07): the ranking counts his games from today, so a
# goalie starting tonight looked costly though the swap is timed after his
# start (`plan.time_moves`). Meriläinen (VAN, starting tonight) fell out for
# Vejmelka and Knight, and Woll for Meriläinen was never scored. A roster has
# 2-3 goalies, so this costs a move or two per add.
ALL_GOALIE_DROPS = True
# Plus my most-benched skater: a good player behind better ones at his
# position (Pinto, the third C-only center, Nico 2026-10-15) costs little to
# lose, but his long-run value kept him out of the 2 cheapest forwards, so
# swapping him for a D or a wing was never tried. Tried when at least this
# share of his long-run points sit on the bench (judgment call; it only
# widens the search, every move still meets the add price).
BENCHED_SHARE = 0.25
# Two goalies or three is judged by value (Nico, 2026-10-02): the projection
# prices each week's goalie minimum and a goalie lost for the week
# (availability.GOALIE_KEEP), so a third goalie is kept, dropped or added like
# any other move. Below two, the minimum (3 starts a week) is out of reach.
MIN_GOALIES = 2
# Free agents shortlisted per position (so an empty D slot finds a D) by
# their points over the days a move is valued on (this week's left and the
# next AHEAD_WEEKS: `shortlist`'s `ahead_schedule`), plus a few by long-run value.
# This week's days alone filled a weekend's shortlist with the teams playing
# twice (2026-11-07: 31 of 63 from five teams) while Olivier, idle that
# weekend and the best move on Thursday, was never scored.
POOL_PER_POSITION = 8
POOL_LONG_TERM_PER_POSITION = 3
# Plus a few per skater position by schedule fit: points on the nights my best
# lineup leaves that slot open, this week and next (streamers).
POOL_FIT_PER_POSITION = 4
STREAMER_POSITIONS = ("C", "LW", "RW", "D", "G")  # a goalie fits the nights a G slot is open
STREAMERS_SHOWN = 6  # the dashboard's "could stream" rows, by win-pts (display only)
# Injured free agents weighed as IR stashes (straight into an empty IR or IR+
# slot, Yahoo allows it): the best few by season value (a judgment call).
STASH_CANDIDATES = 6
# Display only: the smallest win-odds lift worth naming as "the biggest swing".
# Whether a move is worth an add is engine/addprice.py's call.
MIN_WIN_GAIN = 0.02
# A long-run upgrade that costs points this week can wait for a week where it doesn't.
# Such a swap is valued as made after the drop's games instead: on the day after
# one of them this week if that costs at most this, else next Monday with
# Monday's adds (`Move.monday`). Until 2026-11-07 it was left out, so a keeper
# whose team was idle while the drop played (Olivier for McBain on a weekend)
# was never weighed at all.
MAX_WEEK_COST = 1.0
# A keeper that gains less than this this week can wait for next week's adds
# (they reset Monday): this week's go to moves that pay this week. Same idea as
# MAX_WEEK_COST; the risk is someone claiming him meanwhile (Nico, 2026-10-01).
KEEPER_WAITS_BELOW = 1.0
KEEPER_LONG_RUN = 5.0  # long-run points above which an add is called a keeper, not a streamer (wording only)
# A week this lopsided is called decided in the messages ("save your adds").
# The add price needs no cut-off: an add barely moves a decided week's odds.
CONCEDE_BELOW = 0.10
COAST_ABOVE = 0.90
# Within this of 50% the week is called even, not "ahead" or "behind" (wording
# only, a judgment call): "ahead (50%), 0 points up" read as a contradiction.
EVEN_WITHIN = 0.03
# Free agents are everyone not on a known roster, so league moves unseen for
# this long make suggestions go stale: the plan asks for Transactions
# screenshots, as it does when the opponent's roster is this old (a judgment
# call; Nico sends them weekly).
LEAGUE_MOVES_STALE_DAYS = 2


@dataclass
class TeamWeek:
    name: str
    so_far: float  # points in the week's finished games
    expected: float  # whole week: so far + rest of week
    variance: float
    player_games: int  # lineup games left this week
    goalie_games_so_far: int
    goalie_starts_left: float  # expected
    goalie_min_prob: float  # chance of reaching MIN_GOALIE_GAMES_PER_WEEK
    # Each remaining day: expected points, and who plays in the best lineup
    # (player id -> (slot or BN, start probability; a skater's: his odds to play)).
    by_day: dict[dt.date, float] = field(default_factory=dict)
    lineups: dict[dt.date, dict[int, tuple[str, float]]] = field(default_factory=dict)
    # Each player's part of the rest of the week (the dashboard's breakdown):
    # id -> (expected points in the lineup, lineup games (goalies: expected
    # starts), points his games on the bench would have scored). Goalies' before
    # the minimum; `goalie_lost` is what the minimum costs in expectation.
    by_player: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    goalie_lost: float = 0.0


@dataclass
class Move:
    add: RosterPlayer
    drop: RosterPlayer | None  # None when there's an open roster spot
    week_gain: float
    long_term: float  # later points: each day's gain x P(still mine) x how gaps realize (tenure_horizon)
    next_weeks: float  # gain over the two weeks after this one, undiscounted
    games: int  # the added player's games left this week
    win_before: float
    win_after: float
    later_weight: float = 0.0  # win probability per later point (addprice.later_weight)
    plays_from: dt.date | None = None  # on waivers: the first day a claim of him plays
    # plays_from is set by Yahoo's lock, not waivers: the drop (or the add) has a game
    # today that has started, so the move can't be made before tomorrow.
    locked: str = ""  # whose game it was (the drop's first)
    monday: bool = False  # made next Monday (with Monday's adds) so the drop's games this week count
    ir_slot: str | None = None  # an injured add stashed straight into this empty IR slot (no drop now)
    later_drop: RosterPlayer | None = None  # a stash's drop once he's back: the cheapest to lose
    ir_slide: RosterPlayer | None = None  # an IR+ stash's room: this IR player in IR+ moves to IR first
    # The IR move that opens this add's spot, made with it: a day-to-day player of mine to IR+
    # (ir.dtd_options, Nico 2026-12-18). Valued against the roster as it is, his games lost included.
    ir_first: "ir.IrMove | None" = None
    # The weeks after this one (AHEAD_WEEKS), against their real opponents:
    # the change in each one's P(win), and the gain counted (realized size, points).
    ahead_wins: tuple[float, ...] = ()
    ahead_pts: float = 0.0
    ahead_week_pts: tuple[float, ...] = ()  # ahead_pts week by week
    held: bool = False  # a stream: under STREAM_BELOW likely still mine 6 weeks on
    keep: float = 1.0  # P(the add still mine 6 weeks on), engine/tenure.py (1: a player cut, or no curve)
    bin: str = ""  # where the add would sit on my roster (tenure's bin)
    # An add into a spot an injured player's IR move opened: who takes it back
    # (his later points count until then, see ir_crunch).
    until_back: str = ""
    # The add's nights as the move would play them (display only, the dashboard's move sheet):
    # date -> (slot or BN, start probability), this week and the weeks ahead, from the
    # lineups solved to value the move.
    nights: dict[dt.date, tuple[str, float]] = field(default_factory=dict, repr=False, compare=False)

    @property
    def later_value(self) -> float:
        return self.later_weight * self.long_term

    @property
    def value(self) -> float:
        """The win probability the move buys: this week's, the next weeks'
        against their opponents, plus later points'."""
        return self.win_after - self.win_before + sum(self.ahead_wins) + self.later_value


@dataclass
class WeekAhead:
    """A week after this one as my current roster would play it: its days, my
    margin over that week's opponent as it realizes (MARGIN_REALIZES_AHEAD), and the
    margin's spread. `margin` is None when the opponent isn't known (playoffs):
    then a point counts at a typical week's worth (later_weight)."""
    week: int
    days: frozenset
    margin: float | None
    sd: float
    opponent: str | None = None


def week_ahead(week: int, schedule: dict[dt.date, list[ScheduledGame]], me: TeamWeek, them: TeamWeek | None,
               opponent: str | None = None, weeks_out: int = 1) -> WeekAhead:
    """From both teams' projections of that week (long run: durability in),
    made `weeks_out` weeks before it."""
    if them is None:
        return WeekAhead(week, frozenset(schedule), None, math.sqrt(me.variance), opponent)
    shrink = MARGIN_REALIZES_AHEAD.get(weeks_out, min(MARGIN_REALIZES_AHEAD.values()))
    return WeekAhead(week, frozenset(schedule), shrink * (me.expected - them.expected),
                     math.sqrt(me.variance + them.variance) or 1.0, opponent)


def _position(p: RosterPlayer) -> str:
    return "D" if p.positions == ["D"] else "C"


def _game_of(games: list[ScheduledGame]) -> dict[str, ScheduledGame]:
    out = {}
    for g in games:
        out[g.home] = out[g.away] = g
    return out


def own_starts(pid: int, team: str, ctx, info: LineInfo | None) -> list | None:
    """availability.start_share's `own_starts` (ModelContext.own_starts) for a goalie on
    DFO's chart, dressed or injured; None (all his team's starts) for one who isn't, in
    the minors most likely, and on a context without them."""
    here = info is not None and (info.goalie_depth or availability._injured(info) or availability._sidelined_dtd(info))
    return ctx.own_starts(pid, team) if here and hasattr(ctx, "own_starts") else None


def goalie_absences(p, ctx, team_lines: dict, date: dt.date) -> tuple[float, float, float]:
    """(absent, rivals, back) for his start share on `date`: his injured teammates'
    starts, his healthy teammates' shares, and the starts the injured ones make
    themselves if back (availability.absences). Nothing
    while ABSENT_TO_TEAMMATES is 0. Cached on the context per goalie and day."""
    if not availability.ABSENT_TO_TEAMMATES or not hasattr(ctx, "team_goalies"):
        return 0.0, 0.0, 0.0
    cache = ctx.__dict__.setdefault("_absences", {})
    key = (p.id, p.team, date)
    if key not in cache:
        team_starts = ctx.team_starts.get(p.team, [])
        mates = [(pid, team_lines.get(normalize_name(name)), ctx.goalie_missed(pid, p.team))
                 for pid, name in ctx.team_goalies(p.team)]

        def share_of(pid, info):
            return availability.start_share(pid, date, info, team_starts, ctx.prior_start_share(pid),
                                            own_starts=own_starts(pid, p.team, ctx, info))

        cache[key] = availability.absences(p.id, date, (date - ctx.today).days, mates, team_starts, share_of)
    return cache[key]


def goalie_mates(p, ctx, team_lines: dict, date: dt.date) -> dict[int, float]:
    """His healthy teammates' start shares on `date` by id (availability.goalie's
    `mates`): who takes the night after a teammate started when his team has 3+
    goalies. An injured teammate counts by the starts he's expected to make himself
    that day. Empty without team rosters (a context without them). Cached."""
    if not hasattr(ctx, "team_goalies"):
        return {}
    cache = ctx.__dict__.setdefault("_mates", {})
    key = (p.id, p.team, date)
    if key not in cache:
        team_starts, healthy, hurt = ctx.team_starts.get(p.team, []), {}, {}
        for pid, name in dict(ctx.team_goalies(p.team)).items() | {(p.id, p.name)}:
            info = team_lines.get(normalize_name(name))
            if availability._injured(info) or availability._sidelined_dtd(info):
                hurt[pid] = availability.goalie(pid, name, date, info, None, team_starts, ctx.prior_start_share(pid),
                                                (date - ctx.today).days, missed=ctx.goalie_missed(pid, p.team),
                                                own_starts=own_starts(pid, p.team, ctx, info)).prob
            else:
                healthy[pid] = availability.start_share(pid, date, info, team_starts, ctx.prior_start_share(pid),
                                                        own_starts=own_starts(pid, p.team, ctx, info))
        back, total = min(sum(hurt.values()), 1.0), sum(healthy.values())
        scale = min(1.0, (1 - back) / total) if back and total else 1.0
        cache[key] = ({pid: s * scale for pid, s in healthy.items() if pid != p.id}
                      | {pid: s for pid, s in hurt.items() if s and pid != p.id})
    return cache[key]


def goalie_form(p, ctx, team_lines: dict, date: dt.date, games: int) -> tuple | None:
    """availability.goalie's `form`: (his own record, his odds `games` team
    games ahead, his healthy teammates' (share, odds)); each counts with a
    start in his team's last 10 (scripts/fit_goalie_form.py). None without
    records (a context without them). Cached on the context."""
    forms = getattr(ctx, "start_forms", None)
    if not forms:
        return None
    cache = ctx.__dict__.setdefault("_forms", {})
    key = (p.id, p.team, date, games)
    if key not in cache:
        team_starts = ctx.team_starts.get(p.team, [])
        recent = {pid for _, pid in team_starts[-availability.RECENT_STARTS:]}

        def own(pid):
            team, form = forms.get(pid, (None, None))
            return form if team == p.team and pid in recent else None

        mine, mates = own(p.id), []
        if mine:
            for pid, name in ctx.team_goalies(p.team):
                info = team_lines.get(normalize_name(name))
                if pid == p.id or own(pid) is None or availability._injured(info) or availability._sidelined_dtd(info):
                    continue
                mates.append((availability.start_share(pid, date, info, team_starts, ctx.prior_start_share(pid),
                                                       own_starts=own_starts(pid, p.team, ctx, info)),
                              availability.form_odds(own(pid), games)))
        cache[key] = (mine, availability.form_odds(mine, games), mates)
    return cache[key]


def _start_odds(p, ctx, date, team_lines: dict, starters: dict, next_game: bool) -> availability.Availability:
    """A goalie's odds to start his team's game on `date` (availability.goalie), whoever starts the day before."""
    info, days_ahead = team_lines.get(normalize_name(p.name)), (date - ctx.today).days
    absent, rivals, back = goalie_absences(p, ctx, team_lines, date)
    # How long he's been out sets his own return, as for his teammates' share of his starts (bug fix
    # 2026-12-10: without it an injured goalie came back on the 1-2 game curve however long he'd been out).
    missed = ctx.goalie_missed(p.id, p.team) if hasattr(ctx, "goalie_missed") else 0
    return availability.goalie(p.id, p.name, date, info, starters.get(p.team) if date == ctx.today else None,
                               ctx.team_starts.get(p.team, []), ctx.prior_start_share(p.id), days_ahead,
                               ctx.last_results.get(p.team) if next_game else None, absent, rivals,
                               missed=missed,
                               form=goalie_form(p, ctx, team_lines, date, availability.games_ahead(days_ahead, next_game)),
                               mates=goalie_mates(p, ctx, team_lines, date),
                               own_starts=own_starts(p.id, p.team, ctx, info), returned=back)


def _tonight_pick(team: str, date: dt.date, ctx, starters: dict) -> tuple | None:
    """DFO's starter for `team` when `date` is today, as a cache key (a plan run also values other picks)."""
    pick = starters.get(team) if date == ctx.today else None
    return (pick["goalie_name"], pick["confirmed"]) if pick else None


def _first_night(p, ctx, date: dt.date, team_lines: dict, starters: dict, next_game: bool,
                 mates: dict[int, float]) -> tuple[float, dict[int, float]] | None:
    """availability.second_of_back_to_back's `first`: his and his healthy teammates' odds on
    `date`, the first night. None without teammates. Cached on the context per goalie."""
    if not mates:
        return None
    cache = ctx.__dict__.setdefault("_first_nights", {})

    def odds(q) -> float:
        key = (q.id, q.team, date, next_game, _tonight_pick(q.team, date, ctx, starters))
        if key not in cache:
            cache[key] = _start_odds(q, ctx, date, team_lines, starters, next_game).prob
        return cache[key]

    names = dict(ctx.team_goalies(p.team))
    return odds(p), {pid: odds(RosterPlayer(pid, names[pid], p.team, ["G"])) for pid in mates}


def _player_day(p, ctx, date, game, played_yesterday, lines, starters,
                long_run: bool = False, next_game: bool = False,
                next_was_yesterday: bool = False) -> tuple[float, float, float]:
    """(expected points, variance, start probability) for one game. Goalies'
    start probability counts toward the minimum; a skater's is his odds to play
    (his status that day, before durability), which only the lineup shown reads
    (LIKELY_OUT).
    `long_run` also discounts skaters by their projected games played, which
    today's injury report can't show for games weeks away. `next_game`: his
    team's first game from today (each goalie's own last start moves it most);
    `next_was_yesterday`: that was the day before, a back-to-back's first night."""
    team_lines = lines.get(p.team, {})
    info = team_lines.get(normalize_name(p.name))
    days_ahead = (date - ctx.today).days
    if p.is_goalie:
        team_starts, prior = ctx.team_starts.get(p.team, []), ctx.prior_start_share(p.id)
        absent, rivals, back = goalie_absences(p, ctx, team_lines, date)
        mates = goalie_mates(p, ctx, team_lines, date)
        avail = _start_odds(p, ctx, date, team_lines, starters, next_game)
        prob = avail.prob
        if date > ctx.today and played_yesterday and prob and avail.note not in ("IR", "out"):
            # Who starts the night before isn't known yet: its odds are carried into this one.
            prob = availability.second_of_back_to_back(
                availability.start_share(p.id, date, info, team_starts, prior, absent, rivals, back,
                                         own_starts(p.id, p.team, ctx, info)), mates,
                _first_night(p, ctx, date - dt.timedelta(days=1), team_lines, starters, next_was_yesterday, mates))
        home = game.home == p.team
        x = ctx.goalie_start(p.id, p.team, game.away if home else game.home, home)["xfp"]
        return prob * x, prob * (GOALIE_START_VARIANCE + x * x) - (prob * x) ** 2, prob
    x = ctx.skater(p.id, _position(p)).xfp
    status = availability.skater(info, bool(team_lines))
    if days_ahead and status.prob < availability.HEALTHY_PLAY:  # how long he's been out sets his return
        status = availability.skater(info, bool(team_lines), days_ahead, ctx.games_missed(p.id, p.team), ctx.today)
    prob = status.prob
    plays = prob
    if long_run:
        prob *= durability(ctx, p, x)
    return prob * x, prob * (SKATER_VARIANCE_PER_XFP * x + x * x) - (prob * x) ** 2, plays


def _player_day_cached(p, ctx, date, game, played_yesterday, lines, starters, long_run, next_game,
                       next_was_yesterday=False):
    """_player_day, kept per context for the long run's days (every trial roster
    asks for the same players' same days; the whole season's are ~150 a plan run)."""
    if not long_run:
        return _player_day(p, ctx, date, game, played_yesterday, lines, starters, long_run, next_game,
                           next_was_yesterday)
    cache = ctx.__dict__.setdefault("_long_run_days", {})
    key = (p.id, p.team, tuple(p.positions), date, played_yesterday, next_game, id(lines), next_was_yesterday,
           _tonight_pick(p.team, date - dt.timedelta(days=1), ctx, starters) if p.is_goalie else None)
    if key not in cache:
        cache[key] = _player_day(p, ctx, date, game, played_yesterday, lines, starters, long_run, next_game,
                                 next_was_yesterday)
    return cache[key]


def durability(ctx, p: RosterPlayer, x: float) -> float:
    """The share of his long-run points a team keeps given the games he's
    projected to miss (ctx.durability: DFO's projected games played). A missed
    game is filled from free agents (IR, or a drop and a streamer: Nico,
    2026-10-09), so it costs only his edge over a replacement-level player at
    his position (ctx.replacement_xfp, set by the weekly plan): a fringe
    player's durability barely matters, a star's does. Without a replacement
    level, his whole projection (as before). Untested: DFO's projected games
    played aren't archived for past seasons."""
    dur = ctx.durability(p.id)
    repl = (getattr(ctx, "replacement_xfp", None) or {}).get(_position(p))
    if repl is None or x <= 0 or dur >= 1.0:
        return dur
    return 1.0 - (1.0 - dur) * max(0.0, x - repl) / x


def _at_least(probs: list[float], so_far: int, need: int) -> float:
    """P(so_far + number of successes >= need), independent Bernoullis."""
    dist = [1.0]
    for p in probs:
        dist = [(dist[k] if k < len(dist) else 0.0) * (1 - p) + (dist[k - 1] * p if k else 0.0)
                for k in range(len(dist) + 1)]
    return sum(q for k, q in enumerate(dist) if so_far + k >= need)


def _goalie_night(playing: list[tuple[tuple[float, float, float], int]], slots: int):
    """One night's goalies as the lineup is set: whoever is confirmed to start
    fills the G slots, best first, so a third goalie counts when one of the two
    best sits (Nico sets his lineup in the evening, after the confirmations;
    2026-12-08: the top two by expected points alone said 79% for this week's
    minimum, 94% with the third filling in, and weeks 3-10 made 48 starts that
    counted where the plans' Mondays said 43). `playing`: ((mean, variance, P(start)),
    id) per goalie with a game. Returns (P(0..slots starts counted), expected
    points, variance, {id: (expected points counted, P(counted))}), exact over
    who starts (2^n, n at most ~4)."""
    starts = []
    for (m, _v, prob), pid in playing:
        x = m / prob if prob > 0 else 0.0
        starts.append((x, prob, pid))
    starts.sort(key=lambda t: -t[0])
    dist = [0.0] * (slots + 1)
    mean = second = 0.0
    credit = {pid: [0.0, 0.0] for _x, _p, pid in starts}
    n = len(starts)
    for mask in range(1 << n):
        q = 1.0
        for i, (_x, prob, _pid) in enumerate(starts):
            q *= prob if mask >> i & 1 else 1 - prob
        if q == 0.0:
            continue
        counted = [starts[i] for i in range(n) if mask >> i & 1][:slots]
        dist[len(counted)] += q
        total = sum(x for x, _p, _pid in counted)
        mean += q * total
        second += q * (total * total + GOALIE_START_VARIANCE * len(counted))
        for x, _p, pid in counted:
            credit[pid][0] += q * x
            credit[pid][1] += q
    return dist, mean, second - mean * mean, {pid: tuple(c) for pid, c in credit.items()}


def _at_least_nights(nights: list[list[float]], so_far: int, need: int) -> float:
    """P(so_far + the starts counted over the nights >= need), each night's
    distribution of starts counted (`_goalie_night`) independent of the others."""
    dist = [1.0]
    for night in nights:
        out = [0.0] * (len(dist) + len(night) - 1)
        for i, a in enumerate(dist):
            for j, b in enumerate(night):
                out[i + j] += a * b
        dist = out
    return sum(q for k, q in enumerate(dist) if so_far + k >= need)


def _so_far(roster, ctx, days, history: dict[dt.date, list[RosterPlayer]] | None = None) -> tuple[float, float, int]:
    """(skater points, goalie points, goalie games) in finished games this
    week, scoring each day with that day's roster from `history` (else today's)."""
    skater_pts = goalie_pts = 0.0
    goalie_games = 0
    for date in (d for d in days if d < ctx.today):
        played = {}
        for p in (history or {}).get(date, roster):
            logs = ctx.goalie_games if p.is_goalie else ctx.skater_games
            game = next((g for g in logs.get(p.id, []) if g.date == date), None)
            if game:
                played[p.id] = (p, game)
        candidates = [
            lineup.Candidate(pid, tuple(p.positions),
                             TYPICAL_START_XFP * (1.0 if game.started else RELIEF_SHARE) if p.is_goalie else ctx.skater(pid, _position(p)).xfp)
            for pid, (p, game) in played.items()
        ]
        for pid, slot in lineup.optimize(candidates).items():
            if slot == BENCH:
                continue
            p, game = played[pid]
            if p.is_goalie:
                goalie_pts += fantasy_points(game.stats, GOALIE_WEIGHTS)
                goalie_games += 1
            else:
                skater_pts += fantasy_points(game.stats, SKATER_WEIGHTS)
    return skater_pts, goalie_pts, goalie_games


def project(name: str, roster: list[RosterPlayer], ctx, schedule: dict[dt.date, list[ScheduledGame]],
            lines: dict[str, dict[str, LineInfo]], starters: dict[str, dict], long_run: bool = False,
            joins: dict[int, dt.date] | None = None, so_far: tuple[float, float, int] | None = None,
            leaves: dict[int, dt.date] | None = None) -> TeamWeek:
    """The team's week. `schedule` has every day of the fantasy week; days
    before ctx.today are scored from box scores, the rest projected.
    `joins` holds players who only count from a date on (a waiver claim),
    `leaves` players who count only before one (that claim's drop).
    `so_far` (skater points, goalie points, goalie games) replaces the box
    scores: a trial roster keeps the points the real one banked, since an
    added player's earlier games never count for you.
    A schedule spanning several fantasy weeks (the long run) is projected week
    by week and summed: the goalie minimum holds for each week, not the span."""
    by_week: dict[int | None, dict] = {}
    for d in sorted(schedule):
        by_week.setdefault(weeks.week_of(d), {})[d] = schedule[d]
    if len(by_week) > 1:
        parts = [_project_week(name, roster, ctx, part, lines, starters, long_run, joins, so_far if i == 0 else None,
                               leaves)
                 for i, part in enumerate(by_week.values())]
        return TeamWeek(
            name=name, so_far=parts[0].so_far, expected=sum(p.expected for p in parts),
            variance=sum(p.variance for p in parts), player_games=sum(p.player_games for p in parts),
            goalie_games_so_far=parts[0].goalie_games_so_far,
            goalie_starts_left=sum(p.goalie_starts_left for p in parts),
            goalie_min_prob=min(p.goalie_min_prob for p in parts),  # the riskiest week
            by_day={d: v for p in parts for d, v in p.by_day.items()},
            lineups={d: v for p in parts for d, v in p.lineups.items()},
            by_player={pid: tuple(sum(p.by_player.get(pid, (0.0,) * 3)[k] for p in parts) for k in range(3))
                       for pid in {pid for p in parts for pid in p.by_player}},
            goalie_lost=sum(p.goalie_lost for p in parts),
        )
    return _project_week(name, roster, ctx, schedule, lines, starters, long_run, joins, so_far, leaves)


def _goalie_states(goalies: list[RosterPlayer], keep: dict[int, float]) -> list[tuple[float, set[int]]]:
    """(probability, goalies available) for each combination of my goalies
    being there all week or not (`keep`: each one's odds of being there)."""
    states = [(1.0, set())]
    for g in goalies:
        a = keep.get(g.id, 1.0)
        states = [(p * a, s | {g.id}) for p, s in states] + ([(p * (1 - a), s) for p, s in states] if a < 1 else [])
    return states


def _first_games(schedule: dict[dt.date, list[ScheduledGame]], today: dt.date) -> dict[str, dt.date]:
    """Team -> its next game's date, when `schedule` starts by today (a later
    week's schedule doesn't hold anyone's next game)."""
    first: dict[str, dt.date] = {}
    if not schedule or min(schedule) > today:
        return first
    for date in sorted(d for d in schedule if d >= today):
        for team in _game_of(schedule[date]):
            first.setdefault(team, date)
    return first


def _project_week(name, roster, ctx, schedule, lines, starters, long_run, joins, so_far, leaves=None) -> TeamWeek:
    joins, leaves = joins or {}, leaves or {}
    roster = active(roster)
    days = sorted(schedule)
    skater_so_far, goalie_so_far, goalie_games = so_far or _so_far(roster, ctx, days)
    skater_mean = skater_var = 0.0
    player_games = 0
    day_skaters: dict[dt.date, float] = {}
    goalie_days: dict[dt.date, dict[int, tuple[float, float, float]]] = {}
    lineups: dict[dt.date, dict[int, tuple[str, float]]] = {}
    by_player: dict[int, list[float]] = {}
    goalies = [p for p in roster if p.is_goalie]
    upcoming = [d for d in days if d >= ctx.today]
    first_game = _first_games(schedule, ctx.today)
    for date in upcoming:
        game_of = _game_of(schedule[date])
        yesterday = _game_of(schedule.get(date - dt.timedelta(days=1), []))
        values = {}
        for p in roster:
            game = game_of.get(p.team)
            if game and joins.get(p.id, date) <= date < leaves.get(p.id, date + dt.timedelta(days=1)):
                values[p.id] = _player_day_cached(p, ctx, date, game, p.team in yesterday, lines, starters,
                                                  long_run, first_game.get(p.team) == date,
                                                  first_game.get(p.team) == date - dt.timedelta(days=1))
        # Only goalies fill G slots, so skaters and goalies are set apart.
        candidates = [lineup.Candidate(p.id, tuple(p.positions), values[p.id][0])
                      for p in roster if p.id in values and not p.is_goalie]
        assignment = lineup.optimize(candidates, {s: n for s, n in STARTERS.items() if s != "G"})
        lineups[date] = {pid: (slot, values[pid][2]) for pid, slot in assignment.items()}
        day_skaters[date] = 0.0
        for pid, slot in assignment.items():
            part = by_player.setdefault(pid, [0.0, 0.0, 0.0])
            if slot == BENCH:
                part[2] += values[pid][0]
            else:
                mean, var, _ = values[pid]
                part[0] += mean
                part[1] += 1
                player_games += 1
                skater_mean += mean
                skater_var += var
                day_skaters[date] += mean
        goalie_days[date] = {g.id: values[g.id] for g in goalies if g.id in values}

    # The long run weighs losing a goalie for the week (injury, a lost job):
    # each is there with GOALIE_KEEP odds at the week's midpoint, and on each
    # day the two best of those there start. This week, DFO's news covers it.
    keep = {}
    if long_run and upcoming:
        mid = (upcoming[len(upcoming) // 2] - ctx.today).days
        keep = {g.id: availability.ahead(availability.GOALIE_KEEP, mid, 1.0) for g in goalies}
    expected_goalie = second_moment = starts_left = min_prob = goalie_mean = 0.0
    day_goalies = {d: 0.0 for d in upcoming}
    for p_state, there in _goalie_states(goalies, keep):
        nights, mean, var, per_day, counted_starts = [], 0.0, 0.0, {}, 0.0
        for date in upcoming:
            playing = sorted(((v, pid) for pid, v in goalie_days[date].items() if pid in there), reverse=True)
            dist, night_mean, night_var, credit = _goalie_night(playing, STARTERS["G"])
            nights.append(dist)
            per_day[date] = night_mean
            mean += night_mean
            var += night_var
            for (m, v, prob), pid in playing:
                pts, games = credit[pid]
                counted_starts += games
                part = by_player.setdefault(pid, [0.0, 0.0, 0.0])
                part[0] += p_state * pts
                part[1] += p_state * games
                part[2] += p_state * (m - pts)  # his starts that don't fit the G slots
            if len(there) == len(goalies):  # the lineup shown: everyone there
                for rank, ((m, v, prob), pid) in enumerate(playing):
                    lineups[date][pid] = ("G" if rank < STARTERS["G"] else BENCH, prob)
                player_games += min(len(playing), STARTERS["G"])
        p_min = _at_least_nights(nights, goalie_games, MIN_GOALIE_GAMES_PER_WEEK)
        total = goalie_so_far + mean
        expected_goalie += p_state * p_min * total
        second_moment += p_state * p_min * (var + total ** 2)
        starts_left += p_state * counted_starts
        min_prob += p_state * p_min
        goalie_mean += p_state * mean
        for d in upcoming:
            day_goalies[d] += p_state * p_min * per_day[d]
    goalie_week_var = second_moment - expected_goalie ** 2
    model_var = (MODEL_SD_SHARE * (skater_mean + goalie_mean)) ** 2
    return TeamWeek(
        name=name,
        so_far=skater_so_far + goalie_so_far,
        expected=skater_so_far + skater_mean + expected_goalie,
        variance=skater_var + goalie_week_var + model_var,
        player_games=player_games,
        goalie_games_so_far=goalie_games,
        goalie_starts_left=starts_left,
        goalie_min_prob=min_prob,
        by_day={d: day_skaters[d] + day_goalies[d] for d in upcoming},
        lineups=lineups,
        by_player={pid: tuple(v) for pid, v in by_player.items()},
        goalie_lost=goalie_so_far + goalie_mean - expected_goalie,
    )


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def margin(me: TeamWeek, them: TeamWeek) -> float:
    """My expected margin as it realizes: banked points in full, the rest at MARGIN_REALIZES."""
    banked = me.so_far - them.so_far
    return banked + MARGIN_REALIZES * (me.expected - them.expected - banked)


def final_scores(me: TeamWeek, them: TeamWeek) -> tuple[float, float]:
    """Both teams' final scores as P(win) reads them (shown, not decided on): each
    side's points still to come moved toward the two sides' average, so the gap is
    `margin`'s and the total unchanged (2026-10-22: "expect 210-207", win 45%)."""
    rest_me, rest_them = me.expected - me.so_far, them.expected - them.so_far
    mid, half_gap = (rest_me + rest_them) / 2, MARGIN_REALIZES * (rest_me - rest_them) / 2
    return me.so_far + mid + half_gap, them.so_far + mid - half_gap


def win_prob(me: TeamWeek, them: TeamWeek, gain: float = 0.0, variance: float | None = None) -> float:
    """P(win). `gain`: a move's points this week on top (a fringe gap realizes
    in full this week, GAP_REALIZES), with the trial roster's `variance`."""
    sd = math.sqrt((me.variance if variance is None else variance) + them.variance) or 1.0
    return _phi((margin(me, them) + GAP_REALIZES[0] * gain) / sd)


def win_after(current: TeamWeek, trial: TeamWeek, them: TeamWeek) -> float:
    """P(win) with a move made: the trial roster's gain over the current one."""
    return win_prob(current, them, trial.expected - current.expected, trial.variance)


def ahead_value(gain_by_day: dict[dt.date, float], ahead: list[WeekAhead], later_weight: float,
                counted: set | None = None) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """A move's worth in the weeks ahead: per week, the change in P(win) its
    gain (realized size) makes against that week's opponent, and the points
    counted. `counted`: only these days count (a streamer's hold)."""
    wins, pts = [], []
    for k, w in enumerate(ahead, start=1):
        g = GAP_REALIZES[k] * sum(v for d, v in gain_by_day.items() if d in w.days and (counted is None or d in counted))
        pts.append(g)
        wins.append(later_weight * g if w.margin is None
                    else _phi((w.margin + g) / w.sd) - _phi(w.margin / w.sd))
    return tuple(wins), tuple(pts)


def decided(p_win: float) -> str | None:
    """"lost" or "won" when the week is beyond what an add changes, else None."""
    if p_win < CONCEDE_BELOW:
        return "lost"
    if p_win > COAST_ABOVE:
        return "won"
    return None


def stance(p_win: float) -> str:
    """How to play the rest of the week: "lost" or "won" (save adds),
    "even" in a toss-up, "chase" when behind, "protect" when ahead."""
    if abs(p_win - 0.5) < EVEN_WITHIN:
        return "even"
    return decided(p_win) or ("chase" if p_win < 0.5 else "protect")


def _group(p: RosterPlayer) -> str:
    return "G" if p.is_goalie else "D" if p.positions == ["D"] else "F"


def waiver_levels(free_agents: list[RosterPlayer], ctx, lines: dict[str, dict[str, LineInfo]]) -> dict[str, float]:
    """Position -> the long-run value of the best free agents there (REPLACEMENT_SAMPLE)."""
    def replacement(position: str) -> float:
        values = sorted((season_value(p, ctx, lines) for p in free_agents
                         if position in p.positions and not p.is_goalie), reverse=True)[:REPLACEMENT_SAMPLE]
        return sum(values) / len(values) if values else 0.0

    return {pos: replacement(pos) for pos in ("C", "LW", "RW", "D")}


def waiver_gap(p: RosterPlayer, levels: dict[str, float], ctx, lines: dict[str, dict[str, LineInfo]]) -> float:
    """A skater's long-run points a game above the free agents at his position."""
    return season_value(p, ctx, lines) - levels.get(p.positions[0], 0.0)


# A move whose add is less likely than this to still be mine 6 weeks on is called
# a stream, else a keeper from half (wording only: the value counts the odds).
STREAM_BELOW = 0.25
STAYS_WEEKS = 6
STAYS_AT = (3, 6, 12)  # the weeks the Board shows a move's odds of the add still being mine
# A skater under these odds to play that day shows as out on the dashboard, not as a
# bench ring (Nico, 2026-11-19: Samuelsson, day-to-day, read as "no slot free" beside
# an open D slot). Display only: his value is his points x the odds either way.
LIKELY_OUT = 0.5


def night_kind(slot: str, prob: float, goalie: bool) -> str:
    """One night as the dashboard draws it: "start", "bench" (no slot free) or
    "out" (a skater not expected to play)."""
    if not goalie and prob < LIKELY_OUT:
        return "out"
    return "bench" if slot == BENCH else "start"


def tenure_bin(add: RosterPlayer | None, drop: RosterPlayer | None, mine: list[RosterPlayer],
               levels: dict[str, float], ctx, lines: dict[str, dict[str, LineInfo]]) -> str:
    """Where a player would sit on my roster after the swap (engine/tenure.py's bins):
    a skater by how many of my other skaters are closer to waiver level at their
    position (waiver_gap), a goalie by whether he'd be the weakest of three or more
    (season_value). `add` None: the player cut (`drop`), where he sits now."""
    p = add or drop
    others = [q for q in mine if q.id not in {p.id, drop.id if drop else None}]
    if p.is_goalie:
        goalies = [q for q in others if q.is_goalie] + [p]
        weakest = min(goalies, key=lambda q: season_value(q, ctx, lines))
        return tenure.GOALIE_BINS[0] if len(goalies) > MIN_GOALIES and weakest.id == p.id else tenure.GOALIE_BINS[1]
    gap = waiver_gap(p, levels, ctx, lines)
    return tenure.skater_bin(sum(1 for q in others if not q.is_goalie and waiver_gap(q, levels, ctx, lines) < gap))


def tenure_horizon(gain: dict[dt.date, float], future: dict, ahead: list[WeekAhead], later_weight: float,
                   bin_: str) -> tuple[tuple[float, ...], tuple[float, ...], float]:
    """A move's gain by day after this week, valued (Nico, 2026-10-23, roadmap item 8): each
    day's gain x P(the add still stands that week) (tenure.survival, by `bin_`; k = 1 the
    week after this one); in the weeks ahead counted by their P(win) at GAP_REALIZES
    (ahead_value), later days at the share a gap that far ahead realizes (tenure.realizes),
    through the fantasy playoffs (the same weight as any later week, Nico 2026-10-17).
    Replaces the 6-week rate x the weeks left, the keep share, the hold and
    LONG_RUN_DISCOUNT: replayed +0.23 (0.10) wins a season on new leagues, fewer adds.
    Returns (P(win) change in each week ahead, the points counted in each, later points)."""
    if not future:
        return (), (), 0.0
    start = min(future)
    k = lambda d: (d - start).days // 7 + 1
    scaled = {d: g * tenure.survival(bin_, k(d)) for d, g in gain.items()}
    ahead_wins, ahead_pts = ahead_value(scaled, ahead, later_weight)
    near = set().union(*(w.days for w in ahead)) if ahead else set()
    later = sum(v * tenure.realizes(k(d)) for d, v in scaled.items() if d in future and d not in near)
    return ahead_wins, ahead_pts, later


def streaming_spots(mine: list[RosterPlayer], free_agents: list[RosterPlayer], ctx,
                    lines: dict[str, dict[str, LineInfo]]) -> set[int]:
    """Ids of my STREAMING_SPOTS skaters with the least long-run value above
    the best free agents at their position (so D and forwards compare fairly),
    and my GOALIE_STREAMING_SPOTS weakest goalies beyond MIN_GOALIES."""
    levels = waiver_levels(free_agents, ctx, lines)
    skaters = [p for p in mine if not p.is_goalie]
    by_gap = sorted(skaters, key=lambda p: waiver_gap(p, levels, ctx, lines))
    goalies = sorted((p for p in mine if p.is_goalie), key=lambda p: season_value(p, ctx, lines))
    spare_goalies = goalies[:GOALIE_STREAMING_SPOTS] if len(goalies) > MIN_GOALIES else []
    return {p.id for p in by_gap[:STREAMING_SPOTS] + spare_goalies}


def keep_share(add: RosterPlayer | None, drop: RosterPlayer | None, spots: set[int], line: float,
               levels: dict[str, float], ctx, lines: dict[str, dict[str, LineInfo]]) -> float:
    """The rule to 2026-10-23 (the replay's reference variants; live: tenure).
    How much of the season a swap's later gain is credited (KEEP_RAMP): 0 =
    only while a streamer is held, 1 = the discounted long run. Judged on the
    add (Nico, 2026-10-20): a keeper added onto a streaming spot stays, so his
    swap counts the season; a goalie add is a keeper. `line`: the waiver gap of
    my streaming spots' best skater. No add: a player cut (cut_costs), judged
    on himself: a streaming spot 0, a goalie 1, else his own gap.
    scripts/replay.py, 16 leagues, against the rule before (a streaming spot's
    drop 0, else the lower of the two gaps): +0.23 (0.09) wins a season at the
    0.09 price with fewer adds, +0.07 (0.08) at equal adds; skater swaps only."""
    if add is None:
        if drop.id in spots:
            return 0.0
        if drop.is_goalie:
            return 1.0
        gap = waiver_gap(drop, levels, ctx, lines)
    elif add.is_goalie:
        return 1.0
    else:
        gap = waiver_gap(add, levels, ctx, lines)
    return min(max((gap - line) / KEEP_RAMP, 0.0), 1.0)


def streaming_line(mine: list[RosterPlayer], spots: set[int], levels: dict[str, float], ctx,
                   lines: dict[str, dict[str, LineInfo]]) -> float:
    """The waiver gap of my streaming spots' best skater (keep_share's 0)."""
    return max((waiver_gap(p, levels, ctx, lines) for p in mine if p.id in spots and not p.is_goalie),
               default=-math.inf)  # no streaming spots: every swap is a keeper's


def cut_costs(roster: list[RosterPlayer], opponent: TeamWeek, ctx, schedule: dict[dt.date, list[ScheduledGame]],
              lines: dict[str, dict[str, LineInfo]], starters: dict, future: dict, weeks_after: int,
              free_agents: list[RosterPlayer], so_far: tuple[float, float, int] | None = None,
              later_weight: float = 0.0, ahead: list[WeekAhead] | None = None) -> dict[int, float]:
    """Active player id -> what losing him costs, valued as a move is (win
    probability, so a positive cost is a loss): this week's P(win) and each
    week ahead's against its opponent, from the nights he'd be in my best
    lineup (a game on a night his slot is full costs nothing), plus his later
    points (tenure_horizon, by where he sits: one I'd stream soon costs little). Ranks the
    drops tried (drop_candidates) and picks the cut for a player back from IR
    (Nico, 2026-10-11: Lindell, cheapest by points a game, plays on full nights)."""
    ahead = ahead or []
    mine = active(roster)
    so_far = so_far or _so_far(mine, ctx, sorted(schedule))
    current = project("me", roster, ctx, schedule, lines, starters, so_far=so_far)
    current_future = project("me", roster, ctx, future, lines, starters, True) if future else None
    levels = waiver_levels(free_agents, ctx, lines)
    before = win_prob(current, opponent)
    costs = {}
    for p in mine:
        rest = [q for q in roster if q.id != p.id]
        week = project("me", rest, ctx, schedule, lines, starters, so_far=so_far)
        gain = {}
        if current_future:
            rest_future = project("me", rest, ctx, future, lines, starters, True)
            gain = {d: rest_future.by_day.get(d, 0.0) - current_future.by_day.get(d, 0.0) for d in future}
        bin_ = tenure_bin(None, p, mine, levels, ctx, lines)
        ahead_wins, _, long_term = tenure_horizon(gain, future, ahead, later_weight, bin_)
        costs[p.id] = before - win_after(current, week, opponent) - sum(ahead_wins) - later_weight * long_term
    return costs


def bench_shares(week: TeamWeek) -> dict[int, float]:
    """Player id -> the share of his projected points that sit on my bench."""
    return {pid: bench / (pts + bench) for pid, (pts, _, bench) in week.by_player.items() if pts + bench > 0}


def drop_candidates(mine: list[RosterPlayer], ctx, lines: dict[str, dict[str, LineInfo]],
                    costs: dict[int, float] | None = None,
                    benched: dict[int, float] | None = None,
                    all_goalies: bool | None = None) -> list[RosterPlayer]:
    """The players worth trying as a drop: every goalie (ALL_GOALIE_DROPS; the
    replay passes False for its reference), else the DROPS_PER_GROUP cheapest to lose
    per group (`costs`, cut_costs: the schedule and my best lineup in; else
    the lowest long-run value a game), cheapest first; then my most-benched
    skater if not among them (`benched`, bench_shares of the long run: at
    least BENCHED_SHARE)."""
    def rank(p: RosterPlayer) -> float:
        return costs.get(p.id, math.inf) if costs is not None else season_value(p, ctx, lines)

    ranked = sorted(mine, key=rank)
    picked = []
    every_goalie = ALL_GOALIE_DROPS if all_goalies is None else all_goalies
    for group in ("F", "D", "G"):
        members = [p for p in ranked if _group(p) == group]
        picked += members if group == "G" and every_goalie else members[:DROPS_PER_GROUP]
    picked = sorted(picked, key=rank)
    rest = [p for p in mine if not p.is_goalie and p not in picked
            and (benched or {}).get(p.id, 0.0) >= BENCHED_SHARE]
    if rest:
        picked.append(max(rest, key=lambda p: benched[p.id]))
    return picked


def season_value(p: RosterPlayer, ctx, lines: dict[str, dict[str, LineInfo]]) -> float:
    """Expected points per team game over the long run (injuries ignored)."""
    if p.is_goalie:
        info = lines.get(p.team, {}).get(normalize_name(p.name))
        share = availability.start_share(p.id, ctx.today, info, ctx.team_starts.get(p.team, []),
                                         ctx.prior_start_share(p.id),
                                         *goalie_absences(p, ctx, lines.get(p.team, {}), ctx.today),
                                         own_starts(p.id, p.team, ctx, info))
        return share * TYPICAL_START_XFP
    return ctx.skater(p.id, _position(p)).xfp


def hold_weeks(adds_left: int, week: int) -> float:
    """How long a streamer stays: my streaming spots over the adds a week the
    budget allows from here (the playoff reserve kept until the playoffs)."""
    if week > REGULAR_SEASON_WEEKS:
        spare, weeks_left = adds_left, PLAYOFF_WEEKS[-1] - week + 1
    else:
        spare, weeks_left = adds_left - PLAYOFF_RESERVE, REGULAR_SEASON_WEEKS - week + 1
    rate = min(max(spare / max(weeks_left, 1), 0.5), 2.0)
    return (STREAMING_SPOTS + GOALIE_STREAMING_SPOTS) / rate


def _team_games(schedule: dict[dt.date, list[ScheduledGame]], today: dt.date) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in (d for d in schedule if d >= today):
        for team in _game_of(schedule[d]):
            counts[team] = counts.get(team, 0) + 1
    return counts


def open_positions(week: TeamWeek) -> dict[dt.date, set[str]]:
    """The starting slots my best lineup leaves empty, by day."""
    out = {}
    for d, day in week.lineups.items():
        used = [slot for slot, _ in day.values() if slot != BENCH]
        out[d] = {pos for pos, n in STARTERS.items() if used.count(pos) < n}
    return out


def _too_early(available_from: dict[int, dt.date] | None, p: RosterPlayer, date: dt.date) -> bool:
    first = (available_from or {}).get(p.id)
    return bool(first and date < first)


def shortlist(pool: list[RosterPlayer], ctx, schedule: dict[dt.date, list[ScheduledGame]],
              lines: dict[str, dict[str, LineInfo]], starters: dict[str, dict],
              available_from: dict[int, dt.date] | None = None, open_days: dict[dt.date, set[str]] | None = None,
              fit_schedule: dict[dt.date, list[ScheduledGame]] | None = None,
              ahead_schedule: dict[dt.date, list[ScheduledGame]] | None = None) -> list[RosterPlayer]:
    """The free agents worth a full evaluation: the best per position by his
    own points on this week's days left and `ahead_schedule`'s (the next weeks
    a move is valued on), a few by long-run value, and with `open_days` (day ->
    open slots, over `fit_schedule`) a few by points on nights their slot is open.
    `available_from`: player id -> first day he can play for me (waivers)."""
    window = {d: g for d, g in schedule.items() if d >= ctx.today} | (ahead_schedule or {})
    days, nights = sorted(window), schedule | window
    team_games = _team_games(window, ctx.today)
    alone: dict[int, float] = {}

    def window_alone(p: RosterPlayer) -> float:
        if p.id not in alone:
            total = 0.0
            for d in (d for d in days if not _too_early(available_from, p, d)):
                game = _game_of(window[d]).get(p.team)
                if game:
                    yesterday = _game_of(nights.get(d - dt.timedelta(days=1), []))
                    total += _player_day_cached(p, ctx, d, game, p.team in yesterday, lines, starters,
                                                d not in schedule, False)[0]
            alone[p.id] = total
        return alone[p.id]

    picked: dict[int, RosterPlayer] = {}
    for position in STARTERS:
        group = [p for p in pool if position in p.positions]
        playing = [p for p in group if team_games.get(p.team)]
        for p in sorted(playing, key=window_alone, reverse=True)[:POOL_PER_POSITION]:
            picked[p.id] = p
        for p in sorted(group, key=lambda p: season_value(p, ctx, lines), reverse=True)[:POOL_LONG_TERM_PER_POSITION]:
            picked[p.id] = p
    if open_days:
        fit_schedule = fit_schedule or schedule

        def fit(p: RosterPlayer) -> float:
            total = 0.0
            for d, slots in open_days.items():
                game = _game_of(fit_schedule.get(d, [])).get(p.team)
                if game and slots & set(p.positions) and not _too_early(available_from, p, d):
                    total += _player_day(p, ctx, d, game, False, lines, starters, True)[0]
            return total

        for position in STREAMER_POSITIONS:
            group = [p for p in pool if position in p.positions]
            for p in sorted(group, key=fit, reverse=True)[:POOL_FIT_PER_POSITION]:
                picked[p.id] = p
    for p in stash_pool(pool, ctx, lines):
        picked[p.id] = p
    return list(picked.values())


def _ir_status(p: RosterPlayer, lines: dict[str, dict[str, LineInfo]]) -> str | None:
    return ir.likely_status(lines.get(p.team, {}).get(normalize_name(p.name)))


def stash_pool(pool: list[RosterPlayer], ctx, lines: dict[str, dict[str, LineInfo]]) -> list[RosterPlayer]:
    """The STASH_CANDIDATES best injured free agents by season value: IR stashes."""
    injured = [p for p in pool if _ir_status(p, lines)]
    return sorted(injured, key=lambda p: season_value(p, ctx, lines), reverse=True)[:STASH_CANDIDATES]


def candidate_moves(
    roster: list[RosterPlayer],
    opponent: TeamWeek,
    candidates: list[RosterPlayer],
    ctx,
    schedule: dict[dt.date, list[ScheduledGame]],
    lines: dict[str, dict[str, LineInfo]],
    starters: dict[str, dict],
    future: dict[dt.date, list[ScheduledGame]],
    weeks_after: int,
    available_from: dict[int, dt.date] | None = None,
    so_far: tuple[float, float, int] | None = None,
    later_weight: float = 0.0,
    ahead: list[WeekAhead] | None = None,
    only: set[int] | None = None,
    open_only: bool = False,
) -> list[Move]:
    """Every add/drop worth considering, best first. Left out: dropping below
    MIN_GOALIES. A swap costing more than MAX_WEEK_COST this week if made now
    is valued as made after the drop's games (`_after_drop_games`).
    `only`: score just these adds (the rest of `candidates` still set the
    waiver levels, so their values match a full run's).
    `future` is the schedule of every day after this week to the end of the
    playoffs (the long run, tenure_horizon); `weeks_after` is how many weeks are left.
    `available_from`: player id -> the first day he can play for me (waivers).
    `ahead`: the next weeks against their opponents (week_ahead); the long
    run then covers the weeks after them. A day-to-day player who could go to IR+
    (ir.dtd_options) is tried too: every add into the spot that opens, valued against
    this roster (`Move.ir_first`); `open_only`: just the open spot, no IR+ tries or stashes."""
    ahead = ahead or []
    ahead_days = {d for w in ahead for d in w.days}
    soon = set(sorted(future)[:7 * STREAM_WEEKS])
    team_games = _team_games(schedule, ctx.today)
    mine = active(roster)
    so_far = so_far or _so_far(mine, ctx, sorted(schedule))
    current = project("me", roster, ctx, schedule, lines, starters, so_far=so_far)
    current_future = project("me", roster, ctx, future, lines, starters, True) if future else None
    levels = waiver_levels(candidates, ctx, lines)
    before = win_prob(current, opponent)
    costs = {} if open_only else cut_costs(roster, opponent, ctx, schedule, lines, starters, future, weeks_after,
                                           candidates, so_far, later_weight, ahead)
    # An open roster spot comes first: on a tie, keep everyone.
    drops: list[RosterPlayer | None] = [None] if len(mine) < ACTIVE_SPOTS else []
    if not open_only:
        drops += drop_candidates(mine, ctx, lines, costs, bench_shares(current_future) if current_future else None)
    moves, gains = [], {}
    for add in candidates:
        if only is not None and add.id not in only:
            continue
        waiver_day = (available_from or {}).get(add.id)
        tried = []
        for drop in drops:
            if drop and drop.is_goalie and not add.is_goalie and sum(p.is_goalie for p in mine) <= MIN_GOALIES:
                continue
            trial = _swap(roster, add, drop)
            plays_from, locked = first_day(ctx, add, drop, waiver_day)
            during, joins, leaves = _deferred(roster, add, drop, plays_from)
            week = project("me", during, ctx, schedule, lines, starters, joins=joins, so_far=so_far, leaves=leaves)
            gain, trial_future = {}, None
            if current_future:
                trial_future = project("me", trial, ctx, future, lines, starters, True)
                gain = {d: trial_future.by_day.get(d, 0.0) - current_future.by_day.get(d, 0.0) for d in future}
            tried.append((drop, week, gain, trial_future, plays_from, locked))
        for drop, week, gain, trial_future, plays_from, locked in tried:
            monday = False
            if week.expected - current.expected < -MAX_WEEK_COST and drop:
                week, monday = _after_drop_games(roster, add, drop, ctx, schedule, lines, starters, so_far, current,
                                                 plays_from)
                if monday and locked:
                    plays_from, locked = None, ""  # today's lock is long over by Monday
            if week.expected - current.expected < -MAX_WEEK_COST:
                continue
            # Each later day counts by the odds he's still mine then: one I'd stream
            # again soon counts a few weeks, a keeper most of the season.
            bin_ = tenure_bin(add, drop, mine, levels, ctx, lines)
            keep = tenure.survival(bin_, STAYS_WEEKS)
            ahead_wins, week_pts, long_term = tenure_horizon(gain, future, ahead, later_weight, bin_)
            moves.append(Move(
                add=add, drop=drop,
                week_gain=week.expected - current.expected,
                long_term=long_term,
                next_weeks=sum(v for d, v in gain.items() if d in soon),
                games=team_games.get(add.team, 0),
                win_before=before, win_after=win_after(current, week, opponent),
                later_weight=later_weight,
                plays_from=plays_from, locked=locked, monday=monday,
                ahead_wins=ahead_wins, ahead_pts=sum(week_pts), ahead_week_pts=week_pts,
                held=keep < STREAM_BELOW, keep=keep, bin=bin_,
                nights=_nights(add.id, week, trial_future, ahead_days),
            ))
            gains[id(moves[-1])] = gain
    moves = ir_returns(moves, gains, roster, ctx, future, lines, starters, ahead, later_weight)
    if open_only:
        return sorted(moves, key=lambda m: m.value, reverse=True)
    for first in ir.dtd_options(roster, lines) if len(mine) >= ACTIVE_SPOTS else []:
        # His spot opened: each add into it on that roster, then read against this one. This
        # week counts his games lost while he's there (none counted once he's back this week:
        # a little low, as he can be activated mid-week); later days mix his return (ir_returns).
        opened = ir.after(roster, [first])
        moves += [dataclasses.replace(m, win_before=before, ir_first=first,
                                      week_gain=m.week_gain + opened_week.expected - current.expected)
                  for opened_week in [project("me", opened, ctx, schedule, lines, starters, so_far=so_far)]
                  for m in candidate_moves(opened, opponent, candidates, ctx, schedule, lines, starters, future,
                                           weeks_after, available_from, so_far, later_weight, ahead, only, True)]
    stashes = [p for p in candidates if _ir_status(p, lines) and (only is None or p.id in only)]
    if stashes and current_future and ir.free_slots(roster):
        keeps = {p.id: tenure_bin(p, None, mine, levels, ctx, lines) for p in stashes}
        moves += _stash_moves(roster, opponent, stashes, ctx, schedule, lines, starters, future, weeks_after,
                              available_from, so_far, current, current_future, later_weight, team_games, ahead,
                              keeps, costs)
    # Stable sort: on equal values the earlier (open spot first) wins.
    return sorted(moves, key=lambda m: m.value, reverse=True)


def _nights(pid: int, week: TeamWeek, future: TeamWeek | None, ahead_days: set) -> dict[dt.date, tuple[str, float]]:
    """A player's nights in the lineups a move was valued with: this week's
    days left, then the weeks ahead (the long-run lineups, as the schedule grid's)."""
    nights = {d: day[pid] for d, day in week.lineups.items() if pid in day}
    if future:
        nights |= {d: day[pid] for d, day in future.lineups.items() if d in ahead_days and pid in day}
    return dict(sorted(nights.items()))


# The moves re-valued with players in IR slots coming back (the best by value
# so far; the rest can't reach the top): a judgment call on cost.
IR_RETURN_MOVES = 30
CUT_OPTIONS = 3  # the cheapest players by season value tried as the one cut when they're back


def ir_back(hurt: list[RosterPlayer], ctx, lines: dict[str, dict[str, LineInfo]], future: dict
            ) -> dict[int, dict[dt.date, float]]:
    """By player id and day, the odds each player in an IR slot is back: his odds of
    playing follow the return curves for his status and games missed, as a
    stash's do (independent of each other)."""
    def back(p: RosterPlayer, day: dt.date) -> float:
        info = lines.get(p.team, {}).get(normalize_name(p.name))
        return availability.skater(info, bool(lines.get(p.team)), (day - ctx.today).days,
                                   ctx.games_missed(p.id, p.team), ctx.today).prob

    return {p.id: {d: back(p, d) for d in future} for p in hurt}


def return_scenarios(hurt: list[RosterPlayer], odds: dict[int, dict[dt.date, float]], future: dict
                     ) -> list[tuple[frozenset, dict[dt.date, float]]]:
    """Every set of the players in IR slots that can be back, with its odds by day
    (each one back or not, independently), the empty set first. 2026-12-18: the odds that
    all of them were back stood for any return, so with Rakell (day-to-day) and Samuelsson
    (out for weeks) in the IR slots, the spot Rakell's IR+ move opened stayed open until
    Samuelsson was back too (Knies into it +25 win-pts, Knies for Rakell 7.9)."""
    out = []
    for k in range(len(hurt) + 1):
        for subset in itertools.combinations(hurt, k):
            ids = frozenset(p.id for p in subset)
            out.append((ids, {d: math.prod(odds[p.id][d] if p.id in ids else 1 - odds[p.id][d] for p in hurt)
                              for d in future}))
    return out


def with_returns(roster: list[RosterPlayer], ctx, future: dict, lines: dict, starters: dict,
                 back_ids: frozenset | None = None, score=None) -> TeamWeek:
    """The roster once the players in IR slots (those in `back_ids`, default all) are
    back: if that's more than the active spots, the cheapest to lose are cut (of the
    CUT_OPTIONS lowest by season value and the players back, whichever leaves the best lineup; never below
    MIN_GOALIES), projected over `future`. The player back can be the one cut (Nico,
    2026-12-18: "not logical that Knies for Rakell turns negative when Rakell is in IR+":
    only the others were tried, so Knies into Rakell's spot had to cut Knies or a keeper).
    `score`: TeamWeek -> how good a cut leaves it (default its expected points); ir_returns
    scores a move's cut as the move itself is valued."""
    back = [dataclasses.replace(p, slot=BENCH) for p in roster
            if p.slot in IR_SLOTS and (back_ids is None or p.id in back_ids)]
    team = [p for p in roster if p.slot not in IR_SLOTS] + back
    best = None
    for _ in range(max(len(team) - ACTIVE_SPOTS, 0)):
        goalies = sum(p.is_goalie for p in team)
        cuttable = [p for p in team if not (p.is_goalie and goalies <= MIN_GOALIES)]
        options = sorted(cuttable, key=lambda p: season_value(p, ctx, lines))[:CUT_OPTIONS]
        options += [p for p in cuttable if any(p.id == b.id for b in back) and p not in options]  # always tried
        weeks_cut = [(project("me", [q for q in team if q.id != p.id], ctx, future, lines, starters, True), p)
                     for p in options]
        best, cut = max(weeks_cut, key=lambda wc: score(wc[0]) if score else wc[0].expected)
        team = [q for q in team if q.id != cut.id]
    return best or project("me", team, ctx, future, lines, starters, True)


def ir_returns(moves: list[Move], gains: dict, roster: list[RosterPlayer], ctx, future: dict, lines: dict,
               starters: dict, ahead: list[WeekAhead], later_weight: float) -> list[Move]:
    """The best moves' later gains with the players in IR slots coming back:
    each day, (1 - P(back)) x the gain as it is + P(back) x the gain with them
    back and the cheapest players cut (with_returns), for this roster and the
    move's. So an add that would be the one cut when they're back (Kelly when
    Celebrini returns) counts only until then, and one that takes an open
    spot holds it only that long. `gains`: id(move) -> gain by day; the
    move keeps its tenure bin."""
    hurt = [p for p in roster if p.slot in IR_SLOTS]
    if not hurt or not future:
        return moves
    (_, none_back), *scenarios = return_scenarios(hurt, ir_back(hurt, ctx, lines, future), future)
    base = {ids: with_returns(roster, ctx, future, lines, starters, ids) for ids, _ in scenarios}
    names = " and ".join(p.name for p in hurt)

    def refine(m: Move) -> Move:
        gain = gains[id(m)]
        swapped = _swap(roster, m.add, m.drop)
        mixed = {d: none_back[d] * gain.get(d, 0.0) for d in future}
        changed = False
        for ids, odds in scenarios:
            def as_valued(week: TeamWeek, ids=ids) -> float:
                """The cut once they're back, chosen as the move is valued (2026-12-18: by the whole
                season's raw points it kept Rakell and cut Neighbours, while Knies for Rakell, as
                valued, beat Knies for Neighbours by 9 win-pts)."""
                gain_back = {d: week.by_day.get(d, 0.0) - base[ids].by_day.get(d, 0.0) for d in future}
                wins, _, later = tenure_horizon(gain_back, future, ahead, later_weight, m.bin)
                return sum(wins) + later * later_weight

            trial = with_returns(swapped, ctx, future, lines, starters, ids, as_valued)
            after = {d: trial.by_day.get(d, 0.0) - base[ids].by_day.get(d, 0.0) for d in future}
            for d in future:
                mixed[d] += odds[d] * after[d]
            changed |= abs(sum(after.values()) - sum(gain.values())) > 0.5
        ahead_wins, week_pts, long_term = tenure_horizon(mixed, future, ahead, later_weight, m.bin)
        return dataclasses.replace(m, ahead_wins=ahead_wins, ahead_pts=sum(week_pts), ahead_week_pts=week_pts,
                                   long_term=long_term,
                                   next_weeks=sum(mixed[d] for d in sorted(future)[:7 * STREAM_WEEKS]),
                                   until_back=names if changed else "")

    # Until the best IR_RETURN_MOVES are all refined: a refined move can fall below ones not yet
    # refined (2026-12-18: with Rakell to IR+, the top 30 open-spot adds fell from ~+25 to ~0 and
    # the 31st, unrefined at +23.9, became the plan).
    refined, pending = [], list(moves)
    while pending:
        ranked = sorted(refined + pending, key=lambda m: m.value, reverse=True)[:IR_RETURN_MOVES]
        todo = [m for m in ranked if any(m is q for q in pending)]
        if not todo:
            break
        refined += [refine(m) for m in todo]
        pending = [m for m in pending if not any(m is q for q in todo)]
    return refined + pending


def horizon(gain: dict[dt.date, float], future: dict, ahead: list[WeekAhead], weeks_after: int,
            later_weight: float, held: set | None = None, keep: float = 0.0
            ) -> tuple[tuple[float, ...], tuple[float, ...], float]:
    """The rule to 2026-10-23 (the replay's reference variants; live: tenure_horizon).
    A move's gain by day after this week, valued: (P(win) change in each week
    ahead, the points counted in each, long-run points after them). The long
    run: the gain per week over `future`'s regular-season days (LONG_RUN_WEEKS:
    fewer weeks let one team's schedule swing it, 2026-10-01; the weeks ahead
    are in the average but not counted again), times the regular-season weeks
    left after the ones ahead, plus the gain on the playoff weeks' own days
    when `future` holds them, all discounted (LONG_RUN_DISCOUNT). `held`: a streaming spot's days
    (hold_weeks): only those count, ahead or later, and no season; with `keep`
    (keep_share) between 0 and 1, that and the season blended."""
    ahead_wins, ahead_pts = ahead_value(gain, ahead, later_weight)
    near = set().union(*(w.days for w in ahead)) if ahead else set()
    # The fantasy playoffs' days in `future` count as scheduled (Nico, 2026-10-17:
    # a player whose team is idle in week 25 is worth less to the title), at the
    # same weight as any later week; the regular-season weeks left, at the average.
    playoff = {d for d in future if weeks.week_of(d) in PLAYOFF_WEEKS and d not in near}
    regular = [d for d in future if weeks.week_of(d) not in PLAYOFF_WEEKS] or list(future)
    per_week = sum(gain.get(d, 0.0) for d in regular) / (len(regular) / 7) if regular else 0.0
    playoff_weeks = len({weeks.week_of(d) for d in playoff})
    season = LONG_RUN_DISCOUNT * (per_week * max(weeks_after - len(ahead) - playoff_weeks, 0)
                                  + sum(gain.get(d, 0.0) for d in playoff))
    if held is None or keep >= 1.0:
        return ahead_wins, ahead_pts, season
    held_wins, held_pts = ahead_value(gain, ahead, later_weight, held)
    while_held = sum(gain.get(d, 0.0) for d in future if d in held and d not in near)
    if keep <= 0.0:
        return held_wins, held_pts, while_held

    def mix(a: float, b: float) -> float:
        return (1 - keep) * a + keep * b

    return (tuple(mix(a, b) for a, b in zip(held_wins, ahead_wins)),
            tuple(mix(a, b) for a, b in zip(held_pts, ahead_pts)), mix(while_held, season))


def _stash_moves(roster, opponent, stashes, ctx, schedule, lines, starters, future, weeks_after, available_from,
                 so_far, current: TeamWeek, current_future: TeamWeek, later_weight, team_games,
                 ahead: list[WeekAhead] | None = None, keeps: dict | None = None,
                 costs: dict[int, float] | None = None) -> list[Move]:
    """Injured free agents added straight into an empty IR or IR+ slot: no drop
    now; once he's back, the player cheapest to lose goes. Valued as an extra
    player whose games follow the return curves, less that drop's points on
    each day times the odds the stash is back by then. Slightly conservative:
    the drop's points are counted as they are without the stash competing for
    his slot. `keeps`: id -> his tenure bin (tenure_bin): a stash near waiver
    level is streamed out again too. `costs`: cut_costs, to pick the drops tried."""
    free = ir.free_slots(roster)
    mine = active(roster)
    goalies = sum(p.is_goalie for p in mine)
    before = win_prob(current, opponent)
    soon = sorted(future)[:7 * STREAM_WEEKS]
    without = {}
    for d in drop_candidates(mine, ctx, lines, costs, bench_shares(current_future) if current_future else None):
        rest = [p for p in roster if p.id != d.id]
        without[d.id] = (d, project("me", rest, ctx, schedule, lines, starters, so_far=so_far),
                         project("me", rest, ctx, future, lines, starters, True))
    moves = []
    for add in stashes:
        slot, slide = ir.slot_for(_ir_status(add, lines), free), None
        if not slot and _ir_status(add, lines) == "O" and (slide := ir.slide_for(roster, lines, free)):
            slot = "IR+"  # 2026-12-18: an IR player in IR+ slides to the empty IR slot first
        if not slot:
            continue
        info = lines.get(add.team, {}).get(normalize_name(add.name))
        missed = ctx.games_missed(add.id, add.team)

        def back(day: dt.date) -> float:
            return availability.skater(info, True, (day - ctx.today).days, missed, ctx.today).prob

        def cost(base: TeamWeek, alt: TeamWeek, days) -> float:
            return sum(back(d) * (base.by_day.get(d, 0.0) - alt.by_day.get(d, 0.0)) for d in days)

        options = [(d, w, f) for d, w, f in without.values()
                   if not (d.is_goalie and not add.is_goalie and goalies <= MIN_GOALIES)]
        if not options:
            continue
        drop, week_without, future_without = min(options, key=lambda o: cost(current_future, o[2], future))
        trial = roster + [RosterPlayer(add.id, add.name, add.team, add.positions, BENCH)]
        plays_from = (available_from or {}).get(add.id)
        week = project("me", trial, ctx, schedule, lines, starters, joins={add.id: plays_from} if plays_from else None,
                       so_far=so_far)
        later = project("me", trial, ctx, future, lines, starters, True)
        week = dataclasses.replace(week, expected=week.expected - cost(current, week_without, current.by_day))
        gain = {d: later.by_day.get(d, 0.0) - current_future.by_day.get(d, 0.0)
                - back(d) * (current_future.by_day.get(d, 0.0) - future_without.by_day.get(d, 0.0)) for d in future}
        bin_ = (keeps or {}).get(add.id, "")
        keep = tenure.survival(bin_, STAYS_WEEKS)
        ahead_wins, week_pts, long_term = tenure_horizon(gain, future, ahead or [], later_weight, bin_)
        moves.append(Move(
            add=add, drop=None, week_gain=week.expected - current.expected,
            long_term=long_term, next_weeks=sum(gain[d] for d in soon),
            games=team_games.get(add.team, 0), win_before=before, win_after=win_after(current, week, opponent),
            later_weight=later_weight, plays_from=plays_from, ir_slot=slot, later_drop=drop, ir_slide=slide,
            ahead_wins=ahead_wins, ahead_pts=sum(week_pts), ahead_week_pts=week_pts,
            held=keep < STREAM_BELOW, keep=keep, bin=bin_,
        ))
    return moves


def rejection(move: Move, price: AddPrice) -> str | None:
    """Why a move isn't worth an add, or None if it is: it must buy at least
    the add's price in win probability (engine/addprice.py)."""
    if move.value < price.lam:
        return f"worth {100 * move.value:.1f} win-pts, under the {100 * price.lam:.1f} an add costs"
    return None


def _swap(roster: list[RosterPlayer], add: RosterPlayer, drop: RosterPlayer | None,
          slot: str = BENCH) -> list[RosterPlayer]:
    return [p for p in roster if drop is None or p.id != drop.id] + [
        RosterPlayer(add.id, add.name, add.team, add.positions, slot)]


def monday_after(schedule: dict[dt.date, list[ScheduledGame]]) -> dt.date:
    """The Monday the week of `schedule` ends on (its last day + 1)."""
    return max(schedule) + dt.timedelta(days=1)


def _after_drop_games(roster: list[RosterPlayer], add: RosterPlayer, drop: RosterPlayer, ctx,
                      schedule: dict[dt.date, list[ScheduledGame]], lines, starters, so_far,
                      current: TeamWeek, plays_from: dt.date | None = None) -> tuple[TeamWeek, bool]:
    """A swap that costs more than MAX_WEEK_COST this week made now, made after
    the drop's games instead: (this week as it would play, made Monday?). The
    best of the days after each of his games left this week, if it costs at
    most MAX_WEEK_COST (plan.time_moves then picks that day); else next Monday,
    which leaves this week as it is and takes one of Monday's adds. `plays_from`: the
    first day the move can be made (first_day: a waiver claim, Yahoo's lock). Until
    2026-12-31 such a move got no second look and was left out (Doan, on waivers)."""
    trial = _swap(roster, add, None)
    best = None
    for d in sorted(schedule):
        if d < ctx.today or drop.team not in _game_of(schedule[d]):
            continue
        after = d + dt.timedelta(days=1)
        if after not in schedule:
            continue  # his last game is the week's last: that's Monday
        if plays_from and after < plays_from:
            continue
        week = project("me", trial, ctx, schedule, lines, starters, joins={add.id: after}, so_far=so_far,
                       leaves={drop.id: after})
        if best is None or week.expected > best.expected:
            best = week
    if best is not None and best.expected - current.expected >= -MAX_WEEK_COST:
        return best, False
    return current, True


def first_day(ctx, add: RosterPlayer, drop: RosterPlayer | None,
              waiver_day: dt.date | None) -> tuple[dt.date | None, str]:
    """The first day a move can count: (that day, or None for today; the
    player whose lock sets it, or ""). Yahoo locks a player once his game has started, until the
    day ends: he can't be dropped, and an add whose game has started scores
    nothing today (bug fix, Nico 2026-12-20: the plan said drop Knight today,
    after his game). `ctx.locked`: player id -> his first unlocked day (set
    by the weekly plan from the game times; absent, nobody is locked)."""
    locked = getattr(ctx, "locked", None) or {}
    held = [(locked[p.id], p.name) for p in (drop, add) if p and p.id in locked]
    if not held:
        return waiver_day, ""
    lock, name = max(held, key=lambda x: x[0])
    if waiver_day and waiver_day >= lock:
        return waiver_day, ""
    return lock, name


def _deferred(roster: list[RosterPlayer], add: RosterPlayer, drop: RosterPlayer | None,
              plays_from: dt.date | None) -> tuple[list[RosterPlayer], dict | None, dict | None]:
    """The trial roster with its (joins, leaves) for project: an add who can't
    play before `plays_from` (a waiver claim, or this week's adds spent) is
    made then, so his drop keeps playing until that day."""
    if plays_from is None:
        return _swap(roster, add, drop), None, None
    return (_swap(roster, add, None), {add.id: plays_from},
            {drop.id: plays_from} if drop else None)


def waits(move: Move) -> bool:
    """A keeper that does nothing this week: it can be made next week."""
    return move.week_gain < KEEPER_WAITS_BELOW and move.next_weeks > 0


def holds_keepers(date: dt.date, week: int, p_win: float) -> bool:
    """Before the mid-week plan, a keeper that does nothing this week waits
    for it, so the add stays free to chase with if the week turns; it costs
    nothing this week (Nico, 2026-10-03). Not in a decided week: nothing to
    chase or protect. The risk: someone claims him meanwhile."""
    return date < weeks.midweek(week) and decided(p_win) is None


def biggest_swing(ranked: list[Move]) -> Move | None:
    """The add that lifts this week's win odds most, recommended or not, if
    it lifts them by MIN_WIN_GAIN: what chasing would cost, for Nico to weigh."""
    best = max(ranked, key=lambda m: m.win_after - m.win_before, default=None)
    return best if best and best.win_after - best.win_before >= MIN_WIN_GAIN else None


def streamers(
    roster: list[RosterPlayer],
    ranked: list[Move],
    ctx,
    schedule: dict[dt.date, list[ScheduledGame]],
    next_schedule: dict[dt.date, list[ScheduledGame]],
    lines: dict[str, dict[str, LineInfo]],
    starters: dict[str, dict],
    so_far: tuple[float, float, int] | None = None,
    available_from: dict[int, dt.date] | None = None,
    third_schedule: dict[dt.date, list[ScheduledGame]] | None = None,
) -> list[dict]:
    """The dashboard's "could stream" rows: the STREAMERS_SHOWN free agents
    whose best move is worth the most win-pts (Move.value, as the Moves tab
    ranks them; Nico, 2026-11-04: the best player per position by points read
    as random), each with that move and the trial lineups of this week and
    next: {"position", "move", "next_gain", "this_week", "next_week",
    "third_week"} (the week after next, with `third_schedule`). Moves
    that add nothing to my lineup this week or the next two, and IR stashes,
    are left out. Display only: the plan doesn't read this."""
    base_next = project("me", roster, ctx, next_schedule, lines, starters, True).expected if next_schedule else 0.0
    best: dict[int, Move] = {}
    for m in ranked:
        if m.ir_slot:  # a stash is no streamer
            continue
        if m.add.id not in best or m.value > best[m.add.id].value:
            best[m.add.id] = m
    out = []
    for m in sorted(best.values(), key=lambda m: m.value, reverse=True):
        if len(out) == STREAMERS_SHOWN:
            break
        trial, joins, leaves = _deferred(roster, m.add, m.drop, monday_after(schedule) if m.monday
                                         else (available_from or {}).get(m.add.id))
        nxt = (project("me", trial, ctx, next_schedule, lines, starters, True, joins, leaves=leaves)
               if next_schedule else None)
        gain = (nxt.expected - base_next) if nxt else 0.0
        if m.week_gain + gain <= 0 and m.next_weeks <= 0:
            continue  # nothing for my lineup this week or next
        third = (project("me", trial, ctx, third_schedule, lines, starters, True, joins, leaves=leaves)
                 if third_schedule else None)  # the grid's third week (2026-11-07: Dach's week 8 was blank)
        out.append({"position": m.add.positions[0], "move": m, "next_gain": gain, "next_week": nxt, "third_week": third,
                    "this_week": project("me", trial, ctx, schedule, lines, starters, joins=joins, so_far=so_far,
                                         leaves=leaves)})
    return out


def why_not(move: Move, price: AddPrice | None, chosen: list[Move] = (), held: bool = False) -> str:
    """Why a move isn't a recommended add, in words Nico can weigh. `held`:
    keepers that do nothing this week wait for the mid-week plan."""
    if price is None:
        return "no adds left"
    reason = rejection(move, price)
    if reason is None and held and waits(move):
        return "worth an add, but it does nothing this week: Wednesday's plan, if the week holds"
    if reason is None:
        names = " and ".join(m.add.name for m in chosen)
        return f"worth an add, but this week's go to {names}" if names else "worth an add, but you have none left this week"
    if move.drop and move.long_term < 0 and reason.startswith("worth"):
        return (f"dropping {move.drop.name} costs about {-move.long_term:.0f} pts later, more than this week's "
                f"{100 * (move.win_after - move.win_before):+.0f} win-pts make up for")
    return reason


def adds_used(adds: list[dict], week_days: list[dt.date]) -> tuple[int, int]:
    """(this season, this week) adds made, from the ledger (state["adds"]):
    each counts in the week it was made."""
    first, last = week_days[0].isoformat(), week_days[-1].isoformat()
    return len(adds), sum(1 for a in adds if first <= a["date"] <= last)


def max_moves(season_used: int, week_used: int) -> int:
    return max(0, min(MAX_ADDS_PER_WEEK - week_used, MAX_ADDS_PER_SEASON - season_used))


def _games(n: int) -> str:
    return f"{n} game{'' if n == 1 else 's'}"


def _pct(p: float) -> str:
    return f"{min(max(p, 0.01), 0.99):.0%}"


def move_text(move: Move, opened_by: str | None = None) -> str:
    """The add as a message. `opened_by`: the IR move that opens the spot it fills, in words
    (ir.IrMove.moving: "Rickard Rakell to IR+")."""
    p = move.add
    if move.ir_slot:
        return stash_text(move)
    head = f"Add {p.name} ({p.team}, {'/'.join(p.positions)}, {_games(move.games)} left this week)"
    if move.plays_from and move.locked:
        head += f". {move.locked}'s game today has started (locked in Yahoo): make it {move.plays_from:%a %d %b}"
    elif move.plays_from and move.monday:
        head += f". He's on waivers until {move.plays_from:%a %d %b}: add him Monday if nobody claims him"
    elif move.plays_from:
        head += (f". He's on waivers: claim him, he plays from {move.plays_from:%a %d %b}, "
                 "and a claim puts you last in waiver priority")
    drop = (f"drop {move.drop.name}" if move.drop else
            f"into the spot moving {opened_by} opens" if opened_by else "into your open roster spot")
    detail = [f"{move.week_gain:+.1f} pts this week, win {_pct(move.win_before)} -> {_pct(move.win_after)}",
              f"{move.next_weeks:+.1f} over the next two weeks"]
    # The same long-run view that ranked the move, not just its next two weeks.
    if move.long_term >= KEEPER_LONG_RUN:
        detail.append(f"a keeper: ahead of {move.drop.name if move.drop else 'your roster'} over the coming weeks "
                      f"(long run {move.long_term:+.0f})")
    elif move.long_term < 0 or move.next_weeks < -1:
        detail.append("a streamer: drop him again when his games are done")
    if move.ir_first:
        detail.append(f"{move.ir_first.player.name} must be tagged DTD in Yahoo; once he's healthy he needs an "
                      "active spot back, and the plan names the drop then")
    return f"{head}, {drop}.\n" + "; ".join(detail) + (
        ".\nTap Done once it's made in Yahoo (Other drop if you dropped someone else), or Taken if someone has him.")


def stash_text(move: Move) -> str:
    """An IR stash as a message: into the empty slot now, who goes once he's back."""
    p = move.add
    tag = "IR" if move.ir_slot == "IR" else "IR or O"
    room = (f"your {move.ir_slot} slot (move {move.ir_slide.name} from IR+ to IR first)" if move.ir_slide
            else f"your empty {move.ir_slot} slot")
    head = (f"Stash {p.name} ({p.team}, {'/'.join(p.positions)}, injured): add him straight into {room}, "
            f"no drop now (Yahoo must tag him {tag}; check before you add)")
    if move.plays_from and not move.locked:
        head += f". He's on waivers: a claim, and it puts you last in waiver priority"
    later = (f"once he's back, he needs an active spot: drop {move.later_drop.name} then"
             if move.later_drop else "once he's back, he needs an active spot")
    return (f"{head}.\n{later}; long run {move.long_term:+.0f} pts, net of that drop.\n"
            "Tap Done once it's made in Yahoo, or Taken if someone has him.")
