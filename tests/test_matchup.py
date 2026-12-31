import dataclasses
import math
import datetime as dt
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from clients.nhl_client import ScheduledGame
from clients.dfo_lines import LineInfo
from engine import availability, ir, matchup, plan, tenure
from engine.addprice import AddPrice
from league.roster import RosterPlayer

UTC = dt.timezone.utc
MON, TUE = dt.date(2026, 11, 9), dt.date(2026, 11, 10)


WED = dt.date(2026, 11, 11)


def _game(date, home, away):
    return ScheduledGame(hash((date, home)), dt.datetime.combine(date, dt.time(23, 0), UTC), home, away)


@dataclass
class _Proj:
    xfp: float


class FakeContext:
    today = MON
    team_starts: dict = {}
    last_results: dict = {}
    skater_games: dict = {}
    goalie_games: dict = {}
    xfp = {1: 4.0, 2: 2.0, 9: 3.0, 11: 4.0}

    def skater(self, pid, position):
        return _Proj(self.xfp.get(pid, 1.0))

    def goalie_start(self, pid, team, opp, home):
        return {"xfp": 9.0}

    def prior_start_share(self, pid):
        return 0.9

    def durability(self, pid):
        return 1.0

    def games_missed(self, pid, team):
        return 0


def test_at_least_counts_goalie_games_already_played():
    assert matchup._at_least([0.5, 0.5], 0, 3) == 0
    assert matchup._at_least([0.5, 0.5], 1, 3) == pytest.approx(0.25)
    assert matchup._at_least([], 3, 3) == 1


def test_a_third_goalie_fills_in_when_one_of_the_best_two_sits():
    # Three goalies play tonight; whoever starts fills the 2 G slots, best first.
    playing = [((0.5 * 9.0, 0.0, 0.5), 1), ((0.5 * 8.0, 0.0, 0.5), 2), ((0.5 * 7.0, 0.0, 0.5), 3)]
    dist, mean_pts, _var, credit = matchup._goalie_night(playing, 2)
    assert dist == pytest.approx([0.125, 0.375, 0.5])  # 2 counted unless 2+ of 3 sit
    assert sum(k * q for k, q in enumerate(dist)) == pytest.approx(1.375)  # the old top two: 1.0
    assert credit[1] == pytest.approx((4.5, 0.5))  # the best counts whenever he starts
    assert credit[3] == pytest.approx((7.0 * 0.375, 0.375))  # the third when he starts and one of the others sits
    assert mean_pts == pytest.approx(sum(pts for pts, _ in credit.values()))
    # Two or fewer: the same as counting each start.
    assert matchup._goalie_night(playing[:2], 2)[0] == pytest.approx([0.25, 0.5, 0.25])
    nights = [matchup._goalie_night(playing, 2)[0]] * 2
    assert matchup._at_least_nights(nights, 0, 3) == pytest.approx(1 - 0.125 ** 2 - 2 * 0.125 * 0.375
                                                                   - 0.375 ** 2 - 2 * 0.125 * 0.5)
    assert matchup._at_least_nights([], 3, 3) == 1


def test_win_probability_is_even_for_equal_teams_and_rises_with_the_lead():
    team = matchup.TeamWeek("a", 0, 150, 400, 30, 0, 4, 1.0)
    ahead = matchup.TeamWeek("b", 0, 180, 400, 30, 0, 4, 1.0)
    assert matchup.win_prob(team, team) == pytest.approx(0.5)
    assert 0.8 < matchup.win_prob(ahead, team) < 0.95


def test_project_uses_each_days_best_lineup_and_the_goalie_minimum():
    roster = [RosterPlayer(1, "Skater", "BOS", ["C"], "C"), RosterPlayer(8, "Goalie", "TOR", ["G"], "G")]
    schedule = {MON: [_game(MON, "BOS", "TOR")], TUE: [_game(TUE, "TOR", "NJD")]}
    week = matchup.project("me", roster, FakeContext(), schedule, {}, {})
    assert week.player_games == 3
    # One skater game at 0.97 x 4; the goalie can't reach 3 games, so his points don't count.
    assert week.goalie_min_prob == 0
    assert week.expected == pytest.approx(0.97 * 4.0)


def test_each_players_part_adds_up_to_the_teams_week():
    """The dashboard's breakdown: lineup points per player, the bench's lost
    points, and the goalie minimum's cost reconcile to the projection."""
    roster = [RosterPlayer(1, "A", "BOS", ["C"], "C"), RosterPlayer(2, "B", "BOS", ["C"], "C"),
              RosterPlayer(3, "C", "BOS", ["C"], "BN"), RosterPlayer(8, "G1", "TOR", ["G"], "G"),
              RosterPlayer(9, "G2", "NJD", ["G"], "G")]
    schedule = {MON: [_game(MON, "BOS", "TOR")], TUE: [_game(TUE, "TOR", "NJD")], WED: [_game(WED, "NJD", "BOS")]}
    week = matchup.project("me", roster, FakeContext(), schedule, {}, {})
    parts = week.by_player
    assert parts[3][0] == 0 and parts[3][2] > 0  # the third C: every game on the bench
    assert parts[1][1] == 2  # lineup games
    total = sum(v[0] for v in parts.values()) - week.goalie_lost
    assert total == pytest.approx(week.expected - week.so_far)
    assert 0 < week.goalie_lost < parts[8][0] + parts[9][0]  # 4 starts at 0.9: the minimum may fail


def _this_week(roster, opponent, pool, ctx, schedule, lines, future, weeks_after, max_moves, price,
               available_from=None, candidates=None):
    """The plan's moves made with this week's adds (engine/plan.search), on a
    week starting MON: what best_moves returned before the plan (2026-10-09)."""
    if candidates is None:
        candidates = matchup.shortlist(pool, ctx, schedule, lines, {}, available_from)
    planned = plan.search(roster, opponent, candidates, ctx, schedule, lines, {}, future, weeks_after, price,
                          max_moves, MON, MON + dt.timedelta(days=7), WED, available_from=available_from)
    return [q.move for q in planned if q.why in ("now", "spare", "held")]


def _price(lam, later_weight=0.0):
    return AddPrice(lam=lam, later_weight=later_weight, pace=1.3)


def test_best_move_fills_an_open_spot_with_the_free_agent_who_plays():
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "TOR")], TUE: [_game(TUE, "NYR", "PHI")]}
    pool = [RosterPlayer(9, "Streamer", "NYR", ["C"]), RosterPlayer(10, "Idle", "SEA", ["C"])]
    later = {}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    moves = _this_week(roster, opponent, pool, FakeContext(), schedule, {}, later, 0, 2, _price(0.01))
    assert [(m.add.id, m.drop) for m in moves] == [(9, None)]
    assert moves[0].week_gain == pytest.approx(0.97 * 3.0)
    assert moves[0].win_after > moves[0].win_before


def test_adds_used_counts_the_ledger_by_week():
    adds = [{"id": 1, "date": "2026-11-09"}, {"id": 2, "date": "2026-11-02"}]
    assert matchup.adds_used(adds, [MON, TUE]) == (2, 1)
    assert matchup.max_moves(2, 1) == 1 and matchup.max_moves(36, 0) == 0


def test_an_empty_starting_slot_is_filled_before_adding_bench_depth():
    # The D slots are empty; a lesser defenseman beats a better forward who'd sit.
    roster = [RosterPlayer(1, "C1", "BOS", ["C"], "C"), RosterPlayer(11, "C2", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "NYR")]}
    pool = [RosterPlayer(9, "Forward", "NYR", ["C"]), RosterPlayer(2, "Defenseman", "NYR", ["D"])]
    later = {WED: [_game(WED, "BOS", "NYR")]}  # everyone plays: the forward would sit
    opponent = matchup.TeamWeek("them", 0, 8.0, 10.0, 2, 3, 0, 1.0)
    moves = _this_week(roster, opponent, pool, FakeContext(), schedule, {}, later, 10, 1, _price(0.01))
    assert [m.add.id for m in moves] == [2]


def test_never_drops_below_three_goalies_for_a_skater():
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C")] + [
        RosterPlayer(20 + i, f"G{i}", "SEA", ["G"], "BN") for i in range(3)]
    roster += [RosterPlayer(30 + i, f"F{i}", "BOS", ["C"], "BN") for i in range(10)]
    schedule = {MON: [_game(MON, "NYR", "PHI")]}
    pool = [RosterPlayer(9, "Streamer", "NYR", ["C"])]
    later = {}
    opponent = matchup.TeamWeek("them", 0, 1.0, 10.0, 2, 3, 0, 1.0)  # a close week, so a streamer is worth it
    moves = _this_week(roster, opponent, pool, FakeContext(), schedule, {}, later, 0, 1, _price(0.001))
    assert moves and not moves[0].drop.is_goalie


def test_a_waiver_claim_only_counts_from_the_day_it_clears():
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "NYR", "BOS")]}
    pool = [RosterPlayer(9, "Claim", "NYR", ["C"])]
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    moves = _this_week(roster, opponent, pool, FakeContext(), schedule, {}, {}, 0, 1, _price(0.001), {9: TUE})
    assert moves[0].week_gain == pytest.approx(0.97 * 3.0)  # Tuesday's game only
    assert moves[0].plays_from == TUE
    assert "on waivers: claim him, he plays from Tue 10 Nov" in matchup.move_text(moves[0])


def test_a_drop_whose_game_has_started_waits_for_tomorrow():
    """Yahoo locks a player once his game starts: he can't be dropped that day
    (Nico, 2026-12-20: the plan said drop Knight today, after his game)."""
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C")] + [
        RosterPlayer(20 + i, f"G{i}", "SEA", ["G"], "BN") for i in range(3)]
    roster += [RosterPlayer(30 + i, f"F{i}", "BOS", ["C"], "BN") for i in range(10)]
    schedule = {MON: [_game(MON, "BOS", "PHI"), _game(MON, "NYR", "TOR")], TUE: [_game(TUE, "NYR", "SEA")]}
    pool = [RosterPlayer(9, "Streamer", "NYR", ["C"])]
    opponent = matchup.TeamWeek("them", 0, 1.0, 10.0, 2, 3, 0, 1.0)
    ctx = FakeContext()
    free = matchup.candidate_moves(roster, opponent, pool, ctx, schedule, {}, {}, {}, 0)[0]
    assert free.plays_from is None and not free.locked
    ctx.locked = {p.id: TUE for p in roster if p.team == "BOS"}  # BOS's game tonight has started
    moves = matchup.candidate_moves(roster, opponent, pool, ctx, schedule, {}, {}, {}, 0)
    locked = next(m for m in moves if m.drop.team == "BOS")
    assert locked.plays_from == TUE and locked.locked == locked.drop.name
    assert locked.week_gain < free.week_gain  # the streamer's Monday game is lost
    planned = plan.search(roster, opponent, pool, ctx, schedule, {}, {}, {}, 0, _price(0.001), 1, MON,
                          MON + dt.timedelta(days=7), WED)
    assert planned and all(q.when >= TUE for q in planned if q.move.drop.team == "BOS")
    assert "game today has started (locked in Yahoo): make it Tue 10 Nov" in matchup.move_text(locked)
    # A waiver day later than the lock is still a claim.
    assert matchup.first_day(ctx, pool[0], roster[1], WED) == (WED, "")
    assert matchup.first_day(ctx, pool[0], roster[0], None) == (TUE, "Star")


