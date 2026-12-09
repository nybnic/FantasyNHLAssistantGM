"""The goals-from-shots backtest variant (scripts/backtest.py --shooting): its pure parts."""
import datetime as dt

import pytest

from clients.nhl_stats import SkaterGame
from model.projections import SEASON_WEIGHTS, SKATER_STATS, SkaterPrior
from scripts.backtest import (
    goals_from_shots,
    paired_error,
    shooting_pairwise,
    shooting_history,
    shooting_pct,
    with_shooting_prior,
)


def _game(pid: int, position: str, goals: float, shots: float) -> SkaterGame:
    return SkaterGame(player_id=pid, name=f"Skater {chr(64 + pid)}", position=position, team="TOR", opponent="BOS",
                      date=dt.date(2025, 1, 1), game_id=pid, stats={"g": goals, "sog": shots})


def test_shooting_history_weights_seasons_and_splits_groups():
    last = [_game(1, "C", 2, 10), _game(2, "D", 1, 20)]
    before = [_game(1, "C", 0, 10)]
    players, groups = shooting_history([last, before])
    w = SEASON_WEIGHTS[1]
    assert players[1] == pytest.approx((2.0, 10 + w * 10))
    assert players[2] == pytest.approx((1.0, 20.0))
    assert groups["F"] == pytest.approx(2 / (10 + w * 10))
    assert groups["D"] == pytest.approx(1 / 20)


def test_shooting_pct_regresses_toward_the_group():
    assert shooting_pct(0, 0, 0.10, 150) == pytest.approx(0.10)  # no shots: the group's
    assert shooting_pct(30, 150, 0.10, 150) == pytest.approx(0.15)  # halfway from 20% at 150 shots
    assert shooting_pct(30, 150, 0.10, 0) == pytest.approx(0.20)  # no regression: his own


def test_goals_from_shots_moves_goals_only_unless_subsets():
    per_game = {s: 0.0 for s in SKATER_STATS} | {"g": 0.3, "sog": 3.0, "ppg": 0.1, "gwg": 0.05, "a": 0.4}
    plain = goals_from_shots(per_game, 0.15)
    assert plain["g"] == pytest.approx(0.45)
    assert plain["ppg"] == 0.1 and plain["a"] == 0.4
    scaled = goals_from_shots(per_game, 0.15, scale_subsets=True)
    assert scaled["ppg"] == pytest.approx(0.15) and scaled["gwg"] == pytest.approx(0.075)
    assert scaled["a"] == 0.4
    assert per_game["g"] == 0.3  # the input is left alone


def test_with_shooting_prior_sets_the_goals_rate_from_shots():
    prior = SkaterPrior("C", 1000.0, 100.0, {s: 0.001 for s in SKATER_STATS} | {"sog": 0.002})
    out = with_shooting_prior(prior, 0.1)
    assert out.per_toi["g"] == pytest.approx(0.0002)
    assert out.per_toi["a"] == prior.per_toi["a"] and out.toi == prior.toi
    assert prior.per_toi["g"] == 0.001


def _record(pid, week, actual, base, model, n=3, group="F"):
    return {"pid": pid, "week": week, "block": week, "group": group, "n": n, "actual": actual,
            "xfp": {"base": base, "model": model}}


def test_paired_error_difference_and_clustered_se():
    rows = [_record(1, 0, 3.0, 2.0, 2.5), _record(1, 1, 3.0, 2.0, 2.5), _record(2, 0, 1.0, 2.0, 1.0)]
    mae, diff, se = paired_error(rows, "actual", "xfp", "base", "model")
    assert mae == pytest.approx((0.5 + 0.5 + 0.0) / 3)
    assert diff == pytest.approx((-0.5 - 0.5 - 1.0) / 3)
    # player 1's two weeks are one cluster: residuals -0.5+2/3 twice, player 2's -1+2/3 (x3 games each)
    by_player = [3 * 2 * (-0.5 + 2 / 3), 3 * (-1.0 + 2 / 3)]
    assert se == pytest.approx(sum(v * v for v in by_player) ** 0.5 / 9)
    mse, dsq, _ = paired_error(rows, "actual", "xfp", "base", "model", square=True)
    assert mse == pytest.approx((0.25 + 0.25 + 0.0) / 3)
    assert dsq == pytest.approx((0.25 - 1) * 2 / 3 + (0.0 - 1.0) / 3)


def test_paired_pairwise_same_pairs_ties_count_half():
    rows = [_record(1, 0, 5.0, 3.0, 3.0), _record(2, 0, 3.0, 2.0, 3.0), _record(3, 0, 1.0, 1.0, 1.0),
            _record(4, 0, 9.0, 0.0, 0.0, n=1)]  # one game: left out
    acc, diff, se = shooting_pairwise(rows, "base", "model")
    assert acc == pytest.approx((0.5 + 1 + 1) / 3)  # base ranks all 3 pairs right
    assert diff == pytest.approx(-0.5 / 3)
    assert se == pytest.approx(0.0)  # one block
