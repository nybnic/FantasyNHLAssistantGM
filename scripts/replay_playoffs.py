"""The replay through the fantasy playoffs, scored in the prize pool (review finding 1, 2026-12-09).

scripts/replay.py scores regular-season wins only (30 adds, no playoffs), and the engine counts
the playoff weeks as three ordinary later weeks (x tenure's survival). But the prize pool
(config.league.PRIZE_SHARES) pays 25% for the regular season's 1st by wins and 75% for the
playoffs' top three. This replay plays the same leagues on to a champion and asks whether
weighting the playoff weeks (or this week's standings leverage) wins more of the pool.

The calendar (2025-26 mapped onto the league's shape; the replay's weeks are its Mondays,
Oct 27 - Apr 6, the season's first three weeks being the projections' warm-up):
- regular season: the first len(mondays) - 3 weeks (Oct 27 - Mar 22, 21 Mondays). Weeks without
  a game (the Olympic break, Feb 9 and Feb 16) are no matchup: no win or loss for anyone (the
  league's own double week is the same idea); the budget's pace still counts them as weeks.
  So 19 matchups, against the league's 23;
- playoffs: the last three Mondays (Mar 23, Mar 30, Apr 6; Apr 13-16 aren't played), as
  weeks 24-26: the top PLAYOFF_TEAMS (8) by wins, then points for; reseeded each round (1 v 8,
  then best v worst), a tied week to the higher seed; the semifinal losers play for third.
The field (--field): "managed" (default): every team's season first played under the reference,
each alone against the lazy league as replay.py does; then each managed team is replayed against
those 16 seasons (their rosters day by day, their scores), with the players on the others'
rosters that week off the market. Against replay.py's lazy field (--field lazy) the managed team
wins most titles (7 of 8 in a first try, 2 leagues), so the playoffs' stakes can't show; in the
managed field it is an average-or-worse team (a thinner free-agent pool than the first pass had).
The managed team has the 30 regular-season adds, then all the adds left of the 36 in the
playoffs (the 6 kept, plus any unused; at most 2 a week), priced as addprice.pacing_price does
there (the bar x (2 a week / the pace the adds left allow)^2). Decisions every day as "tenure
daily" (replay.py's reference since 2026-10-25). In the regular season a week ahead that is a
playoff week has no known opponent: its points count at later_weight (as matchup.week_ahead with
no opponent); in the playoffs, this week's opponent is the bracket's. A team that misses the
playoffs stops; one that is knocked out keeps playing its random pairing (only for the smoothed
prize below).

Variants (--variants): "tenure daily" (the reference: the live valuation); "playoffs xL"
(L = 2, 4, or --derived): from a regular-season week, every playoff-week day's gain x L in the
later points (and in a week ahead that is a playoff week); unchanged in the playoffs themselves;
"standings": this week's change in P(win) x this week's standings leverage over a typical week
left's (engine/season.py's leverage: P(playoffs | win it) - P(playoffs | lose it), simulated
from the standings and each team's projected week; the typical week the mean over the weeks
left after it, kept from the last week with 3+ left; the weight clipped to [0, 4]).

Scored per managed team, paired by team against the reference: the prize share it won (realized:
regular-season 1st 0.25, champion 0.45, runner-up 0.20, third 0.10), a smoothed prize (the
regular-season 1st as realized; the playoffs as if each week's opponent were any of the other 7
playoff teams: P(win a week) = the share of them it outscored that week, then the bracket's
arithmetic), playoffs made, title, regular-season 1st, regular-season wins, points in the
playoff weeks (teams in the playoffs under both), adds. The derived factor (--derive, from a
results file): a playoff week's worth in the prize next to a regular week's, simulated from each
managed team's and the field's realized weekly mean and spread (prize_worth), and for an average
team in a league spread like ours. Run 2026-12-09 (4 leagues, seed 97, the reference): a regular
win 0.016 of the pool, playoff weeks 0.063 / 0.046 / 0.029, 2.86x a regular week on average
(8.6 regular weeks together); an average team in an even league 4.95x. So "playoffs xD" ran at 3.

    python -m scripts.replay_playoffs --leagues 2 --teams 4 --workers 2 --out data/po/test.json
    python -m scripts.replay_playoffs --leagues 4 --seed 97 --variants "tenure daily" --out data/po/derive_97.json
    python -m scripts.replay_playoffs --derive data/po/derive_97.json
    python -m scripts.replay_playoffs --leagues 16 --seed 11 --workers 2 --derived 3 --out data/po/main_11.json
    python -m scripts.replay_playoffs --report data/po/main_11.json data/po/main_23.json
    python -m scripts.replay_playoffs --leagues 16 --seed 61 --open-pool --variants "tenure daily" "playoffs xD" "playoffs x2"

About 4 s a team-season on one core; a managed-field league with 5 variants is 96 team-seasons
(16 leagues on 2 workers ~1 hour).

Result (2026-12-09), paired against "tenure daily", the prize share a season (+/- SE):
- managed field, seeds 11 / 23 (32 leagues, 512 teams; the reference: playoffs 24%, title 1.2%,
  prize 0.017, a weak team as its pool is thinner): x2 +0.005 (0.003), x4 +0.003 (0.004), x3
  ("xD") +0.011 (0.004), standings +0.006 (0.003); the smoothed prize +0.000 / +0.000 / +0.002 /
  +0.001 (0.002-0.003). Every variant won more titles than the reference (xD 14 gained, 1 lost).
- the confirmation, set before it ran (seeds 37 / 51, 32 new leagues): x3 +0.004 (0.006) / -0.000
  (0.005), standings +0.007 (0.007) / +0.002 (0.004); smoothed -0.002 / -0.001 and -0.002 / +0.003.
- all 64 leagues: x3 +0.006 (0.003), smoothed +0.000 (0.002), playoffs -1.5 pts, title +1.6 pts,
  regular-season wins -0.13 (0.05), adds 29.0 + 1.0 vs 28.8 + 1.2; standings +0.005 (0.003),
  smoothed +0.001 (0.002), wins -0.00 (0.04).
- open pool (--open-pool, seed 61, 16 leagues; the reference an average team: playoffs 53%, title
  8.6%, prize 0.072): x2 +0.005 (0.009), x3 -0.007 (0.009); smoothed +0.001 / -0.002 (0.005).
None gains 2 SE on the leagues it wasn't first seen on; the first seeds' title gains didn't
come back. The playoff weeks at the weight of ordinary later weeks stay.

Simplifications: replay.py's (single NHL positions, no IR slots, lineups set knowing who plays,
decisions against a field that doesn't react), and here: 19 regular-season matchups (not 23);
the managed field's seasons were each played alone against the lazy league (their free-agent
pool ignored each other's pickups, and their P(win)s read lazy opponents); a uniform weight on
all three playoff weeks (their worth falls from week 24 to 26); the standings sim pairs the
other teams at random (as engine/season.py).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
from concurrent.futures import ProcessPoolExecutor
from statistics import mean

import numpy as np

from config.league import MAX_ADDS_PER_SEASON, MAX_ADDS_PER_WEEK, PLAYOFF_TEAMS, PLAYOFF_WEEKS, PRIZE_SHARES
from engine import season as season_odds
from scripts import replay as R
from scripts.check_sigma import draft

PLAYOFF_ROUNDS = len(PLAYOFF_WEEKS)  # 3
SEASON_ADDS = MAX_ADDS_PER_SEASON  # 36: the regular season's 30, the rest in the playoffs
PRICE_RULE = ("pace", 0.08, 2.0)  # "tenure daily"'s
DAYS = (1, 2, 3, 4, 5, 6)  # decisions after Monday's, every day
REFERENCE = "tenure daily"
# name -> (playoff-week weight: None, a number or "derived"; standings leverage on this week)
VARIANTS = {
    "tenure daily": (None, False),
    "playoffs x2": (2.0, False),
    "playoffs x4": (4.0, False),
    "playoffs xD": ("derived", False),
    "standings": (None, True),
}
LEVERAGE_SIMS = 2000
LEVERAGE_CLIP = (0.0, 4.0)
MIN_TYPICAL_WEEKS = 3


# --- the league's arithmetic (pure) -------------------------------------------------------------

def standings(scores: list[list[float]], pairs: list[dict[int, int]], weeks: list[int],
              teams: int = 16) -> tuple[list[int], list[float]]:
    """(wins, points for) per team over `weeks` (indexes into `scores`/`pairs`): each pair once,
    the higher score wins (a tie: neither)."""
    wins, pf = [0] * teams, [0.0] * teams
    for w in weeks:
        for a, b in pairs[w].items():
            if a < b:
                sa, sb = scores[w][a], scores[w][b]
                wins[a] += sa > sb
                wins[b] += sb > sa
        for u in range(teams):
            pf[u] += scores[w][u]
    return wins, pf


def seeding(wins: list[int], pf: list[float]) -> list[int]:
    """Teams by wins, then points for, best first."""
    return sorted(range(len(wins)), key=lambda u: (-wins[u], -pf[u], u))


class Bracket:
    """The playoffs: the top PLAYOFF_TEAMS seeds, reseeded each round (best remaining v worst),
    a tied week to the higher seed; the semifinal losers play for third in the last round."""

    def __init__(self, seeds: list[int], teams: int = PLAYOFF_TEAMS):
        self.seeds = list(seeds[:teams])
        self.rank = {u: i for i, u in enumerate(self.seeds)}
        self.alive, self.consolation = list(self.seeds), []
        self.round = 0
        self.place: dict[int, str] = {}

    def games(self) -> list[tuple[int, int, str]]:
        """This round's games: (higher seed, lower seed, "title" or "third")."""
        alive = sorted(self.alive, key=self.rank.get)
        out = [(alive[i], alive[-1 - i], "title") for i in range(len(alive) // 2)]
        cons = sorted(self.consolation, key=self.rank.get)
        out += [(cons[i], cons[-1 - i], "third") for i in range(len(cons) // 2)]
        return out

    def opponent(self, team: int) -> int | None:
        for a, b, _ in self.games():
            if team in (a, b):
                return b if team == a else a
        return None

    def play(self, scores) -> None:
        """Record this round with each team's score (`scores[team]`)."""
        winners, losers = [], []
        last = self.round == PLAYOFF_ROUNDS - 1
        for a, b, kind in self.games():
            win, lose = (a, b) if scores[a] >= scores[b] else (b, a)
            if kind == "third":
                self.place[win], self.place[lose] = "third", "fourth"
                continue
            winners.append(win)
            losers.append(lose)
            if last:
                self.place[win], self.place[lose] = "champion", "runner_up"
        self.alive = winners
        self.consolation = losers if self.round == PLAYOFF_ROUNDS - 2 else []
        self.round += 1


def prize(place: str | None, first: bool) -> float:
    """The share of the pool: the regular season's 1st, and a playoff place."""
    return PRIZE_SHARES["regular_season"] * first + PRIZE_SHARES.get(place or "", 0.0)


def smoothed_prize(p: list[float]) -> float:
    """The playoffs' expected share with P(win) `p` in each of the 3 rounds, whoever the opponent:
    the title (win all 3), runner-up (2 then lose), third (win 1, lose 1, win the 3rd-place game)."""
    p1, p2, p3 = p
    return p1 * p2 * (p3 * PRIZE_SHARES["champion"] + (1 - p3) * PRIZE_SHARES["runner_up"]) \
        + p1 * (1 - p2) * p3 * PRIZE_SHARES["third"]


def prize_worth(means: list[float], sds: list[float], me: int, opponents: list[int], sims: int = 20000,
                seed: int = 7) -> tuple[float, list[float]]:
    """(a regular-season win's worth in the prize, each playoff week's worth): seasons simulated
    with each team's weekly score normal(mean, sd), my opponents `opponents` week by week, the
    others paired at random. A regular week's worth: E[prize | won it] - E[prize | lost it],
    averaged over the weeks; a playoff week's: the same over the seasons I play a game that
    matters that week, x the share of seasons I do (the final and the 3rd-place game in week 26)."""
    rng = np.random.default_rng(seed)
    n = len(means)
    mu, sd = np.array(means), np.array(sds)
    wins = np.zeros((sims, n))
    pf = np.zeros((sims, n))
    won = np.zeros((sims, len(opponents)), dtype=bool)
    rows = np.arange(sims)
    for k, opp in enumerate(opponents):
        score = rng.normal(mu, sd, size=(sims, n))
        pf += score
        others = np.array([u for u in range(n) if u not in (me, opp)])
        order = others[rng.random((sims, len(others))).argsort(axis=1)]
        for a, b in zip(order[:, 0::2].T, order[:, 1::2].T):
            a_won = score[rows, a] > score[rows, b]
            wins[rows, a] += a_won
            wins[rows, b] += ~a_won
        mine = score[:, me] > score[:, opp]
        won[:, k] = mine
        wins[:, me] += mine
        wins[:, opp] += ~mine
    seeds = np.lexsort((-pf, -wins))  # per row, teams best first
    first = seeds[:, 0] == me
    prizes = np.zeros(sims)
    played = np.zeros((sims, PLAYOFF_ROUNDS), dtype=bool)  # a game that matters that week
    won_po = np.zeros((sims, PLAYOFF_ROUNDS), dtype=bool)
    stakes = np.zeros((sims, PLAYOFF_ROUNDS))
    draws = rng.normal(mu, sd, size=(sims, PLAYOFF_ROUNDS, n))
    for i in range(sims):
        top = list(seeds[i, :PLAYOFF_TEAMS])
        if me not in top:
            prizes[i] = prize(None, first[i])
            continue
        b = Bracket(top)
        for r in range(PLAYOFF_ROUNDS):
            game = next(((a, c, kind) for a, c, kind in b.games() if me in (a, c)), None)
            if game:
                played[i, r] = True
                stakes[i, r] = 1.0 if game[2] == "title" else 0.0
            b.play(draws[i, r])
            if game:
                won_po[i, r] = me in b.alive or b.place.get(me) in ("champion", "third")
        prizes[i] = prize(b.place.get(me), first[i])
    reg = [float(prizes[won[:, k]].mean() - prizes[~won[:, k]].mean())
           for k in range(len(opponents)) if won[:, k].any() and (~won[:, k]).any()]
    po = []
    for r in range(PLAYOFF_ROUNDS):
        if r < PLAYOFF_ROUNDS - 1:
            sel = played[:, r]
            w_, l_ = sel & won_po[:, r], sel & ~won_po[:, r]
            po.append(float((prizes[w_].mean() - prizes[l_].mean()) * sel.mean()) if w_.any() and l_.any() else 0.0)
        else:  # the last week decides only its game: the final's 0.25, the 3rd-place game's 0.10
            final = (played[:, r] & (stakes[:, r] == 1.0)).mean()
            third = (played[:, r] & (stakes[:, r] == 0.0)).mean()
            po.append(float(final * (PRIZE_SHARES["champion"] - PRIZE_SHARES["runner_up"])
                            + third * PRIZE_SHARES["third"]))
    return (mean(reg) if reg else 0.0), po


def standings_weight(strengths: dict[int, tuple[float, float]], me: int, record: dict[int, dict],
                     my_opponents: list[int], weeks_left: list[int], sims: int = LEVERAGE_SIMS,
                     seed: int = 7) -> tuple[float, float]:
    """(this week's leverage, the typical week left's): P(playoffs | win it) - P(playoffs | lose
    it), the seasons simulated by engine.season._season from `record` (team -> {"w", "pf"}) over
    `weeks_left` (1-based; this week first, `my_opponents[w - 1]` mine)."""
    names = [me] + sorted(u for u in strengths if u != me)
    named = {u: str(u) for u in names}
    st = {named[u]: v for u, v in strengths.items()}
    rec = {named[u]: v for u, v in record.items()}
    sched = tuple(named[o] for o in my_opponents)
    run = lambda p: season_odds._season([named[u] for u in names], st, rec, weeks_left, sched, p, sims, seed)
    made1, _, _, won1, *_ = run(1.0)
    made0, _, _, won0, *_ = run(0.0)
    leverage = float(made1.mean() - made0.mean())
    later = []
    for made, won in ((made1, won1), (made0, won0)):
        for k in range(1, len(weeks_left)):
            col = won[:, k]
            if col.any() and (~col).any():
                later.append(float(made[col].mean() - made[~col].mean()))
    typical = mean(later) if len(weeks_left) - 1 >= MIN_TYPICAL_WEEKS and later else None
    return leverage, typical


def leverage_weight(leverage: float, typical: float | None) -> float:
    """This week's weight next to a typical week left, clipped (LEVERAGE_CLIP); 1 without a typical."""
    if not typical or typical <= 0:
        return 1.0
    return min(max(leverage / typical, LEVERAGE_CLIP[0]), LEVERAGE_CLIP[1])


def playoff_price(used: int, w: int, first_playoff: int, bar: float = PRICE_RULE[1],
                  k: float = PRICE_RULE[2]) -> float:
    """addprice.pacing_price in the playoffs: the bar x (the even pace, the reserve over the 3 weeks,
    / the pace the adds left allow) ** k; every add left of the season's 36 is the playoffs'."""
    left = SEASON_ADDS - used
    if left <= 0:
        return math.inf
    need = left / (first_playoff + PLAYOFF_ROUNDS - w)
    even = (SEASON_ADDS - R.REGULAR_ADDS) / PLAYOFF_ROUNDS
    return bar * (even / need) ** k


# --- the replay ---------------------------------------------------------------------------------

_SEASON = None


def _the_season():
    global _SEASON
    if _SEASON is None:
        _SEASON = R.Season()
    return _SEASON


def play_week(s, roster, w, m, t, pairs, field, mine_taken, others, opp_team, price_of, cap, n_weeks,
              known_until, scale, now_weight, used):
    """One week as "tenure daily" plays it: Monday's moves, then each day's with the week's adds
    left (replay.run_league's loop); `price_of(used)` and `cap(used)` the price and whether an add
    is left; `others`: players on the other teams' rosters (not addable). Returns (Monday's roster,
    the later rosters or None, the adds used after it)."""
    week_adds = 0
    kw = dict(known_until=known_until, scale=scale, now_weight=now_weight)
    for _ in range(MAX_ADDS_PER_WEEK):
        price = price_of(used)
        if price == math.inf or not cap(used):
            break
        move = R.best_move(s, roster, m, w, t, pairs, field.rosters, mine_taken | others, "tenure", 3, 0.5, n_weeks,
                           0, None, price, (), True, None, None, True, **kw)
        if move is None or move[0] < price:
            break
        _, add, drop, _ = move
        roster[roster.index(drop)] = add
        mine_taken.add(add)
        week_adds += 1
        used += 1
    first, later = list(roster), []
    this_week = set(first)
    opp_first, opp_later = field.rosters[w][opp_team], field.later[w][opp_team]
    for offset in DAYS:
        if week_adds >= MAX_ADDS_PER_WEEK or not cap(used):
            break
        day = m + dt.timedelta(days=offset)
        banked = (R.actual(s, first, m, later, days=offset, minimum=False),
                  R.actual(s, opp_first, m, opp_later, days=offset, minimum=False))
        before = list(roster)
        while week_adds < MAX_ADDS_PER_WEEK and cap(used):
            price = price_of(used)
            if price == math.inf:
                break
            move = R.best_move(s, roster, m, w, t, pairs, field.rosters, mine_taken | this_week | others, "tenure",
                               3, 0.5, n_weeks, 0, None, price, (), True, None, None, True, day=day, banked=banked,
                               **kw)
            if move is None or move[0] < price:
                break
            _, add, drop, _ = move
            roster[roster.index(drop)] = add
            mine_taken.add(add)
            this_week.add(add)
            week_adds += 1
            used += 1
        if roster != before:
            later.append((day, list(roster)))
    return first, (later or None), used


def team_strengths(s, rosters: dict[int, list[int]], m: dt.date, days: list[dt.date]) -> dict[int, tuple[float, float]]:
    """Each roster's projected (mean, sd) of a week over `days` (per 7 days)."""
    out = {}
    for u, r in rosters.items():
        week = R.Week(s, r, m, days)
        mu, var = week.total(days)
        f = 7 / max(len(days), 1)
        out[u] = (mu * f, math.sqrt(var * f) or 1.0)
    return out


class Field:
    """The other teams, week by week: Monday's rosters, the mid-week rosters (or None), the scores;
    `taken`: whether their rosters' players are off the market (the managed field)."""

    def __init__(self, rosters, later, scores, taken: bool):
        self.rosters, self.later, self.scores, self.taken = rosters, later, scores, taken
        self._others = {}

    def others(self, w: int, t: int) -> set[int]:
        """Players on the other teams' rosters in week `w` (empty for the lazy field)."""
        if not self.taken:
            return set()
        if (w, t) not in self._others:
            out = set()
            for u, r in enumerate(self.rosters[w]):
                if u != t:
                    out.update(r)
                    for _, rr in R.changes_of(self.later[w][u]):
                        out.update(rr)
            self._others[(w, t)] = out
        return self._others[(w, t)]


class League:
    """One replayed league: the draft, the pairings, the calendar, the lazy field."""

    def __init__(self, s, league_no: int, seed: int):
        self.s = s
        rng = random.Random(seed * 1000 + league_no)  # the same leagues as replay.py's
        rosters = draft(s.draft_pool(), 16, rng)
        self.drafted = {pid for r in rosters for ids in r.values() for pid in ids}
        self.mondays = s.mondays
        self.n_weeks = len(self.mondays)
        self.n_reg = self.n_weeks - PLAYOFF_ROUNDS
        order = list(range(16))
        self.pairs = []
        for _ in self.mondays:
            rng.shuffle(order)
            self.pairs.append({a: b for a, b in zip(order[::2], order[1::2])}
                              | {b: a for a, b in zip(order[::2], order[1::2])})
        self.game_weeks = [w for w in range(self.n_reg)
                           if any(self.mondays[w] <= d < self.mondays[w] + dt.timedelta(days=7)
                                  for ds in s.team_days.values() for d in ds)]
        lazy_rosters = [[pid for ids in r.values() for pid in ids] for r in rosters]
        by_week, scores = [], []
        taken = set(self.drafted)
        for m in self.mondays:
            lazy_rosters = [R.lazy(s, r, m, taken) for r in lazy_rosters]
            by_week.append([list(r) for r in lazy_rosters])
            scores.append([R.actual(s, r, m) for r in lazy_rosters])
        self.lazy = Field(by_week, [[None] * 16 for _ in self.mondays], scores, taken=False)
        self.playoff_days = {self.mondays[self.n_reg] + dt.timedelta(days=i) for i in range(7 * PLAYOFF_ROUNDS)}


def manage(L: League, field: Field, t: int, name: str, derived: float, bracket: bool, seed: int,
           league_no: int) -> dict:
    """Team `t`'s season under variant `name` against `field`: the regular season, then (with
    `bracket`) the playoffs if it makes them, else every week against its random pairing (the
    managed field's first pass). Returns its weekly rosters and scores and the outcome."""
    s, mondays, n_reg, pairs = L.s, L.mondays, L.n_reg, L.pairs
    weight, use_standings = VARIANTS[name]
    if weight == "derived":
        weight = derived
    scale = {d: weight for d in L.playoff_days} if weight else None
    roster = list(L.lazy.rosters[0][t])
    used = 0
    mine_taken = set(L.drafted)
    scores = [list(row) for row in field.scores]  # this team's scores replace the field's
    firsts, laters = [None] * L.n_weeks, [None] * L.n_weeks
    adds_reg, b, seeds, first, weights, typical = None, None, None, False, [], None
    strengths_cache = {}
    for w, m in enumerate(mondays):
        playoff = w >= n_reg
        if w == n_reg:
            adds_reg = used
            if bracket:
                wins, pf = standings(scores, pairs, L.game_weeks)
                seeds = seeding(wins, pf)
                first = seeds[0] == t
                if t not in seeds[:PLAYOFF_TEAMS]:
                    break
                b = Bracket(seeds)
        others = field.others(w, t)
        if w:  # a goalie who lost his role is replaced (as the lazy managers do)
            for i, pid in enumerate(list(roster)):
                if pid in s.goalie_ids and s.share(pid, m) < R.LOST_ROLE:
                    new = R.best_goalie(s, m, mine_taken | set(roster) | others)
                    if new:
                        roster[i] = new
                        used += 1
        week_pairs = pairs
        if playoff:
            opp_team = b.opponent(t) if b else None
            if opp_team is None:
                opp_team = pairs[w][t]
            else:
                week_pairs = list(pairs)
                week_pairs[w] = {**pairs[w], t: opp_team}
            price_of = lambda u, w=w: playoff_price(u, w, n_reg)
            cap = lambda u: u < SEASON_ADDS
            known_until, day_scale, now_weight = w + 1, None, 1.0
        else:
            opp_team = pairs[w][t]
            price_of = lambda u, w=w: R.monday_price(PRICE_RULE, u, w, n_reg, [], None)
            cap = lambda u: u < R.REGULAR_ADDS
            known_until, day_scale, now_weight = n_reg, scale, 1.0
            if use_standings and w in L.game_weeks:
                now_weight, typical = _standings_weight(L, field, t, w, m, roster, scores, typical, seed, league_no,
                                                        strengths_cache)
                weights.append(now_weight)
        first_r, later, used = play_week(s, roster, w, m, t, week_pairs, field, mine_taken, others, opp_team,
                                         price_of, cap, L.n_weeks, known_until, day_scale, now_weight, used)
        firsts[w], laters[w] = first_r, later
        scores[w][t] = R.actual(s, first_r, m, later)
        if playoff and b:
            b.play(scores[w])
    if adds_reg is None:
        adds_reg = used
    result = {"firsts": firsts, "laters": laters, "scores": [scores[w][t] for w in range(L.n_weeks)]}
    if not bracket:
        return result
    wins, pf = standings(scores, pairs, L.game_weeks)
    made_po = t in seeds[:PLAYOFF_TEAMS]
    place = b.place.get(t) if b else None
    smooth = po_pts = None
    if made_po:
        field_teams = seeds[:PLAYOFF_TEAMS]
        p = [sum(scores[w][t] > scores[w][u] for u in field_teams if u != t) / (len(field_teams) - 1)
             for w in range(n_reg, L.n_weeks)]
        smooth = smoothed_prize(p)
        po_pts = mean(scores[w][t] for w in range(n_reg, L.n_weeks))
    gw = L.game_weeks
    result.update({
        "wins": wins[t], "pf": pf[t] / len(gw), "made": made_po, "seed": seeds.index(t) + 1,
        "first": first, "place": place, "title": place == "champion", "prize": prize(place, first),
        "smooth": PRIZE_SHARES["regular_season"] * first + (smooth or 0.0), "po_pts": po_pts,
        "adds_reg": adds_reg, "adds_po": used - adds_reg, "weights": weights,
        "weekly": [scores[w][t] for w in gw],
        "lazy_weekly": [[scores[w][u] for w in gw] for u in range(16) if u != t],
        "opponents": [pairs[w][t] - (pairs[w][t] > t) for w in gw],
    })
    return result


def run_league(args: tuple) -> dict:
    """One league: each managed team under each variant, through the playoffs, against the lazy
    field (replay.py's) or the managed one (every team's first-pass season under the reference)."""
    league_no, seed, names, managed, derived, field_kind, *rest = args
    open_pool = bool(rest and rest[0])
    s = _the_season()
    R.OPP_WEEKS.clear()
    L = League(s, league_no, seed)
    field = L.lazy
    if field_kind == "managed":
        runs = [manage(L, L.lazy, u, REFERENCE, derived, False, seed, league_no) for u in range(16)]
        field = Field([[runs[u]["firsts"][w] for u in range(16)] for w in range(L.n_weeks)],
                      [[runs[u]["laters"][w] for u in range(16)] for w in range(L.n_weeks)],
                      [[runs[u]["scores"][w] for u in range(16)] for w in range(L.n_weeks)], taken=not open_pool)
        R.OPP_WEEKS.clear()  # the opponents' Weeks were the lazy rosters'
        print(f"league {league_no + 1}: the managed field done", flush=True)
    out = {}
    for t in range(managed):
        for name in names:
            res = manage(L, field, t, name, derived, True, seed, league_no)
            for k in ("firsts", "laters", "scores"):
                res.pop(k)
            out[(t, name)] = res
        print(f"league {league_no + 1}: team {t + 1}/{managed} done", flush=True)
    return out


def _standings_weight(L, field, t, w, m, roster, scores, typical, seed, league_no, cache):
    """This week's standings leverage over a typical week left's (standings_weight), the typical
    one kept from the last week that had MIN_TYPICAL_WEEKS left."""
    days = [m + dt.timedelta(days=i) for i in range((L.mondays[L.n_reg] - m).days)]
    if w not in cache:
        cache[w] = team_strengths(L.s, dict(enumerate(field.rosters[w])), m, days)
    strengths = dict(cache[w])
    strengths[t] = team_strengths(L.s, {t: roster}, m, days)[t]
    done = [x for x in L.game_weeks if x < w]
    wins, pf = standings(scores, L.pairs, done)
    record = {u: {"w": wins[u], "pf": pf[u]} for u in range(16)}
    left = [x for x in L.game_weeks if x >= w]
    my_opponents = [L.pairs[x][t] for x in left]
    leverage, typ = standings_weight(strengths, t, record, my_opponents, list(range(1, len(left) + 1)),
                                     seed=seed * 1000 + league_no * 100 + w)
    typical = typ if typ is not None else typical
    return leverage_weight(leverage, typical), typical


# --- the report ---------------------------------------------------------------------------------

def _mean_se(xs: list[float]) -> tuple[float, float]:
    if not xs:
        return 0.0, 0.0
    mu = mean(xs)
    return mu, (math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1) / len(xs)) if len(xs) > 1 else 0.0)


def report(results: dict, reference: str) -> str:
    """Each variant against the reference, paired by (seed, league, team)."""
    names = sorted({k[-1] for k in results}, key=lambda n: (n != reference, n))
    teams = sorted({k[:-1] for k in results if k[-1] == reference})
    lines = [f"{len(teams)} managed teams ({len({k[:2] for k in teams})} leagues), 2025-26 through the playoffs; "
             f"paired against {reference!r}", "",
             f"{'variant':16}{'n':>5}{'prize':>8}{'vs ref':>9}{'SE':>7}{'smooth':>8}{'vs ref':>9}{'SE':>7}"
             f"{'playoffs':>10}{'vs':>7}{'title':>7}{'vs':>7}{'1st':>6}{'vs':>7}{'wins':>7}{'vs':>7}{'SE':>6}"
             f"{'po pts vs':>10}{'SE':>6}{'adds':>11}"]
    ref = {k: results[(*k, reference)] for k in teams}
    for name in names:
        keys = [k for k in teams if (*k, name) in results]
        if not keys:
            continue
        rows = [results[(*k, name)] for k in keys]
        base = [ref[k] for k in keys]
        d = lambda f: _mean_se([f(a) - f(b) for a, b in zip(rows, base)])
        prize_d, smooth_d, wins_d = d(lambda r: r["prize"]), d(lambda r: r["smooth"]), d(lambda r: r["wins"])
        made_d, title_d, first_d = d(lambda r: r["made"]), d(lambda r: r["title"]), d(lambda r: r["first"])
        both = [(a["po_pts"], b["po_pts"]) for a, b in zip(rows, base) if a["made"] and b["made"]]
        po_d = _mean_se([a - b for a, b in both])
        lines.append(
            f"{name:16}{len(rows):5}{mean(r['prize'] for r in rows):8.3f}{prize_d[0]:+9.3f}{prize_d[1]:7.3f}"
            f"{mean(r['smooth'] for r in rows):8.3f}{smooth_d[0]:+9.3f}{smooth_d[1]:7.3f}"
            f"{mean(r['made'] for r in rows):10.1%}{made_d[0]:+7.1%}{mean(r['title'] for r in rows):7.1%}"
            f"{title_d[0]:+7.1%}{mean(r['first'] for r in rows):6.1%}{first_d[0]:+7.1%}"
            f"{mean(r['wins'] for r in rows):7.2f}{wins_d[0]:+7.2f}{wins_d[1]:6.2f}{po_d[0]:+10.1f}{po_d[1]:6.1f}"
            f"{mean(r['adds_reg'] for r in rows):6.1f}+{mean(r['adds_po'] for r in rows):3.1f}")
    lines += ["", "prize: realized share of the pool; smooth: the playoffs' share at each week's P(win) against "
                  "the field; po pts: points a playoff week, teams in the playoffs under both; adds: regular + playoffs"]
    for name in names:
        ws = [x for k in teams if (*k, name) in results for x in results[(*k, name)]["weights"]]
        if ws:
            lines.append(f"{name}: this week's standings weight, mean {mean(ws):.2f}, "
                         f"share at 0 {sum(x == 0 for x in ws) / len(ws):.0%}, at the clip {sum(x >= LEVERAGE_CLIP[1] for x in ws) / len(ws):.0%}")
    return "\n".join(lines)


def derive(results: dict, reference: str, sims: int = 4000) -> str:
    """The playoff weeks' worth in the prize next to a regular week's (prize_worth), each managed
    team's season simulated from its and the field's realized weekly mean and spread."""
    regs, pos = [], []
    for key, r in results.items():
        if key[-1] != reference:
            continue
        me = 15
        weekly = r["lazy_weekly"] + [r["weekly"]]
        means = [mean(x) for x in weekly]
        sds = [float(np.std(x, ddof=1)) for x in weekly]
        reg, po = prize_worth(means, sds, me, r["opponents"], sims=sims, seed=len(regs) + 1)
        regs.append(reg)
        pos.append(po)
    reg = mean(regs)
    po = [mean(p[i] for p in pos) for i in range(PLAYOFF_ROUNDS)]
    out = [f"{len(regs)} managed seasons (the reference's): a regular-season win is worth {reg:.4f} of the pool",
           "  playoff weeks: " + ", ".join(f"week {24 + i} {x:.4f}" for i, x in enumerate(po)),
           f"  a playoff week / a regular week: {mean(po) / reg:.2f} (the three together = {sum(po) / reg:.1f} regular weeks)"]
    # The same for a team as strong as an average one in an even league, for the live context.
    rng = np.random.default_rng(3)
    even = []
    for i in range(20):
        means = list(rng.normal(250.0, 18.5, 16))
        means[0] = 250.0
        opps = [int(x) for x in rng.integers(1, 16, 23)]
        even.append(prize_worth(means, [35.0] * 16, 0, opps, sims=sims, seed=100 + i))
    er, ep = mean(e[0] for e in even), [mean(e[1][i] for e in even) for i in range(PLAYOFF_ROUNDS)]
    out.append(f"  an average team in a league spread like ours (tau 18.5, sigma 35, 23 weeks): regular {er:.4f}, "
               "playoff weeks " + ", ".join(f"{x:.4f}" for x in ep) + f", ratio {mean(ep) / er:.2f}")
    return "\n".join(out)


def _load(paths: list[str]) -> dict:
    results = {}
    for p in paths:
        with open(p) as f:
            for row in json.load(f):
                results[tuple(row["key"])] = row["value"]
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--leagues", type=int, default=2)
    parser.add_argument("--first-league", type=int, default=0)
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--teams", type=int, default=16, help="teams managed per league")
    parser.add_argument("--variants", nargs="*", default=list(VARIANTS))
    parser.add_argument("--derived", type=float, default=3.0, help="the playoff weight of 'playoffs xD'")
    parser.add_argument("--reference", default=REFERENCE)
    parser.add_argument("--field", choices=("managed", "lazy"), default="managed",
                        help="the other teams: every team's first-pass season under the reference, or lazy")
    parser.add_argument("--open-pool", action="store_true",
                        help="the managed field's players stay addable (as in its own first pass): an average team")
    parser.add_argument("--out", help="write the results (JSON) here")
    parser.add_argument("--report", nargs="*", help="report on results files instead of running")
    parser.add_argument("--derive", nargs="*", help="the derived playoff weight from results files")
    args = parser.parse_args()
    if args.report:
        print(report(_load(args.report), args.reference))
        return
    if args.derive:
        print(derive(_load(args.derive), args.reference))
        return
    names = [args.reference] + [v for v in args.variants if v != args.reference]
    jobs = [(k, args.seed, names, args.teams, args.derived, args.field, args.open_pool)
            for k in range(args.first_league, args.first_league + args.leagues)]
    results = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for job, out in zip(jobs, pool.map(run_league, jobs)):
            results.update({(args.seed, job[0], t, name): v for (t, name), v in out.items()})
            if args.out:
                with open(args.out, "w") as f:
                    json.dump([{"key": list(k), "value": v} for k, v in results.items()], f)
    print(report(results, args.reference))


if __name__ == "__main__":
    main()
