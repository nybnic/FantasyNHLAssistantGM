"""The optimizer's-curse shrinks the replay tries (scripts/shrink.py): move kinds, the parts'
realization slopes fit by kind, a gain scaled by part, and the James-Stein style noise shrink."""
import datetime as dt

import pytest

from scripts import shrink

MON = dt.date(2025, 11, 3)


def _record(kind, now, ahead, later, real):
    return {"move_kind": kind, "week_pts": now, "ahead_pts": ahead, "later_pts": later, "real": real}


def test_a_moves_kind_says_which_way_a_goalie_goes_else_whether_the_position_changes():
    assert shrink.move_kind(True, True) == "goalie for goalie"
    assert shrink.move_kind(True, False, None, "C") == "goalie for skater"
    assert shrink.move_kind(False, True, "D", None) == "skater for goalie"
    assert shrink.move_kind(False, False, "C", "C") == "skater, same position"
    assert shrink.move_kind(False, False, "C", "D") == "skater, position change"


def test_the_realization_slope_runs_through_the_origin_and_weighs_the_big_predictions():
    assert shrink.slope([1.0, 2.0], [0.5, 1.0]) == pytest.approx(0.5)
    assert shrink.slope([1.0, 10.0], [1.0, 5.0]) == pytest.approx((1 + 50) / 101)
    assert shrink.slope([0.0], [3.0]) == 1.0  # nothing predicted: no evidence, no shrink


def test_parts_split_what_stood_into_this_week_the_two_ahead_and_later():
    r = _record("goalie for goalie", 4.0, [3.0, 2.0], 10.0, [1.0, 2.0, 3.0, 4.0, 5.0])
    assert shrink.parts_of(r) == {"now": (4.0, 1.0), "ahead1": (3.0, 2.0), "ahead2": (2.0, 3.0), "later": (10.0, 9.0)}
    gone = _record("goalie for goalie", 4.0, [], 0.0, [1.0])  # left after a week, no weeks ahead valued
    assert shrink.parts_of(gone)["ahead1"] == (0.0, 0.0) and shrink.parts_of(gone)["later"] == (0.0, 0.0)


def test_factors_are_fit_by_kind_and_a_thin_kind_takes_the_all_moves_factors():
    goalies = [_record("goalie for goalie", 2.0, [2.0, 2.0], 10.0, [2.0, 1.0, 1.0, 5.0])] * shrink.MIN_KIND_MOVES
    skaters = [_record("skater, same position", 2.0, [2.0, 2.0], 10.0, [2.0, 2.0, 2.0, 10.0])] * 5
    table = shrink.fit_factors(goalies + skaters)
    assert shrink.factors_for(table, "goalie for goalie") == pytest.approx((1.0, 0.5, 0.5, 0.5))
    assert table["skater, same position"] == table["all"]  # 5 moves: too few for their own
    assert table["all"]["later"] == pytest.approx((100 * 50 + 5 * 100) / (105 * 100))
    wild = shrink.fit_factors([_record("goalie for goalie", 1.0, [1.0, 1.0], 1.0, [9.0, -9.0, 0.0, 0.0])])
    assert wild["all"]["now"] == shrink.FACTOR_RANGE[1] and wild["all"]["ahead1"] == shrink.FACTOR_RANGE[0]


def test_a_gain_is_scaled_by_part_the_weeks_ahead_and_the_days_after_them():
    w1 = {MON + dt.timedelta(days=7 + i) for i in range(7)}
    w2 = {MON + dt.timedelta(days=14 + i) for i in range(7)}
    later = MON + dt.timedelta(days=30)
    gain = {MON + dt.timedelta(days=8): 2.0, MON + dt.timedelta(days=15): 2.0, later: 2.0}
    out = shrink.scale_gain(gain, [w1, w2], (9.0, 0.5, 0.25, 0.1))
    assert out == {MON + dt.timedelta(days=8): 1.0, MON + dt.timedelta(days=15): 0.5, later: pytest.approx(0.2)}
    assert shrink.goalie_half("goalie for skater") == (1.0, 1.0, 1.0, shrink.GOALIE_HALF)
    assert shrink.goalie_half("skater, same position") == (1.0, 1.0, 1.0, 1.0)


def test_noise_falls_with_evidence_and_a_goalies_share_is_noisiest_in_between():
    assert shrink.skater_rate_var(3.0, 0) > shrink.skater_rate_var(3.0, 40) > shrink.skater_rate_var(3.0, 80)
    half, full = shrink.goalie_rate_var(0.5, 9.0, 10), shrink.goalie_rate_var(1.0, 9.0, 10)
    assert half > full > 0  # 10 of 10 starts is still a guess about the next ten
    assert shrink.move_noise(1.0, 3.0, 2.0, 2.0) == pytest.approx(9.0 + 8.0)


def test_the_eb_shrink_keeps_more_of_a_quiet_move_than_a_noisy_one_toward_zero():
    rates, noises = [4.0, 2.0, 2.0], [1.0, 1.0, 4.0]
    signal = shrink.signal_var(rates, noises)
    assert signal == pytest.approx(8.0 - 2.0)
    assert shrink.eb_factor(signal, 1.0) == pytest.approx(6 / 7) and shrink.eb_factor(signal, 4.0) == pytest.approx(0.6)
    assert shrink.signal_var([1.0], [10.0]) == pytest.approx(shrink.SIGNAL_FLOOR)  # all noise: the floor
    assert shrink.eb_factor(0.0, 0.0) == 1.0
