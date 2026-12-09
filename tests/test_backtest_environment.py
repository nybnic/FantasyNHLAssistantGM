import datetime as dt

import pytest

from clients.nhl_stats import SkaterGame
from model.projections import SKATER_STATS, SkaterPrior, project_skater
from scripts import backtest


def _prior(scale=1.0):
    rates = {s: 0.0001 * scale for s in SKATER_STATS}
    rates["hit"] = rates["blk"] = 0.002 * scale
    return SkaterPrior("C", toi=1000.0, pp_toi=100.0, per_toi=rates)


def _game(pid, day, **stats):
    return SkaterGame(player_id=pid, name=f"p{pid}", position="C", team="AAA", opponent="BBB",
                      date=dt.date(2025, 10, day), game_id=day, stats={s: 0.0 for s in SKATER_STATS} | stats,
                      toi=1000.0, pp_toi=100.0)


def test_the_pool_compares_results_with_the_priors_over_the_same_games():
    priors = {1: _prior(), 2: _prior(2.0)}
    games = [_game(1, 1, g=1, hit=3), _game(2, 1, hit=1), _game(3, 1, g=5)]  # 3 has no prior: left out
    pool = backtest.env_pool(games, priors)
    assert pool["n"] == 2
    assert pool["actual"]["g"] == 1 and pool["actual"]["hit"] == 4
    assert pool["expected"]["g"] == pytest.approx(0.1 + 0.2)
    assert pool["expected"]["ppg"] == pytest.approx(0.01 + 0.02)  # PP stats on PP time
    raw = backtest.env_factor(pool)
    assert raw["hit"] == pytest.approx(4 / 6) and raw["pm"] == 1.0  # plus-minus is never scaled


def test_the_factor_shrinks_toward_one_or_toward_last_season():
    pool = {"actual": {"g": 120.0}, "expected": {"g": 100.0}, "n": 1000}
    assert backtest.env_factor(pool, events=100)["g"] == pytest.approx(220 / 200)
    assert backtest.env_factor(pool, player_games=1000)["g"] == pytest.approx(1.1)
    assert backtest.env_factor(pool, events=100, toward={"g": 1.3})["g"] == pytest.approx(250 / 200)
    assert backtest.env_factor(pool, events=1e12)["g"] == pytest.approx(1.0)
    assert backtest.env_factor(pool)["a"] == 1.0  # no evidence


def test_a_factor_on_the_prior_is_exactly_the_projection_of_the_scaled_prior():
    prior = _prior()
    past = [_game(1, d, g=d % 2, a=1, hit=2, blk=1, ppa=1) for d in range(1, 9)]
    a, b = backtest.env_parts(prior, past)
    factor = {s: 1.0 + 0.05 * i for i, s in enumerate(SKATER_STATS)}
    scaled = SkaterPrior(prior.position, prior.toi, prior.pp_toi,
                         {s: r * factor[s] for s, r in prior.per_toi.items()})
    assert backtest.env_xfp(a, b, factor) == pytest.approx(project_skater(scaled, past).xfp)
    assert backtest.env_xfp(a, b, {}) == pytest.approx(project_skater(prior, past).xfp)
    assert 0 < backtest.scoring_share(a, b) < 1


def _row(monday, pid, base, model, actual, n=3, group="F", share=0.5, band=True):
    return {"monday": monday, "pid": pid, "group": group, "band": band, "share": share,
            "xfp": {"baseline": base, "m": model}, "win": {"next week": (n, actual)}}


def test_paired_scores_mae_pairwise_and_bias():
    m1, m2 = dt.date(2025, 10, 20), dt.date(2025, 10, 27)
    rows = [_row(m1, 1, 4.0, 5.0, 5.0), _row(m1, 2, 5.0, 4.0, 4.0),
            _row(m2, 1, 4.0, 4.5, 5.0), _row(m2, 2, 4.0, 4.0, 3.0)]
    base_mae, d, se = backtest.paired_mae(rows, "next week", "m")
    assert base_mae == pytest.approx(1.0) and d == pytest.approx((0 + 0 + 0.5 + 1) / 4 - 1.0) and se >= 0
    bias, _ = backtest.mean_bias(rows, "next week", "baseline")
    assert bias == pytest.approx((-1 + 1 - 1 + 1) / 4)
    pw = backtest.paired_pairwise(rows, "next week", ["m"])["m"]
    # m ranks both Mondays right; the baseline is wrong on the first and tied on the second (half).
    assert pw[0] == pytest.approx(1.0) and pw[1] == pytest.approx(1.0 - 0.25)


def test_relative_gap_reads_how_scorers_and_grinders_move_and_miss():
    monday = dt.date(2025, 10, 20)
    rows = []
    for i in range(6):  # same base xFP; two scorers lifted +0.2, two grinders not; scorers beat theirs by 0.3
        share = (0.8, 0.8, 0.5, 0.5, 0.2, 0.2)[i]
        lift = 0.2 if share == 0.8 else 0.0
        actual = 4.3 if share == 0.8 else 4.0
        rows.append(_row(monday, i, 4.0, 4.0 + lift, actual, share=share))
    gap = backtest.relative_gap(rows, "next week", "m")
    assert gap["gap change"][0] == pytest.approx(0.2)
    assert gap["base miss"][0] == pytest.approx(0.3) and gap["model miss"][0] == pytest.approx(0.1)