def test_a_move_is_worth_an_add_when_its_win_probability_now_and_later_beats_the_price():
    fa = RosterPlayer(9, "FA", "NYR", ["C"])
    close = matchup.Move(fa, None, 5.0, 0.0, 0.0, 3, 0.50, 0.56)  # +6 win-pts this week
    lopsided = matchup.Move(fa, None, 5.0, 0.0, 0.0, 3, 0.05, 0.06)  # the same points in a lost week: +1
    keeper = matchup.Move(fa, None, 0.0, 10.0, 8.0, 3, 0.05, 0.05, later_weight=0.008)  # +8 later
    price = _price(0.04)
    assert matchup.rejection(close, price) is None
    assert matchup.rejection(lopsided, price) == "worth 1.0 win-pts, under the 4.0 an add costs"
    assert matchup.rejection(keeper, price) is None


def test_a_hopeless_week_gets_no_streamer():
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "TOR")], TUE: [_game(TUE, "NYR", "PHI")]}
    pool = [RosterPlayer(9, "Streamer", "NYR", ["C"])]
    opponent = matchup.TeamWeek("them", 0, 60.0, 10.0, 20, 3, 0, 1.0)
    assert _this_week(roster, opponent, pool, FakeContext(), schedule, {}, {}, 0, 2, _price(0.02)) == []


@dataclass
class _Log:
    date: dt.date
    stats: dict
    started: bool = True


def test_an_added_players_earlier_games_dont_count_for_you():
    # The free agent had a big Monday; on Tuesday his points can't come with him.
    ctx = FakeContext()
    ctx.today = TUE
    ctx.skater_games = {9: [_Log(MON, {"g": 3})]}
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "NYR", "BOS")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    moves = matchup.candidate_moves(roster, opponent, [RosterPlayer(9, "Hot", "NYR", ["C"])], ctx, schedule,
                                    {}, {}, future={}, weeks_after=0)
    assert moves[0].week_gain == pytest.approx(0.97 * 3.0)  # Tuesday's game only


def _team(expected):
    return matchup.TeamWeek("t", 10.0, expected, 400.0, 20, 2, 2, 1.0)


def test_the_stance_names_an_even_week_even():
    # 173 - 173 read "ahead (50%), protect the lead: you're 0 expected points up" (the dashboard's stance).
    assert matchup.stance(0.505) == "even" and matchup.stance(0.495) == "even"
    assert matchup.stance(0.04) == "lost" and matchup.stance(0.3) == "chase" and matchup.stance(0.7) == "protect"


def test_a_streamer_is_shortlisted_for_games_on_nights_his_slot_is_open():
    # Neither D plays Monday in the biggest numbers, but only the one on the open night fits.
    pool = [RosterPlayer(40 + i, f"Busy {i}", "BOS", ["D"]) for i in range(10)] + [RosterPlayer(60, "Fit", "SEA", ["D"])]
    schedule = {MON: [_game(MON, "BOS", "TOR")], TUE: [_game(TUE, "SEA", "NJD")]}
    open_days = {MON: {"C"}, TUE: {"D"}}
    picked = matchup.shortlist(pool, FakeContext(), schedule, {}, {}, open_days=open_days)
    assert 60 in [p.id for p in picked]
    assert 60 not in [p.id for p in matchup.shortlist(pool, FakeContext(), schedule, {}, {})]


def test_a_streamer_counts_only_points_that_reach_the_lineup():
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["D"], "D")]
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "SEA", "BOS")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    pool = [RosterPlayer(9, "Wing", "NYR", ["LW"]), RosterPlayer(11, "Dman", "SEA", ["D"])]
    ranked = matchup.candidate_moves(roster, opponent, pool, FakeContext(), schedule, {}, {}, future={}, weeks_after=0)
    found = matchup.streamers(roster, ranked, FakeContext(), schedule, {}, {}, {})
    assert {s["position"]: s["move"].add.id for s in found} == {"LW": 9, "D": 11}
    assert all(s["move"].drop is None for s in found)  # open roster spots first


def test_could_stream_lists_the_adds_worth_most_win_pts_whatever_their_position():
    # Two left wings worth more than the defenseman both show, best first (Nico, 2026-11-04: the best
    # player per position by points read as random); one row per free agent, his best move.
    ctx = FakeContext()
    ctx.xfp = {1: 4.0, 2: 2.0, 9: 3.0, 10: 5.0, 11: 0.5}
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["D"], "D")]
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "SEA", "BOS")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    pool = [RosterPlayer(9, "Wing", "NYR", ["LW"]), RosterPlayer(10, "Big Wing", "NYR", ["LW"]),
            RosterPlayer(11, "Dman", "SEA", ["D"])]
    ranked = matchup.candidate_moves(roster, opponent, pool, ctx, schedule, {}, {}, future={}, weeks_after=0)
    found = matchup.streamers(roster, ranked, ctx, schedule, {}, {}, {})
    ids = [s["move"].add.id for s in found]
    assert ids[:2] == [10, 9] and len(ids) == len(set(ids))
    assert [s["move"].value for s in found] == sorted((s["move"].value for s in found), reverse=True)


def test_a_streamer_who_joins_next_week_gets_nothing_this_week():
    # This week's adds are spent: he plays from Monday, so only next week's game counts.
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "NYR", "BOS")]}
    next_mon = MON + dt.timedelta(days=7)
    next_schedule = {next_mon: [_game(next_mon, "NYR", "PHI")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    pool = [RosterPlayer(9, "Wing", "NYR", ["LW"])]
    joins = {9: next_mon}
    ranked = matchup.candidate_moves(roster, opponent, pool, FakeContext(), schedule, {}, {}, future={},
                                     weeks_after=0, available_from=joins)
    assert ranked[0].week_gain == 0 and ranked[0].win_after == ranked[0].win_before
    [found] = matchup.streamers(roster, ranked, FakeContext(), schedule, next_schedule, {}, {},
                                available_from=joins)
    assert not any(9 in day for day in found["this_week"].lineups.values())
    assert 9 in found["next_week"].lineups[next_mon] and found["next_gain"] > 0


def test_a_deferred_adds_drop_keeps_playing_until_he_joins():
    # A claim from Tuesday: the drop plays Monday, the add from Tuesday, never both.
    star, wing = RosterPlayer(1, "Star", "NYR", ["LW"], "LW"), RosterPlayer(9, "Wing", "NYR", ["LW"])
    schedule = {MON: [_game(MON, "NYR", "PHI")], TUE: [_game(TUE, "NYR", "BOS")]}
    trial, joins, leaves = matchup._deferred([star], wing, star, TUE)
    week = matchup.project("me", trial, FakeContext(), schedule, {}, {}, joins=joins, so_far=(0, 0, 0), leaves=leaves)
    assert set(week.lineups[MON]) == {1} and set(week.lineups[TUE]) == {9}
    assert matchup._deferred([star], wing, star, None)[1:] == (None, None)


def test_drops_are_tried_per_group_so_a_weak_forward_is_considered():
    ctx = FakeContext()
    ctx.xfp = {1: 2.0, 2: 1.0, 3: 1.1, 4: 1.2, 5: 1.3, 6: 3.0}
    mine = [RosterPlayer(1, "Weak F", "BOS", ["C"], "C"), RosterPlayer(6, "Good F", "BOS", ["C"], "C")] + [
        RosterPlayer(i, f"D{i}", "BOS", ["D"], "D") for i in (2, 3, 4, 5)]
    # The two weakest D, then both forwards: per group, so the forwards are tried at all.
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {})] == [2, 3, 1, 6]


def test_every_goalie_is_tried_as_a_drop():
    # Three goalies, the dearest to lose (by today's cost: he starts tonight)
    # still tried, so a swap timed after his start is scored (Meriläinen, 2026-12-07).
    ctx = FakeContext()
    mine = [RosterPlayer(i, f"G{i}", "BOS", ["G"], "G") for i in (7, 8, 9)]
    costs = {7: 0.01, 8: 0.02, 9: 0.05}
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {}, costs)] == [7, 8, 9]
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {}, costs, all_goalies=False)] == [7, 8]


def test_my_most_benched_skater_is_tried_as_a_drop_too():
    ctx = FakeContext()
    ctx.xfp = {1: 2.0, 2: 1.0, 3: 5.0, 4: 6.0}
    mine = [RosterPlayer(i, f"P{i}", "BOS", ["C"], "C") for i in (1, 2, 3, 4)]
    # The cheapest two forwards, then the one with most of his points on the bench.
    benched = {1: 0.0, 2: 0.1, 3: 0.6, 4: 0.3}
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {}, benched=benched)] == [2, 1, 3]
    # Under BENCHED_SHARE, or already tried: nothing more.
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {}, benched={3: 0.2})] == [2, 1]
    assert [p.id for p in matchup.drop_candidates(mine, ctx, {}, benched={1: 0.9})] == [2, 1]


def test_a_third_center_behind_two_better_ones_can_be_swapped_for_a_d(monkeypatch):
    # Three C-only centers: the third starts only on the nights the first is
    # idle (Pinto behind Celebrini and Scheifele, 2026-10-15). The weak wing,
    # playing every fourth night, is cheaper to lose, so only the bench share
    # puts the third center among the drops tried, for a D in an open D slot.
    monkeypatch.setattr(matchup, "DROPS_PER_GROUP", 1)
    ctx = FakeContext()
    ctx.xfp = {1: 8.0, 2: 6.0, 3: 5.5, 4: 3.0, 9: 4.0}
    roster = [RosterPlayer(1, "First", "SJS", ["C"], "C"), RosterPlayer(2, "Second", "WPG", ["C"], "C"),
              RosterPlayer(3, "Third", "OTT", ["C"], "BN"), RosterPlayer(4, "Wing", "PHI", ["LW"], "LW")]
    days = [WED + dt.timedelta(days=i) for i in range(42)]
    future = {d: [_game(d, "WPG", "OTT")] + ([_game(d, "SJS", "BUF")] if i % 2 else [])
              + ([_game(d, "PHI", "NYR")] if i % 4 == 0 else []) for i, d in enumerate(days)}
    share = matchup.bench_shares(matchup.project("me", roster, ctx, future, {}, {}, True))
    assert share[3] == pytest.approx(0.5) and share[1] == share[4] == 0.0
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    fa = [RosterPlayer(9, "D", "OTT", ["D"])]
    moves = matchup.candidate_moves(roster, opponent, fa, ctx, {MON: []}, {}, {}, future, weeks_after=20,
                                    later_weight=0.01)
    assert {m.drop.id for m in moves if m.drop} == {4, 3}
    assert next(m for m in moves if m.drop and m.drop.id == 3).next_weeks > 0  # the D plays every night
    monkeypatch.setattr(matchup, "BENCHED_SHARE", 1.01)  # as before: the cheapest forward only
    moves = matchup.candidate_moves(roster, opponent, fa, ctx, {MON: []}, {}, {}, future, weeks_after=20,
                                    later_weight=0.01)
    assert {m.drop.id for m in moves if m.drop} == {4}


