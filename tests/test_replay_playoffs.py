"""The playoff replay's league arithmetic (scripts/replay_playoffs.py): standings, the reseeded
bracket with its 3rd-place game, the prize, and what a week is worth in it."""
import math

import pytest

from scripts import replay_playoffs as rp


def test_standings_count_each_pair_once_and_seed_by_wins_then_points_for():
    pairs = [{0: 1, 1: 0, 2: 3, 3: 2}, {0: 2, 2: 0, 1: 3, 3: 1}, {0: 3, 3: 0, 1: 2, 2: 1}]
    scores = [[10, 5, 7, 7], [0, 0, 0, 0], [3, 9, 8, 4]]
    wins, pf = rp.standings(scores, pairs, [0, 2], teams=4)  # week 1 (no games) is no matchup
    assert wins == [1, 1, 0, 1]  # 2 v 3 tied in week 0: neither wins
    assert pf == [13, 14, 15, 11]
    assert rp.seeding(wins, pf) == [1, 0, 3, 2]


def test_the_bracket_reseeds_breaks_ties_to_the_higher_seed_and_plays_for_third():
    seeds = list(range(10, 18))  # seed 1 = team 10 ... seed 8 = team 17
    b = rp.Bracket(seeds)
    assert b.games() == [(10, 17, "title"), (11, 16, "title"), (12, 15, "title"), (13, 14, "title")]
    # Upsets: 8 beats 1, 6 beats 3; 2 v 7 tied goes to 2.
    score = {10: 1, 17: 2, 11: 5, 16: 5, 12: 1, 15: 2, 13: 3, 14: 1}
    b.play(score)
    # Reseeded: 2 (11) v 8 (17), 4 (13) v 6 (15).
    assert b.games() == [(11, 17, "title"), (13, 15, "title")]
    assert b.opponent(17) == 11 and b.opponent(10) is None
    b.play({11: 9, 17: 1, 13: 1, 15: 9})
    assert b.games() == [(11, 15, "title"), (13, 17, "third")]
    b.play({11: 1, 15: 2, 13: 4, 17: 4})  # the 3rd-place game tied: the higher seed (13)
    assert b.place == {15: "champion", 11: "runner_up", 13: "third", 17: "fourth"}


def test_the_prize_and_its_smoothed_playoff_share():
    assert rp.prize("champion", True) == pytest.approx(0.70)
    assert rp.prize(None, False) == 0.0 and rp.prize("fourth", False) == 0.0
    assert rp.smoothed_prize([1, 1, 1]) == pytest.approx(0.45)
    assert rp.smoothed_prize([1, 0, 1]) == pytest.approx(0.10)
    # Even odds: title 1/8, runner-up 1/8, third 1/8.
    assert rp.smoothed_prize([0.5, 0.5, 0.5]) == pytest.approx((0.45 + 0.20 + 0.10) / 8)


def test_the_playoff_price_paces_the_six_kept_adds_and_any_left_over():
    assert rp.playoff_price(30, 21, 21) == pytest.approx(0.08)  # 6 over 3 weeks: the bar
    assert rp.playoff_price(26, 21, 21) < 0.08  # 10 left: cheaper
    assert rp.playoff_price(32, 22, 21) == pytest.approx(0.08)  # 4 over 2 weeks: the even pace
    assert rp.playoff_price(34, 22, 21) == pytest.approx(0.32)  # 2 over 2: twice the pace needed
    assert rp.playoff_price(36, 23, 21) == math.inf


def test_the_standings_weight_is_this_weeks_leverage_over_a_typical_weeks_clipped():
    assert rp.leverage_weight(0.2, 0.1) == pytest.approx(2.0)
    assert rp.leverage_weight(0.9, 0.1) == rp.LEVERAGE_CLIP[1]
    assert rp.leverage_weight(0.1, None) == 1.0 and rp.leverage_weight(0.1, 0.0) == 1.0


def test_a_playoff_week_is_worth_more_of_the_pool_than_a_regular_week():
    means = [250.0] * 16
    reg, po = rp.prize_worth(means, [35.0] * 16, 0, [1 + k % 15 for k in range(15)], sims=4000, seed=1)
    assert 0 < reg < 0.06
    assert len(po) == 3 and all(p > reg for p in po)
    # Even teams: the final is played half the time I make it to week 26's games, 1/8 of seasons
    # (P(playoffs) 1/2 x 1/4), and the 3rd-place game as often: 1/8 x 0.25 + 1/8 x 0.10.
    assert po[2] == pytest.approx(0.125 * 0.25 + 0.125 * 0.10, abs=0.01)


def test_standings_leverage_is_positive_for_a_bubble_team():
    strengths = {u: (250.0, 35.0) for u in range(16)}
    record = {u: {"w": 5, "pf": 2500.0} for u in range(16)}
    lev, typical = rp.standings_weight(strengths, 0, record, [1 + k % 15 for k in range(8)], list(range(1, 9)),
                                       sims=1000)
    assert 0.05 < lev < 0.4 and typical is not None and typical > 0