def test_streaming_spots_are_the_skaters_closest_to_waiver_level_at_their_position():
    ctx = FakeContext()
    ctx.xfp = {1: 5.0, 2: 2.0, 3: 2.6, 9: 4.6, 11: 1.9}  # 9: best free C, 11: best free D
    mine = [RosterPlayer(1, "Good C", "BOS", ["C"]), RosterPlayer(2, "Low D", "BOS", ["D"]),
            RosterPlayer(3, "Mid D", "BOS", ["D"])]
    free = [RosterPlayer(9, "FA C", "NYR", ["C"]), RosterPlayer(11, "FA D", "NYR", ["D"])]
    # The C scores most per game but sits only 0.4 above his waiver level; Mid D sits 0.7 above.
    assert matchup.streaming_spots(mine, free, ctx, {}) == {1, 2, 3}
    goalies = [RosterPlayer(20, "G1", "BOS", ["G"]), RosterPlayer(21, "G2", "BOS", ["G"])]
    ctx.prior_start_share = lambda pid: 0.3 if pid == 21 else 0.6
    assert matchup.streaming_spots(mine + goalies, free, ctx, {}) == {1, 2, 3}  # two goalies: both core
    third = RosterPlayer(22, "G3", "BOS", ["G"])
    assert matchup.streaming_spots(mine + goalies + [third], free, ctx, {}) == {1, 2, 3, 21}  # the weakest of three
    matchup_spots = matchup.STREAMING_SPOTS
    try:
        matchup.STREAMING_SPOTS = 2
        assert matchup.streaming_spots(mine, free, ctx, {}) == {1, 2}
    finally:
        matchup.STREAMING_SPOTS = matchup_spots


def test_a_moves_later_days_count_by_the_odds_the_add_is_still_mine_then(monkeypatch):
    # The free agent plays every day for 6 weeks; he'd be my lowest skater over
    # waiver level (Star is 1 a game above it), so he's likely streamed out soon.
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "SEA", ["C"], "C")]
    start = MON + dt.timedelta(days=7)
    future = {start + dt.timedelta(days=i): [_game(start + dt.timedelta(days=i), "NYR", "SEA")] for i in range(42)}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    fa = [RosterPlayer(9, "Streamer", "NYR", ["C"])]
    ctx = FakeContext()
    ctx.xfp = {1: 4.0, 2: 2.0, 9: 3.0}
    monkeypatch.setattr(tenure, "SURVIVAL", {"skater, lowest": (0.5, 0.0), "skater, 2nd lowest": (1.0,)})

    def move():
        return next(m for m in matchup.candidate_moves(roster, opponent, fa, ctx, {MON: []}, {}, {}, future,
                                                       weeks_after=20) if m.drop and m.drop.id == 2)

    lowest = move()
    # Week +1 at half (0.84 realized: no weeks ahead given), nothing after: he's gone.
    assert lowest.bin == "skater, lowest" and lowest.keep == 0.0 and lowest.held
    first_week = sum(v for d, v in matchup.project("me", matchup._swap(roster, fa[0], roster[1]), ctx, future, {},
                                                   {}, True).by_day.items() if d < start + dt.timedelta(days=7))
    base = sum(v for d, v in matchup.project("me", roster, ctx, future, {}, {}, True).by_day.items()
               if d < start + dt.timedelta(days=7))
    assert lowest.long_term == pytest.approx(0.5 * 0.84 * (first_week - base)) and lowest.long_term > 0
    ctx.xfp[1] = 2.5  # Star below him now: the add sits 2nd lowest and stays
    kept = move()
    assert kept.bin == "skater, 2nd lowest" and kept.keep == 1.0 and kept.long_term > 4 * lowest.long_term


def test_tenure_bins_rank_the_add_among_my_others_and_a_cut_where_he_sits():
    ctx = FakeContext()
    ctx.xfp = {1: 6.0, 2: 3.0, 3: 2.0, 9: 4.0, 4: 1.0}
    mine = [RosterPlayer(1, "A", "BOS", ["C"], "C"), RosterPlayer(2, "B", "BOS", ["C"], "C"),
            RosterPlayer(3, "D", "BOS", ["D"], "D")]
    levels = {"C": 3.0, "D": 1.5}  # gaps: A 3.0, B 0.0, D 0.5; the add 1.0
    add = RosterPlayer(9, "X", "NYR", ["C"])
    assert matchup.tenure_bin(add, mine[1], mine, levels, ctx, {}) == "skater, 2nd lowest"  # above D only
    assert matchup.tenure_bin(add, mine[0], mine, levels, ctx, {}) == "skater, 3rd lowest"  # above B and D
    assert matchup.tenure_bin(None, mine[1], mine, levels, ctx, {}) == "skater, lowest"  # B, cut: my lowest


def _compose(ranked, price, now_slots=1, hold=False, monday_slots=2):
    return plan.compose(ranked, lambda chosen: ranked, price, now_slots, MON, MON + dt.timedelta(days=7), WED,
                        hold, monday_slots)


def test_this_weeks_last_add_goes_to_a_move_that_pays_now_and_the_keeper_waits_for_monday():
    murashov, schenn = RosterPlayer(5, "Sergei Murashov", "PIT", ["G"]), RosterPlayer(6, "Brayden Schenn", "NYI", ["C"])
    keeper = matchup.Move(RosterPlayer(1, "Arturs Silovs", "PIT", ["G"]), murashov, week_gain=0.0, long_term=48.0,
                          next_weeks=9.0, games=1, win_before=0.48, win_after=0.48, later_weight=0.003)
    streamer = matchup.Move(RosterPlayer(2, "Jack McBain", "UTA", ["C", "LW"]), schenn, week_gain=10.0,
                            long_term=-4.0, next_weeks=-4.6, games=3, win_before=0.48, win_after=0.59,
                            later_weight=0.003)
    ranked = [keeper, streamer]  # by value: the keeper first (14.4 win-pts against 9.8)
    planned = _compose(ranked, _price(0.05, 0.003))
    assert [(q.move.add.name, q.when, q.why) for q in planned] == [
        ("Jack McBain", MON, "now"), ("Arturs Silovs", MON + dt.timedelta(days=7), "monday")]
    # With nothing else passing, the keeper takes this week's add now: it would go unused.
    assert [(q.move, q.why) for q in _compose([keeper], _price(0.05, 0.003))] == [(keeper, "spare")]


def test_a_keeper_takes_the_add_that_a_clashing_move_would_waste():
    # Oct 9: Kantserov (1.5 pts this week) took the last add and Kelly, worth twice as much, went to
    # Monday dropping the same player, Samuelsson.
    samuelsson = RosterPlayer(6, "Mattias Samuelsson", "BUF", ["D"])
    kelly = matchup.Move(RosterPlayer(1, "Parker Kelly", "COL", ["C", "LW"]), samuelsson, week_gain=0.0,
                         long_term=34.2, next_weeks=11.1, games=1, win_before=0.16, win_after=0.16,
                         later_weight=0.009, ahead_wins=(0.086,))
    kantserov = matchup.Move(RosterPlayer(2, "Roman Kantserov", "CHI", ["RW"]), samuelsson, week_gain=1.5,
                             long_term=22.3, next_weeks=-1.9, games=1, win_before=0.16, win_after=0.17,
                             later_weight=0.009, ahead_wins=(-0.014,))
    planned = _compose([kelly, kantserov], _price(0.10, 0.009))
    assert [(q.move.add.name, q.when, q.why) for q in planned] == [("Parker Kelly", MON, "spare")]


def test_before_wednesday_a_keeper_that_does_nothing_this_week_holds_the_add_for_a_chase():
    samuelsson = RosterPlayer(6, "Mattias Samuelsson", "BUF", ["D"])
    keeper = matchup.Move(RosterPlayer(1, "Colton Parayko", "STL", ["D"]), samuelsson, week_gain=-0.1,
                          long_term=28.0, next_weeks=4.4, games=3, win_before=0.81, win_after=0.81,
                          later_weight=0.003)
    planned = _compose([keeper], _price(0.05, 0.003), hold=True)
    assert [(q.when, q.why) for q in planned] == [(WED, "held")]
    # Week 2: Monday 5 Oct holds at 77%; not from Wednesday, nor in a decided week.
    monday, wednesday = dt.date(2026, 10, 5), dt.date(2026, 10, 7)
    assert matchup.holds_keepers(monday, 2, 0.77)
    assert not matchup.holds_keepers(wednesday, 2, 0.77)
    assert not matchup.holds_keepers(monday, 2, 0.05)


def test_with_no_adds_left_this_week_a_keeper_is_planned_for_monday_and_a_streamer_not_at_all():
    samuelsson, lindell = RosterPlayer(6, "Mattias Samuelsson", "BUF", ["D"]), RosterPlayer(7, "Esa Lindell", "DAL", ["D"])
    keeper = matchup.Move(RosterPlayer(1, "Parker Kelly", "COL", ["C"]), samuelsson, week_gain=0.0, long_term=34.0,
                          next_weeks=11.0, games=1, win_before=0.16, win_after=0.16, later_weight=0.009)
    streamer = matchup.Move(RosterPlayer(2, "Olivier", "CBJ", ["RW"]), lindell, week_gain=5.8, long_term=0.0,
                            next_weeks=0.0, games=2, win_before=0.16, win_after=0.30, later_weight=0.009)
    planned = _compose([streamer, keeper], _price(0.10, 0.009), now_slots=0)
    assert [(q.move.add.name, q.why) for q in planned] == [("Parker Kelly", "monday")]


def test_a_failing_move_is_explained_by_its_long_run_cost_only_when_that_is_why():
    schenn = RosterPlayer(6, "Brayden Schenn", "NYI", ["C"])
    costly = matchup.Move(RosterPlayer(2, "Jack McBain", "UTA", ["C"]), schenn, week_gain=2.0, long_term=-24.0,
                          next_weeks=-4.0, games=3, win_before=0.48, win_after=0.52, later_weight=0.003)
    assert matchup.why_not(costly, _price(0.03)) == (
        "dropping Brayden Schenn costs about 24 pts later, more than this week's +4 win-pts make up for")


def test_the_add_card_names_a_keeper_or_a_streamer_by_the_long_run_that_ranked_it():
    schenn = RosterPlayer(6, "Brayden Schenn", "NYI", ["C"])
    keeper = matchup.Move(RosterPlayer(2, "Vasily Podkolzin", "EDM", ["LW", "RW"]), schenn, week_gain=5.9,
                          long_term=42.6, next_weeks=-2.4, games=2, win_before=0.48, win_after=0.54)
    assert "a keeper: ahead of Brayden Schenn" in matchup.move_text(keeper) and "streamer" not in matchup.move_text(keeper)
    streamer = matchup.Move(RosterPlayer(3, "Jack McBain", "UTA", ["C"]), schenn, week_gain=10.0,
                            long_term=-4.0, next_weeks=-4.0, games=3, win_before=0.48, win_after=0.59)
    assert "a streamer" in matchup.move_text(streamer)


def test_a_streamer_is_held_as_long_as_the_add_pace_takes_to_cycle_the_spots():
    # 35 adds left in week 1: 29 for 23 regular weeks, ~1.26 a week, over 4 spots (3 skaters, a goalie).
    assert matchup.hold_weeks(35, 1) == pytest.approx(4 / (29 / 23))
    assert matchup.hold_weeks(13, 20) == pytest.approx(4 / 1.75)  # spending is due: shorter holds
    assert matchup.hold_weeks(7, 20) == pytest.approx(4 / 0.5)  # nearly out: floor of 0.5 adds a week


def test_tenure_horizon_weighs_each_day_by_survival_and_how_far_off_gaps_realize(monkeypatch):
    start = MON + dt.timedelta(days=7)
    future = {start + dt.timedelta(days=i): [] for i in range(5 * 7)}
    gain = {d: 1.0 for d in future}
    ahead = [matchup.WeekAhead(k, frozenset(sorted(future)[7 * (k - 1):7 * k]), None, 30.0) for k in (1, 2)]
    monkeypatch.setattr(tenure, "SURVIVAL", {"b": (0.8, 0.6, 0.5, 0.4, 0.3)})
    wins, pts, later = matchup.tenure_horizon(gain, future, ahead, 0.01, "b")
    assert pts == pytest.approx((7 * 0.8 * matchup.GAP_REALIZES[1], 7 * 0.6 * matchup.GAP_REALIZES[2]))
    assert wins == pytest.approx(tuple(0.01 * x for x in pts))  # no opponent known: a typical week's worth
    assert later == pytest.approx(7 * (0.5 + 0.4 + 0.3) * 0.84)
    assert matchup.tenure_horizon(gain, future, [], 0.01, "no curve")[2] == pytest.approx(
        7 * 0.84 * 5)  # no curve for the bin: every day, as before a fit
    assert matchup.tenure_horizon({}, {}, ahead, 0.01, "b") == ((), (), 0.0)


def test_a_player_out_tonight_counts_later_in_the_week():
    from engine import availability
    roster = [RosterPlayer(1, "Skater", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "TOR")], WED: [_game(WED, "BOS", "NJD")]}
    lines = {"BOS": {"skater": LineInfo(groups={"f1"}, injury="out")}}
    week = matchup.project("me", roster, FakeContext(), schedule, lines, {})
    assert week.expected == pytest.approx(availability.return_curve(1)[0] * 4.0)  # out Monday, 32% Wednesday


def test_a_player_out_tonight_is_not_free_to_drop_in_the_long_run():
    roster = [RosterPlayer(1, "Hurt Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["C"], "C")]
    future = {MON + dt.timedelta(days=d): [_game(MON + dt.timedelta(days=d), "BOS", "NJD")] for d in range(7, 49, 2)}
    lines = {"BOS": {"hurt star": LineInfo(groups={"f1"}, injury="out")}}
    with_him = matchup.project("me", roster, FakeContext(), future, lines, {}, long_run=True)
    without = matchup.project("me", roster[1:], FakeContext(), future, lines, {}, long_run=True)
    # Out tonight used to mean zero for all six weeks, so dropping him cost nothing later.
    assert with_him.expected - without.expected > 0.5 * 4.0 * len(future)


def test_banked_points_come_from_each_days_roster():
    ctx = FakeContext()
    ctx.today = WED
    ctx.skater_games = {5: [_Log(MON, {"g": 1})], 9: [_Log(MON, {"g": 3}), _Log(TUE, {"a": 1})]}
    now = [RosterPlayer(9, "Added Tue", "NYR", ["C"], "C")]  # and 5 was dropped Tuesday
    history = {MON: [RosterPlayer(5, "Dropped", "BOS", ["C"], "C")], TUE: now}
    skaters, _, _ = matchup._so_far(now, ctx, [MON, TUE, WED], history)
    assert skaters == pytest.approx(4.0 + 2.75)  # his Monday goal, then the new player's Tuesday assist


def _goalie(pid, team):
    return RosterPlayer(pid, f"G{pid}", team, ["G"], "G")


def test_a_relief_appearance_counts_toward_the_goalie_minimum():
    # Vejmelka, week 2: started Tuesday, came on in relief Thursday (0 GS): that's 2 games, not 1.
    ctx = FakeContext()
    ctx.today = WED + dt.timedelta(days=1)
    ctx.goalie_games = {1: [_Log(MON, {"gs": 1, "sv": 30}), _Log(WED, {"sv": 11}, started=False)],
                        2: [_Log(MON, {"gs": 1, "sv": 20}), _Log(TUE, {"gs": 1, "sv": 25})],
                        3: [_Log(MON, {"gs": 1, "sv": 25})]}  # three played Monday: two count
    roster = [_goalie(1, "UTA"), _goalie(2, "CHI"), _goalie(3, "TOR")]
    _, _, games = matchup._so_far(roster, ctx, [MON, TUE, WED, ctx.today])
    assert games == 4


def test_the_long_run_checks_the_goalie_minimum_week_by_week():
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: 1.0  # certain starters, to keep the arithmetic plain
    goalies = [_goalie(20, "BOS"), _goalie(21, "TOR")]
    days = {MON + dt.timedelta(days=d): [_game(MON + dt.timedelta(days=d), "BOS", "TOR")] for d in (7, 8)}  # wk A
    days[MON + dt.timedelta(days=14)] = [_game(MON + dt.timedelta(days=14), "BOS", "NJD")]  # week B: one start
    week = matchup.project("me", goalies, ctx, days, {}, {}, long_run=True)
    # Week A: 4 starts, its 4 x 9 points count (with each goalie's odds of being there); week B: 1 start, zeroed.
    assert week.goalie_min_prob == 0.0  # the riskiest week
    one_block = matchup._at_least([1.0] * 5, 0, 3)  # what treating the span as one week would have said
    assert one_block == 1.0 and week.expected < 4 * 9.0


def test_a_third_goalie_is_insurance_in_the_long_run_only():
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: 1.0
    two = [_goalie(20, "BOS"), _goalie(21, "TOR")]
    three = two + [_goalie(22, "NJD")]
    later = {MON + dt.timedelta(days=d): [_game(MON + dt.timedelta(days=d), "BOS", "TOR"),
                                          _game(MON + dt.timedelta(days=d), "NJD", "PHI")] for d in (14, 16)}
    this_week = {MON: later[MON + dt.timedelta(days=14)], WED: later[MON + dt.timedelta(days=16)]}
    # This week everyone is there: the third goalie sits behind the two starters, worth nothing.
    assert matchup.project("me", three, ctx, this_week, {}, {}).expected == \
        pytest.approx(matchup.project("me", two, ctx, this_week, {}, {}).expected)
    # Weeks on, either starter may be lost for the week (GOALIE_KEEP): then the third plays.
    gain = matchup.project("me", three, ctx, later, {}, {}, long_run=True).expected \
        - matchup.project("me", two, ctx, later, {}, {}, long_run=True).expected
    assert gain > 1.0


def test_a_lost_last_start_moves_the_teams_next_game_only():
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: 0.6
    ctx.team_starts = {"BOS": [(MON - dt.timedelta(days=2), 20)]}
    ctx.last_results = {"BOS": "L bad"}
    goalie = _goalie(20, "BOS")
    schedule = {d: [_game(d, "BOS", "TOR")] for d in (MON, WED)}
    assert matchup._first_games(schedule, MON) == {"BOS": MON, "TOR": MON}
    assert matchup._first_games(schedule, MON - dt.timedelta(days=7)) == {}  # a later week holds no next game
    share = (4 * 0.6 + 1) / 5

    def start_prob(date, next_game):
        return matchup._player_day(goalie, ctx, date, schedule[date][0], False, {}, {}, next_game=next_game)[2]
    assert start_prob(MON, True) == pytest.approx(availability.with_odds(share, 0.32))
    assert start_prob(WED, False) == pytest.approx(share)



def test_each_goalies_own_last_start_moves_his_odds_not_just_the_teams_last():
    # LAK, 2026-10-20: Kuemper (60% of the starts) pulled on Oct 13, Forsberg lost on Oct 17.
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: {30: 0.6, 31: 0.4}[pid]
    days = [MON - dt.timedelta(days=d) for d in (16, 14, 12, 10, 8, 6, 3)]
    ctx.team_starts = {"LAK": list(zip(days, [30, 30, 31, 30, 30, 30, 31]))}
    ctx.last_results = {"LAK": "L"}
    ctx.team_goalies = lambda team: [(30, "Kuemper"), (31, "Forsberg")]
    ctx.goalie_missed = lambda pid, team: 0
    kuemper = _goalie(30, "LAK")
    schedule = {d: [_game(d, "LAK", "WSH")] for d in (MON, WED)}

    def start_prob(date, next_game):
        ctx.__dict__.pop("_forms", None)
        return matchup._player_day(kuemper, ctx, date, schedule[date][0], False, {}, {}, next_game=next_game)[2]
    old = start_prob(MON, True)  # no records: the old rule, his partner's loss lifts him
    share = lambda pid, n: (4 * ctx.prior_start_share(pid) + n) / (4 + 7)
    assert old > share(30, 5)
    ctx.start_forms = {30: ("LAK", availability.StartForm("L bad", 2, -5.0)),
                       31: ("LAK", availability.StartForm("L", 1, 0.0))}
    now = start_prob(MON, True)
    k, f = availability.form_odds(ctx.start_forms[30][1], 1), availability.form_odds(ctx.start_forms[31][1], 1)
    assert now == pytest.approx(availability.with_form(share(30, 5), k, [(share(31, 2), f)]))
    assert now < old
    # Two days on it's games 2-3's odds; a goalie traded away (his last start for another team) counts as none.
    assert start_prob(WED, False) != pytest.approx(share(30, 5))
    ctx.start_forms[31] = ("NYR", ctx.start_forms[31][1])
    assert start_prob(MON, True) == pytest.approx(availability.with_form(share(30, 5), k, []))


def _full_roster(ir_taken: tuple[str, ...] = ()) -> list[RosterPlayer]:
    """14 active (no open spot): 10 skaters who fill every skater slot on BOS
    nights, 2 goalies, and 2 who play the other nights, 113 my weakest; plus
    whoever fills the IR slots."""
    positions = ["C", "C", "LW", "LW", "RW", "RW", "D", "D", "D", "D", "G", "G", "LW", "RW"]
    roster = [RosterPlayer(100 + i, f"Player {i}", "NYR" if i >= 12 else "BOS", [pos], "BN")
              for i, pos in enumerate(positions)]
    return roster + [RosterPlayer(200 + i, f"Hurt {i}", "BOS", ["C"], slot) for i, slot in enumerate(ir_taken)]


def _stash_setup(injury="ir"):
    ctx = FakeContext()
    ctx.xfp = {11: 4.0, 113: 0.5}  # the injured star, my weakest
    future = {MON + dt.timedelta(days=d): [_game(MON + dt.timedelta(days=d), *(("BOS", "PIT") if d % 2 else ("NYR", "SEA")))]
              for d in range(7, 49)}
    schedule = {MON: [_game(MON, "BOS", "PIT")]}
    lines = {"PIT": {"star": LineInfo(groups={"f1"}, injury=injury)}, "BOS": {}}
    star = RosterPlayer(11, "Star", "PIT", ["C"])
    opponent = matchup.TeamWeek("them", 0, 15.0, 30.0, 12, 3, 0, 1.0)
    return ctx, future, schedule, lines, star, opponent


def test_an_injured_free_agent_is_stashed_in_an_empty_ir_slot_and_the_drop_waits():
    ctx, future, schedule, lines, star, opponent = _stash_setup()
    moves = matchup.candidate_moves(_full_roster(), opponent, [star], ctx, schedule, lines, {}, future, 10,
                                    later_weight=0.01)
    stash = next(m for m in moves if m.ir_slot)
    assert stash.ir_slot == "IR" and stash.drop is None and stash.later_drop.id == 113
    assert stash.long_term > 0 and abs(stash.week_gain) < 0.5  # out this week, worth it later
    # The drop is charged only once he's likely back: the netted gain sits below
    # an extra player's, above an immediate swap's.
    swap = next(m for m in moves if not m.ir_slot and m.drop and m.drop.id == 113)
    trial = _full_roster() + [RosterPlayer(11, "Star", "PIT", ["C"], "BN")]
    extra = (matchup.project("me", trial, ctx, future, lines, {}, True).expected
             - matchup.project("me", _full_roster(), ctx, future, lines, {}, True).expected)
    assert swap.long_term < stash.long_term < matchup.LONG_RUN_DISCOUNT * extra / 6 * 10
    assert "Stash Star (PIT, C, injured): add him straight into your empty IR slot, no drop now" in \
        matchup.move_text(stash)
    assert "drop Player 13 then" in matchup.move_text(stash)


def test_no_stash_without_a_free_slot_that_takes_his_injury():
    ctx, future, schedule, lines, star, opponent = _stash_setup()
    full = matchup.candidate_moves(_full_roster(("IR", "IR+")), opponent, [star], ctx, schedule, lines, {}, future, 10)
    assert not any(m.ir_slot for m in full)
    ctx, future, schedule, lines, star, opponent = _stash_setup(injury="out")  # Yahoo's O: IR+ only
    only_ir = matchup.candidate_moves(_full_roster(("IR+",)), opponent, [star], ctx, schedule, lines, {}, future, 10)
    assert not any(m.ir_slot for m in only_ir)
    plus = matchup.candidate_moves(_full_roster(("IR",)), opponent, [star], ctx, schedule, lines, {}, future, 10)
    assert [m.ir_slot for m in plus if m.ir_slot] == ["IR+"]


def test_an_o_stash_takes_ir_plus_once_its_ir_player_slides_to_ir():
    """Nico, 2026-12-18: Samuelsson (Yahoo IR) in IR+ with IR empty: IR+ can be freed."""
    ctx, future, schedule, lines, star, opponent = _stash_setup(injury="out")  # Yahoo's O: IR+ only
    lines["BOS"]["hurt"] = LineInfo(groups={"ir"}, injury="out", yahoo_tag="ir")  # DFO says out, Yahoo IR
    stash = next(m for m in matchup.candidate_moves(_full_roster(("IR+",)), opponent, [star], ctx, schedule, lines,
                                                    {}, future, 10) if m.ir_slot)
    assert stash.ir_slot == "IR+" and stash.ir_slide.name == "Hurt 0"
    assert "into your IR+ slot (move Hurt 0 from IR+ to IR first)" in matchup.move_text(stash)
    lines["BOS"]["hurt"] = LineInfo(groups={"ir"}, injury="out", yahoo_tag="out")  # Yahoo O too: stays put
    assert not any(m.ir_slot for m in matchup.candidate_moves(_full_roster(("IR+",)), opponent, [star], ctx,
                                                              schedule, lines, {}, future, 10))


def test_a_day_to_day_player_to_ir_plus_is_weighed_with_an_add_into_his_spot():
    """Nico, 2026-12-18: Rakell (DTD) to IR+ and Knies into his spot was never weighed."""
    from engine import plan
    ctx, future, schedule, lines, _, opponent = _stash_setup()
    lines["BOS"]["dee tee"] = LineInfo(groups={"f1"}, injury="dtd", yahoo_tag="dtd")
    free = RosterPlayer(12, "Free Agent", "BOS", ["C"])
    ctx.xfp[12] = 3.0
    roster = _full_roster()
    roster[0] = RosterPlayer(100, "Dee Tee", "BOS", ["C"], "BN")  # digits drop out of names (normalize_name)
    moves = matchup.candidate_moves(roster, opponent, [free], ctx, schedule, lines, {}, future, 10, later_weight=0.01)
    first = [m for m in moves if m.ir_first]
    assert first and all(m.drop is None and m.ir_first.player.id == 100 for m in first)
    plain = next(m for m in moves if not m.ir_first)
    assert first[0].win_before == plain.win_before  # against the roster as it is
    opened = matchup._swap(ir.after(roster, [first[0].ir_first]), free, None)
    assert first[0].week_gain == pytest.approx(matchup.project("me", opened, ctx, schedule, lines, {}).expected
                                              - matchup.project("me", roster, ctx, schedule, lines, {}).expected)
    assert plan.key(first[0]) == "12:0:ir100" and "into the spot moving Dee Tee to IR+ opens" in \
        matchup.move_text(first[0], first[0].ir_first.moving())
    assert "must be tagged DTD in Yahoo" in matchup.move_text(first[0], first[0].ir_first.moving())
    # He can't go to IR+ and be dropped too, and IR+ takes one.
    for_him = dataclasses.replace(plain, drop=roster[0])
    assert plan._clash(first[0], [for_him]) and plan._clash(for_him, [first[0]])
    assert plan._clash(dataclasses.replace(first[0], add=RosterPlayer(13, "Other", "BOS", ["C"])), [first[0]])


def test_a_stash_fills_its_ir_slot_so_the_next_add_cant_use_it():
    ctx, future, schedule, lines, star, opponent = _stash_setup()
    other = RosterPlayer(12, "Also Hurt", "PIT", ["C"])
    lines["PIT"]["also hurt"] = lines["PIT"]["star"]
    ctx.xfp[12] = 3.5
    moves = _this_week(_full_roster(("IR+",)), opponent, [star, other], ctx, schedule, lines, future, 10, 2,
                       _price(0.0, 0.01), candidates=[star, other])
    assert [m.ir_slot for m in moves].count("IR") <= 1


def test_injured_free_agents_are_shortlisted_as_stashes():
    ctx, future, schedule, lines, star, opponent = _stash_setup()
    pool = [star] + [RosterPlayer(300 + i, f"Healthy {i}", "BOS", ["C"]) for i in range(30)]
    assert matchup.stash_pool(pool, ctx, lines) == [star]
    assert star in matchup.shortlist(pool, ctx, schedule, lines, {})


def test_a_stash_is_not_offered_as_a_streamer():
    ctx, future, schedule, lines, star, opponent = _stash_setup()
    ranked = [m for m in matchup.candidate_moves(_full_roster(), opponent, [star], ctx, schedule, lines, {}, future, 10)
              if m.ir_slot]
    assert ranked and matchup.streamers(_full_roster(), ranked, ctx, schedule, future, lines, {}) == []


def _tw(so_far, expected, variance=400.0):
    return matchup.TeamWeek("t", so_far, expected, variance, 10, 0, 3, 1.0)


def test_the_final_score_shown_is_the_one_p_win_reads():
    """2026-10-22: "61-94 so far, expect 210-207", win 45%. Behind 33, the 36 still to make up count
    at MARGIN_REALIZES, so the score shown is 206-211: its gap is the margin, its total the projection's."""
    me, them = _tw(60.75, 209.51), _tw(93.5, 207.16)
    a, b = matchup.final_scores(me, them)
    assert a - b == pytest.approx(matchup.margin(me, them)) and a + b == pytest.approx(209.51 + 207.16)
    assert (round(a), round(b)) == (206, 211) and matchup.win_prob(me, them) < 0.5
    assert matchup.final_scores(_tw(0, 220.0), _tw(0, 200.0)) == pytest.approx((218.0, 202.0))


def test_p_win_counts_banked_points_in_full_and_the_rest_at_its_realized_size():
    # 26 points down, all banked: the shrink leaves it alone.
    banked = matchup.margin(_tw(137, 223.0), _tw(163, 249.0))
    assert banked == pytest.approx(-26.0)
    # 20 projected points up on Monday: they realize at MARGIN_REALIZES.
    assert matchup.margin(_tw(0, 220.0), _tw(0, 200.0)) == pytest.approx(20 * matchup.MARGIN_REALIZES)
    me, them = _tw(0, 220.0), _tw(0, 200.0)
    m = 20 * matchup.MARGIN_REALIZES
    assert matchup.win_prob(me, them) == pytest.approx(matchup._phi(m / math.sqrt(800)))
    # A move's gain this week counts in full (fringe gaps realize at 1.02).
    trial = _tw(0, 225.0, 410.0)
    assert matchup.win_after(me, trial, them) == pytest.approx(matchup._phi((m + 5) / math.sqrt(810)))


def test_a_gain_in_a_week_ahead_counts_by_how_close_that_matchup_is():
    days1 = {dt.date(2026, 10, 12) + dt.timedelta(days=i) for i in range(7)}
    days2 = {d + dt.timedelta(days=7) for d in days1}
    close = matchup.WeekAhead(3, frozenset(days1), 0.0, 45.0, "Close")
    lopsided = matchup.WeekAhead(4, frozenset(days2), 90.0, 45.0, "Lopsided")
    gain = {d: 1.0 for d in days1 | days2}  # 7 points a week
    wins, pts = matchup.ahead_value(gain, [close, lopsided], later_weight=0.009)
    assert pts == (pytest.approx(7 * 0.95), pytest.approx(7 * 0.89))
    assert wins[0] == pytest.approx(matchup._phi(7 * 0.95 / 45) - 0.5)
    assert wins[0] > 5 * wins[1] > 0  # a 2-sigma favorite barely gains
    # Opponent unknown (a playoff week not yet named): a typical week's worth.
    unknown = matchup.WeekAhead(25, frozenset(days1), None, 45.0)
    assert matchup.ahead_value(gain, [unknown], 0.009)[0] == (pytest.approx(0.009 * 7 * 0.95),)


def test_the_long_run_takes_the_six_week_rate_for_the_weeks_after_the_ones_played_out():
    start = dt.date(2026, 10, 12)
    future = {start + dt.timedelta(days=i): [] for i in range(42)}
    gain = {d: (2.0 if i < 14 else 0.5) for i, d in enumerate(sorted(future))}  # a good schedule first
    ahead = [matchup.WeekAhead(3 + k, frozenset(list(future)[7 * k:7 * k + 7]), 0.0, 45.0) for k in range(2)]
    wins, pts, long_term = matchup.horizon(gain, future, ahead, weeks_after=20, later_weight=0.009)
    per_week = sum(gain.values()) / 6
    assert long_term == pytest.approx(matchup.LONG_RUN_DISCOUNT * per_week * 18)
    assert pts == (pytest.approx(14 * 0.95), pytest.approx(14 * 0.89))
    # A streaming spot: only the held days count, ahead or later, never the season.
    held = set(sorted(future)[:10])
    wins_h, pts_h, long_h = matchup.horizon(gain, future, ahead, 20, 0.009, held)
    assert sum(pts_h) == pytest.approx(14 * 0.95 + 6 * 0.89) and long_h == 0.0
    assert matchup.horizon(gain, future, [], 20, 0.009, held)[2] == pytest.approx(20.0)


def test_the_playoff_weeks_count_as_scheduled_not_at_the_average():
    # 2026-10-17 (Nico): the playoff schedule counts. Six weeks from Oct 19 plus
    # weeks 24-26 (Mar 15 - Apr 4 2027): a regular week's gain at its average,
    # each playoff day at its own gain, no extra weight.
    from league import weeks
    regular = {dt.date(2026, 10, 19) + dt.timedelta(days=i): [] for i in range(42)}
    playoff = {d: [] for w in (24, 25, 26) for d in weeks.days(w)}
    future = {**regular, **playoff}
    gain = {d: 1.0 for d in regular} | {d: (3.0 if weeks.week_of(d) == 25 else 0.0) for d in playoff}
    long_term = matchup.horizon(gain, future, [], weeks_after=23, later_weight=0.009)[2]
    assert long_term == pytest.approx(matchup.LONG_RUN_DISCOUNT * (7.0 * 20 + 21.0))
    # Without the playoff days (as before): every week at the average.
    assert matchup.horizon(gain, regular, [], 23, 0.009)[2] == pytest.approx(matchup.LONG_RUN_DISCOUNT * 7.0 * 23)
    # A playoff week among the weeks ahead counts there, not again.
    ahead = [matchup.WeekAhead(25, frozenset(weeks.days(25)), None, 45.0)]
    assert matchup.horizon(gain, future, ahead, 23, 0.009)[2] == pytest.approx(matchup.LONG_RUN_DISCOUNT * 7.0 * 20)


def test_the_weeks_ahead_take_the_margin_at_its_realized_size():
    w = matchup.week_ahead(3, {dt.date(2026, 10, 12): []}, _tw(0, 200.0, 900.0), _tw(0, 220.0, 1100.0), "L")
    assert w.margin == pytest.approx(-20 * matchup.MARGIN_REALIZES_AHEAD[1]) and w.sd == pytest.approx(math.sqrt(2000))
    w2 = matchup.week_ahead(4, {}, _tw(0, 200.0), _tw(0, 220.0), "L", weeks_out=2)
    assert w2.margin == pytest.approx(-20 * matchup.MARGIN_REALIZES_AHEAD[2])
    assert matchup.week_ahead(25, {}, _tw(0, 200.0), None).margin is None


def test_a_move_is_timed_after_the_drops_game_and_before_the_adds():
    drop = RosterPlayer(2, "Mattias Samuelsson", "BOS", ["C"], "C")
    add = RosterPlayer(9, "Parker Kelly", "NYR", ["C"])
    roster = [RosterPlayer(1, "Star", "TOR", ["C"], "C"), drop]
    schedule = {MON: [_game(MON, "BOS", "PHI")], TUE: [_game(TUE, "NYR", "PHI")], WED: []}
    move = matchup.Move(add, drop, 3.0, 20.0, 5.0, 1, 0.4, 0.45, 0.01)
    timed = plan.time_moves([plan.Planned(move, MON, "spare")], roster, FakeContext(), schedule, {}, {}, {},
                            (0.0, 0.0, 0), WED + dt.timedelta(days=5))
    assert (timed[0].when, timed[0].note) == (TUE, "after Mattias Samuelsson's game on Mon 9")
    # Both play the same night: no reason to wait, so today (a claim could come meanwhile).
    schedule[MON].append(_game(MON, "NYR", "TOR"))
    schedule[TUE] = []
    timed = plan.time_moves([plan.Planned(move, MON, "spare")], roster, FakeContext(), schedule, {}, {}, {},
                            (0.0, 0.0, 0), WED + dt.timedelta(days=5))
    assert (timed[0].when, timed[0].note) == (MON, "")


def test_when_ir_players_return_the_player_cheapest_to_lose_is_cut():
    ctx, future, schedule, lines, _, opponent = _stash_setup()
    ctx.xfp[200] = 5.0  # the star in the IR slot, a C who plays BOS nights
    roster = _full_roster(("IR",))  # 14 active: one must go when he's back
    back = matchup.with_returns(roster, ctx, future, lines, {})
    team = [p for p in roster if p.slot != "IR"] + [RosterPlayer(200, "Hurt 0", "BOS", ["C"], "BN")]
    no_c = matchup.project("me", [p for p in team if p.id != 100], ctx, future, lines, {}, True)
    no_weakest = matchup.project("me", [p for p in team if p.id != 113], ctx, future, lines, {}, True)
    # A C benched behind him costs nothing; the weakest by season value plays the other nights.
    assert back.expected == pytest.approx(no_c.expected) and back.expected > no_weakest.expected


def test_the_player_back_from_ir_can_be_the_one_cut():
    """Nico, 2026-12-18: "not logical that Knies for Rakell turns negative when Rakell is in IR+".
    With an add in the spot he opened, the cut once he's back may be the player back himself."""
    ctx, future, schedule, lines, _, opponent = _stash_setup()
    ctx.xfp[200] = 0.1  # back from IR, the weakest of all (113 is 0.5)
    roster = _full_roster(("IR",))
    back = matchup.with_returns(roster, ctx, future, lines, {})
    without = matchup.project("me", [p for p in roster if p.slot != "IR"], ctx, future, lines, {}, True).expected
    assert back.expected == pytest.approx(without)
    # Tried even when he isn't among the lowest by season value (Rakell wasn't): a score that
    # wants him gone finds him.
    ctx.xfp[200] = 5.0
    gone = matchup.with_returns(roster, ctx, future, lines, {}, score=lambda w: -abs(w.expected - without))
    assert gone.expected == pytest.approx(without)


def test_the_cut_once_theyre_back_follows_the_score_given():
    """ir_returns picks the cut as the move is valued, not by the season's raw points."""
    ctx, future, schedule, lines, _, opponent = _stash_setup()
    ctx.xfp[200] = 5.0
    roster = _full_roster(("IR",))
    by_points = matchup.with_returns(roster, ctx, future, lines, {})
    late = sorted(future)[-7:]  # a score that counts only the last week
    by_late = matchup.with_returns(roster, ctx, future, lines, {}, score=lambda w: sum(w.by_day.get(d, 0) for d in late))
    assert sum(by_late.by_day.get(d, 0) for d in late) >= sum(by_points.by_day.get(d, 0) for d in late)
    assert by_points.expected >= by_late.expected


def test_a_moves_later_gain_mixes_now_and_once_ir_players_are_back(monkeypatch):
    start = MON + dt.timedelta(days=7)
    future = {start + dt.timedelta(days=i): [] for i in range(42)}
    hurt = RosterPlayer(200, "Macklin Celebrini", "SJS", ["C"], "IR+")
    kelly = RosterPlayer(9, "Parker Kelly", "COL", ["C"])
    move = matchup.Move(kelly, RosterPlayer(2, "Mattias Samuelsson", "BUF", ["D"]), 0.0, 0.0, 0.0, 1, 0.16, 0.16, 0.01)
    monkeypatch.setattr(matchup, "ir_back", lambda hurt, ctx, lines, future: {200: {d: 0.25 for d in future}})
    week = lambda by_day: matchup.TeamWeek("me", 0, sum(by_day.values()), 1.0, 0, 0, 0, 1.0, by_day=by_day)
    # Once he's back, Kelly is the one cut: the move then gains nothing.
    monkeypatch.setattr(matchup, "with_returns",
                        lambda roster, ctx, future, lines, starters, ids=None, score=None: week({d: 0.0 for d in future}))
    gains = {id(move): {d: 2.0 for d in future}}
    refined = matchup.ir_returns([move], gains, [hurt], FakeContext(), future, {}, {}, [], 0.01)[0]
    expected = matchup.tenure_horizon({d: 0.75 * 2.0 for d in future}, future, [], 0.01, move.bin)[2]
    assert refined.long_term == pytest.approx(expected) and refined.until_back == "Macklin Celebrini"
    # Nobody in an IR slot: unchanged.
    assert matchup.ir_returns([move], gains, [], FakeContext(), future, {}, {}, [], 0.01) == [move]


def test_an_open_spot_closes_when_the_player_who_opened_it_is_back_not_when_all_are(monkeypatch):
    """2026-12-18: Rakell (day-to-day) to IR+ beside Samuelsson (out for weeks): the spot holds
    only until Rakell is back. The odds that both were back stood for any return, so an add into
    it counted the weeks Samuelsson is out (Knies +25 win-pts, Knies for Rakell 7.9)."""
    start = MON + dt.timedelta(days=7)
    future = {start + dt.timedelta(days=i): [] for i in range(42)}
    rakell = RosterPlayer(1, "Rickard Rakell", "PIT", ["RW"], "IR+")
    samuelsson = RosterPlayer(2, "Mattias Samuelsson", "BUF", ["D"], "IR")
    knies = RosterPlayer(9, "Matthew Knies", "TOR", ["RW"])
    move = matchup.Move(knies, None, 0.0, 0.0, 0.0, 1, 0.9, 0.9, 0.01)
    monkeypatch.setattr(matchup, "ir_back", lambda hurt, ctx, lines, future: {
        1: {d: 0.9 for d in future}, 2: {d: 0.0 for d in future}})
    week = lambda pts: matchup.TeamWeek("me", 0, pts * len(future), 1.0, 0, 0, 0, 1.0, by_day={d: pts for d in future})
    # Knies counts 2 a day while the spot is open; with Rakell back he is the one cut (nothing gained),
    # whoever else is back.
    monkeypatch.setattr(matchup, "with_returns", lambda roster, ctx, future, lines, starters, ids=None, score=None:
                        week(0.0))
    gains = {id(move): {d: 2.0 for d in future}}
    refined = matchup.ir_returns([move], gains, [rakell, samuelsson], FakeContext(), future, {}, {}, [], 0.01)[0]
    expected = matchup.tenure_horizon({d: 0.1 * 2.0 for d in future}, future, [], 0.01, move.bin)[2]
    assert refined.long_term == pytest.approx(expected)
    # The scenarios' odds: each back or not, independently, adding up to 1.
    odds = {1: {start: 0.9}, 2: {start: 0.2}}
    sc = dict(matchup.return_scenarios([rakell, samuelsson], odds, {start: []}))
    assert {ids: round(o[start], 2) for ids, o in sc.items()} == {
        frozenset(): 0.08, frozenset({1}): 0.72, frozenset({2}): 0.02, frozenset({1, 2}): 0.18}


def test_ir_returns_refine_until_the_best_moves_are_all_refined(monkeypatch):
    """2026-12-18: the top 30 open-spot adds fell to ~0 once refined, and the 31st, unrefined at
    +23.9, became the plan. Here one move is refined at a time: the second, below the first
    before, is refined too once the first falls under it."""
    start = MON + dt.timedelta(days=7)
    future = {start + dt.timedelta(days=i): [] for i in range(42)}
    hurt = RosterPlayer(200, "Rickard Rakell", "PIT", ["RW"], "IR+")
    monkeypatch.setattr(matchup, "IR_RETURN_MOVES", 1)
    monkeypatch.setattr(matchup, "ir_back", lambda hurt, ctx, lines, future: {200: {d: 0.9 for d in future}})
    week = lambda: matchup.TeamWeek("me", 0, 0.0, 1.0, 0, 0, 0, 1.0, by_day={d: 0.0 for d in future})
    monkeypatch.setattr(matchup, "with_returns", lambda roster, ctx, future, lines, starters, ids=None, score=None: week())
    a, b, c = (matchup.Move(RosterPlayer(i, f"Add {i}", "TOR", ["RW"]), None, 0.0, lt, 0.0, 1, 0.9, 0.9, 0.01)
               for i, lt in ((1, 30.0), (2, 20.0), (3, 1.0)))
    gains = {id(a): {d: 3.0 for d in future}, id(b): {d: 2.0 for d in future}, id(c): {d: 0.01 for d in future}}
    out = {m.add.id: m for m in matchup.ir_returns([a, b, c], gains, [hurt], FakeContext(), future, {}, {}, [], 0.01)}
    assert out[1].until_back and out[2].until_back  # both refined: each fell to a tenth
    assert out[3] is c  # never in the best one: left as it was


def test_projected_missed_games_cost_only_a_players_edge_over_a_streamer():
    ctx = FakeContext()
    ctx.durability = lambda pid: 0.8
    star, fringe = RosterPlayer(1, "Star", "BOS", ["C"]), RosterPlayer(2, "Fringe", "BOS", ["D"])
    assert matchup.durability(ctx, star, 8.0) == pytest.approx(0.8)  # no replacement level known: as before
    ctx.replacement_xfp = {"C": 4.0, "D": 4.0}
    assert matchup.durability(ctx, star, 8.0) == pytest.approx(1 - 0.2 * 4.0 / 8.0)  # a missed game costs 8 - 4
    assert matchup.durability(ctx, fringe, 4.1) == pytest.approx(1 - 0.2 * 0.1 / 4.1)  # streamed at about his level
    assert matchup.durability(ctx, fringe, 3.5) == 1.0  # below replacement: nothing to lose


def test_a_swaps_later_points_ramp_from_the_hold_to_the_season_above_the_streaming_line():
    start = dt.date(2026, 10, 12)
    future = {start + dt.timedelta(days=i): [] for i in range(42)}
    gain = {d: 1.0 for d in future}
    held = set(sorted(future)[:21])
    season = matchup.horizon(gain, future, [], 20, 0.009, held, keep=1.0)[2]
    hold = matchup.horizon(gain, future, [], 20, 0.009, held, keep=0.0)[2]
    assert season == pytest.approx(0.5 * 7 * 20) and hold == pytest.approx(21.0)
    assert matchup.horizon(gain, future, [], 20, 0.009, held, keep=0.25)[2] == pytest.approx(0.75 * hold + 0.25 * season)

    ctx = FakeContext()
    ctx.xfp = {1: 3.0, 2: 3.5, 3: 4.0, 9: 3.6}  # free agents' level 3.6 (one in the sample)
    me = [RosterPlayer(i, f"P{i}", "SEA", ["C"]) for i in (1, 2, 3)]
    fa = [RosterPlayer(9, "Free", "NYR", ["C"])]
    levels = matchup.waiver_levels(fa, ctx, {})
    spots, line = {1}, matchup.waiver_gap(me[0], levels, ctx, {})  # P1 streams: line -0.6
    keeper = RosterPlayer(8, "Keeper", "NYR", ["C"])
    ctx.xfp[8] = 5.0
    # Judged on the add (2026-10-20): a keeper stays, whoever he replaces, a streaming spot included.
    assert matchup.keep_share(keeper, me[0], spots, line, levels, ctx, {}) == 1.0
    assert matchup.keep_share(keeper, me[1], spots, line, levels, ctx, {}) == 1.0
    weak = RosterPlayer(7, "Weak", "NYR", ["C"])
    ctx.xfp[7] = 3.2  # 0.2 a game above the line: he'd be streamed himself, mostly
    assert matchup.keep_share(weak, me[2], spots, line, levels, ctx, {}) == pytest.approx(0.2)
    assert matchup.keep_share(weak, me[0], spots, line, levels, ctx, {}) == pytest.approx(0.2)
    assert matchup.keep_share(keeper, None, spots, line, levels, ctx, {}) == 1.0  # an open spot: the add's own
    # A goalie add is a keeper; a player cut is judged on himself (a streaming spot: only his hold).
    assert matchup.keep_share(RosterPlayer(20, "G", "NYR", ["G"]), me[0], spots, line, levels, ctx, {}) == 1.0
    assert matchup.keep_share(None, me[0], spots, line, levels, ctx, {}) == 0.0
    assert matchup.keep_share(None, me[1], spots, line, levels, ctx, {}) == pytest.approx(0.5)


def test_the_cheapest_to_lose_counts_the_nights_he_would_be_in_my_lineup():
    # Six D for four slots. The weakest a game plays Wednesday, when no other D
    # does; the next weakest plays Monday and Tuesday behind four better D, so
    # he never makes the lineup: losing him costs nothing (Lindell, 2026-10-11).
    ctx = FakeContext()
    ctx.xfp = {21: 2.0, 22: 2.5, 23: 4.0, 24: 4.0, 25: 4.0, 26: 4.0}
    d = [RosterPlayer(21, "Light Night", "DAL", ["D"], "D"), RosterPlayer(22, "Full Nights", "BUF", ["D"], "BN")] + [
        RosterPlayer(i, f"D{i}", "NYR", ["D"], "D") for i in (23, 24, 25, 26)]
    schedule = {MON: [_game(MON, "NYR", "BUF")], TUE: [_game(TUE, "NYR", "BUF")], WED: [_game(WED, "DAL", "SEA")]}
    opponent = matchup.TeamWeek("them", 0, 60.0, 100.0, 20, 3, 0, 1.0)
    costs = matchup.cut_costs(d, opponent, ctx, schedule, {}, {}, {}, 0, [])
    assert costs[22] == pytest.approx(0.0) and costs[21] > 0 and costs[23] > costs[21]
    assert [p.id for p in matchup.drop_candidates(d, ctx, {}, costs)] == [22, 21]
    assert [p.id for p in matchup.drop_candidates(d, ctx, {})] == [21, 22]  # points a game alone


def test_the_shortlist_ranks_free_agents_by_the_weeks_a_move_is_valued_on(monkeypatch):
    # 2026-11-07, a Saturday: the teams playing twice that weekend filled the shortlist and Olivier,
    # idle that weekend with three games the next week, was never scored.
    monkeypatch.setattr(matchup, "POOL_PER_POSITION", 1)
    monkeypatch.setattr(matchup, "POOL_LONG_TERM_PER_POSITION", 0)
    ctx = FakeContext()
    ctx.xfp = {20: 2.0, 21: 3.0}
    weekend, keeper = RosterPlayer(20, "Weekend", "BOS", ["C"]), RosterPlayer(21, "Keeper", "NYR", ["C"])
    schedule = {MON: [_game(MON, "BOS", "PHI")], TUE: [_game(TUE, "BOS", "SEA")]}
    nxt = [MON + dt.timedelta(days=i) for i in (7, 9, 11)]
    ahead = {d: [_game(d, "NYR", "PHI")] for d in nxt}
    assert [p.id for p in matchup.shortlist([weekend, keeper], ctx, schedule, {}, {})] == [20]
    assert [p.id for p in matchup.shortlist([weekend, keeper], ctx, schedule, {}, {}, ahead_schedule=ahead)] == [21]


def test_a_swap_that_costs_the_drops_games_this_week_is_made_after_them_not_left_out():
    # The drop plays this week and the add doesn't: made now, the swap loses his games (until
    # 2026-11-07 it was left out). After his game on Monday it costs nothing, so it's made then
    # (plan.time_moves picks the day); if he plays the week's last day, it's made next Monday.
    roster = [RosterPlayer(1, "Star", "SEA", ["C"], "C"), RosterPlayer(2, "Depth", "BOS", ["D"], "D")]
    keeper = RosterPlayer(9, "Keeper", "NYR", ["D"])
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    early = {MON: [_game(MON, "BOS", "PHI")], TUE: [_game(TUE, "SEA", "NJD")], WED: [_game(WED, "SEA", "PHI")]}
    moves = matchup.candidate_moves(roster, opponent, [keeper], FakeContext(), early, {}, {}, future={}, weeks_after=0)
    m = next(m for m in moves if m.drop and m.drop.id == 2)
    assert not m.monday and m.week_gain == pytest.approx(0.0)
    late = {MON: [_game(MON, "SEA", "PHI")], TUE: [_game(TUE, "BOS", "NJD")]}
    moves = matchup.candidate_moves(roster, opponent, [keeper], FakeContext(), late, {}, {}, future={}, weeks_after=0)
    m = next(m for m in moves if m.drop and m.drop.id == 2)
    assert m.monday and m.week_gain == 0.0 and m.win_after == m.win_before


def test_a_waiver_claim_that_costs_the_drops_games_is_made_after_them_or_monday_too():
    # 2026-12-31, Doan: on waivers until Saturday, so any swap for him cost the drop's weekend
    # games and he was left out, while a free agent in the same spot was valued as a Monday add.
    from bot import messages
    THU = WED + dt.timedelta(days=1)
    roster = [RosterPlayer(1, "Star", "SEA", ["C"], "C"), RosterPlayer(2, "Depth", "BOS", ["D"], "D")]
    claim = RosterPlayer(9, "Claim", "NYR", ["D"])
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)

    def swap(schedule, ctx=None, waivers=None):
        moves = matchup.candidate_moves(roster, opponent, [claim], ctx or FakeContext(), schedule, {}, {}, future={},
                                        weeks_after=0, available_from=waivers)
        return next(m for m in moves if m.drop and m.drop.id == 2)

    late = {MON: [_game(MON, "SEA", "PHI")], TUE: [_game(TUE, "SEA", "NJD")], WED: [_game(WED, "BOS", "NJD")]}
    m = swap(late, waivers={9: TUE})  # the drop plays the week's last day: Monday
    assert m.monday and m.plays_from == TUE and m.week_gain == 0.0 and m.win_after == m.win_before
    assert _compose([dataclasses.replace(m, long_term=30.0, later_weight=0.009)], _price(0.05, 0.009))[0].when \
        == MON + dt.timedelta(days=7)
    assert "on waivers until Tue 10 Nov: add him Monday if nobody claims him" in matchup.move_text(m)
    assert "on waivers until Tue 10 Nov, so only if nobody claims him" in messages._detail(
        plan.Planned(m, MON + dt.timedelta(days=7), "monday"))

    # A day left after his last game: made then, never before the claim clears.
    early = {MON: [_game(MON, "BOS", "PHI")], TUE: [_game(TUE, "SEA", "NJD")], WED: [_game(WED, "BOS", "PHI")],
             THU: [_game(THU, "SEA", "PHI")]}
    m = swap(early, waivers={9: TUE})
    assert not m.monday and m.plays_from == TUE and m.week_gain == pytest.approx(0.0)

    # Yahoo's lock is the same: valued for Monday, when it's over.
    ctx = FakeContext()
    ctx.locked = {2: TUE}
    m = swap({**late, MON: [_game(MON, "BOS", "PHI")]}, ctx)
    assert m.monday and m.plays_from is None and not m.locked and m.week_gain == 0.0


def test_a_swap_made_monday_takes_mondays_add_even_with_this_weeks_left():
    samuelsson = RosterPlayer(6, "Mattias Samuelsson", "BUF", ["D"])
    olivier = matchup.Move(RosterPlayer(1, "Mathieu Olivier", "CBJ", ["RW"]), samuelsson, week_gain=0.0,
                           long_term=30.0, next_weeks=-1.0, games=0, win_before=0.06, win_after=0.06,
                           later_weight=0.009, monday=True)
    planned = _compose([olivier], _price(0.05, 0.009))
    assert [(q.move, q.when, q.why) for q in planned] == [(olivier, MON + dt.timedelta(days=7), "monday")]
    assert _compose([olivier], _price(0.05, 0.009), monday_slots=0) == []


def test_a_monday_swap_says_the_drop_plays_his_games_first():
    from bot import messages
    samuelsson = RosterPlayer(6, "Mattias Samuelsson", "BUF", ["D"])
    m = matchup.Move(RosterPlayer(1, "Mathieu Olivier", "CBJ", ["RW"]), samuelsson, week_gain=0.0, long_term=30.0,
                     next_weeks=-1.0, games=0, win_before=0.06, win_after=0.06, later_weight=0.009, monday=True)
    text = messages._detail(plan.Planned(m, MON + dt.timedelta(days=7), "monday"))
    assert "so Mattias Samuelsson plays his games left this week" in text and "does nothing" not in text


def test_a_could_stream_row_has_his_nights_in_all_three_weeks_of_the_grid():
    # 2026-11-07: Dach for Rakell's sheet showed EDM's four week-8 games blank (the rows had
    # this week's and next week's lineups only).
    from engine import report
    ctx = FakeContext()
    ctx.xfp = {1: 4.0, 2: 2.0, 10: 5.0}
    roster = [RosterPlayer(1, "Star", "BOS", ["C"], "C"), RosterPlayer(2, "Depth", "NJD", ["D"], "D")]
    schedule = {MON: [_game(MON, "NYR", "PHI")]}
    nxt = {MON + dt.timedelta(days=7): [_game(MON + dt.timedelta(days=7), "NYR", "PHI")]}
    third = {MON + dt.timedelta(days=14): [_game(MON + dt.timedelta(days=14), "NYR", "SEA")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    pool = [RosterPlayer(10, "Wing", "NYR", ["LW"])]
    ranked = matchup.candidate_moves(roster, opponent, pool, ctx, schedule, {}, {}, future={}, weeks_after=0)
    found = matchup.streamers(roster, ranked, ctx, schedule, nxt, {}, {}, third_schedule=third)
    days = [{"date": d.isoformat()} for d in sorted(schedule | nxt | third)]
    assert report._add_row(found[0], days)["cells"] == ["start", "start", "start"]


def test_a_move_keeps_the_adds_nights_as_its_lineups_were_solved():
    """The dashboard's move sheet draws these: a night with no slot free is "bench" (2026-11-19:
    Letang's grey dots read as three starts; Saturday's game sits behind four defensemen)."""
    roster = [RosterPlayer(1, "C1", "BOS", ["C"], "C"), RosterPlayer(11, "C2", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "NYR")], TUE: [_game(TUE, "NYR", "PHI")]}
    opponent = matchup.TeamWeek("them", 0, 5.0, 10.0, 2, 3, 0, 1.0)
    moves = matchup.candidate_moves(roster, opponent, [RosterPlayer(9, "Streamer", "NYR", ["C"])], FakeContext(),
                                    schedule, {}, {}, {}, 0)
    nights = moves[0].nights
    assert nights[MON][0] == matchup.BENCH  # both C slots go to the better centers
    assert nights[TUE][0] == "C" and set(nights) == {MON, TUE}


def test_a_skaters_lineup_night_carries_his_odds_to_play(monkeypatch):
    """What the dashboard reads to mark him out (matchup.LIKELY_OUT); his value is his points x the odds."""
    roster = [RosterPlayer(1, "C1", "BOS", ["C"], "C")]
    schedule = {MON: [_game(MON, "BOS", "NYR")]}
    monkeypatch.setattr(matchup.availability, "skater", lambda *a, **k: matchup.availability.Availability(0.0, "dtd"))
    week = matchup.project("me", roster, FakeContext(), schedule, {}, {})
    assert week.lineups[MON][1][1] == 0.0 and week.expected == 0.0
    assert matchup.night_kind(*week.lineups[MON][1], False) == "out"


def test_an_injured_goalies_own_return_reads_how_long_hes_been_out():
    # Bug fix 2026-12-10: _player_day didn't pass `missed`, so a goalie out a month came back on the
    # 1-2 game curve, while his teammates' share of his starts read the games he'd missed.
    ctx = FakeContext()
    goalie = _goalie(20, "BOS")
    later = MON + dt.timedelta(days=10)
    lines = {"BOS": {"g": LineInfo(groups={"g2"}, injury="out")}}

    def prob(missed):
        ctx.goalie_missed = lambda pid, team: missed
        return matchup._player_day(goalie, ctx, later, _game(later, "BOS", "TOR"), False, lines, {})[2]
    assert prob(20) == pytest.approx(availability.goalie(20, "G20", later, lines["BOS"]["g"], None, [], 0.9,
                                                         days_ahead=10, missed=20).prob)
    assert 0 < prob(20) < prob(1)


def test_a_back_to_back_days_away_splits_the_second_night_among_three_goalies():
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: {30: 0.6, 31: 0.3, 32: 0.1}[pid]
    ctx.team_goalies = lambda team: [(30, "Aa"), (31, "Bb"), (32, "Cc")]
    ctx.goalie_missed = lambda pid, team: 0
    wed = MON + dt.timedelta(days=2)
    third = matchup._player_day(_goalie(32, "BOS"), ctx, wed, _game(wed, "BOS", "TOR"), True, {}, {})[2]
    assert third == pytest.approx(availability.second_of_back_to_back(0.1, {30: 0.6, 31: 0.3}))
    assert third < 0.2 < availability.second_of_back_to_back(0.1)


def test_own_starts_are_for_goalies_on_the_chart():
    """The games he dressed for (ModelContext.own_starts) count for a goalie dressed or injured, not
    for one in the minors: his October starts there would read as his share now (Soderblom, 2026-12-27)."""
    ctx = SimpleNamespace(own_starts=lambda pid, team: ["his"])
    assert matchup.own_starts(1, "CHI", ctx, LineInfo(groups={"g"}, goalie_depth=2)) == ["his"]
    assert matchup.own_starts(1, "CHI", ctx, LineInfo(groups={"ir"}, injury="out")) == ["his"]
    assert matchup.own_starts(1, "CHI", ctx, None) is None
    assert matchup.own_starts(1, "CHI", SimpleNamespace(), LineInfo(groups={"g"}, goalie_depth=1)) is None


def test_tonights_confirmed_starter_moves_tomorrows_back_to_back():
    # 2026-12-31: the second night read everyone's share, whoever was confirmed for the first.
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: {30: 0.6, 31: 0.4}[pid]
    ctx.team_goalies = lambda team: [(30, "Aa"), (31, "Bb")]
    ctx.goalie_missed = lambda pid, team: 0
    tue = MON + dt.timedelta(days=1)
    goalie = RosterPlayer(30, "Aa", "BOS", ["G"])

    def second(starters, long_run=False):
        return matchup._player_day_cached(goalie, ctx, tue, _game(tue, "BOS", "TOR"), True, {}, starters, long_run,
                                          False, True)[2]
    for long_run in (False, True):  # the long run's days are cached: per pick
        his = second({"BOS": {"goalie_name": "Aa", "confirmed": True}}, long_run)
        partners = second({"BOS": {"goalie_name": "Bb", "confirmed": True}}, long_run)
        assert his < 0.15 < second({}, long_run) < partners and partners > 0.9


def test_a_teams_start_odds_leave_room_for_an_injured_goalies_return():
    # 2026-12-31: Wedgewood, Nabokov and an injured Blackwood summed to 1.25 a night, back-to-backs included.
    ctx = FakeContext()
    ctx.prior_start_share = lambda pid: {30: 0.6, 31: 0.5, 32: 0.4}[pid]
    names = {30: "Hurt", 31: "Bb", 32: "Cc"}
    ctx.team_goalies = lambda team: list(names.items())
    ctx.goalie_missed = lambda pid, team: 11
    lines = {"BOS": {"hurt": LineInfo(groups={"ir"}, injury="out"), "bb": LineInfo(groups={"g"}, goalie_depth=1),
                     "cc": LineInfo(groups={"g"}, goalie_depth=2)}}
    later = MON + dt.timedelta(days=30)
    for played_yesterday in (False, True):
        odds = {pid: matchup._player_day(RosterPlayer(pid, name, "BOS", ["G"]), ctx, later, _game(later, "BOS", "TOR"),
                                         played_yesterday, lines, {}, True)[2] for pid, name in names.items()}
        assert odds[30] > 0.2 and sum(odds.values()) == pytest.approx(1.0, abs=0.04)
