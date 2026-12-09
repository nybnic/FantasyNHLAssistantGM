"""scripts/check_sigma.py's --from-day: a week projected from its Sunday on, on a
made-up season (offline), and its helpers."""
import datetime as dt
import random
import sys

import pytest

from clients.nhl_stats import GoalieGame, SkaterGame
from scripts import check_sigma

D = dt.date(2025, 10, 6)  # a Monday


def test_banked_starts_counts_two_goalie_slots_a_day():
    mon, tue, wed = D, D + dt.timedelta(days=1), D + dt.timedelta(days=2)
    starts = [{mon: 5.0, tue: 4.0}, {mon: 9.0}, {mon: 1.0, wed: 3.0}]
    # Monday's three starts fill two slots, the better two.
    assert check_sigma.banked_starts(starts, [mon, tue]) == (3, 5.0 + 9.0 + 4.0)
    assert check_sigma.banked_starts(starts, []) == (0, 0.0)


def test_tails_pool_both_sides_against_one_normal_tail():
    zs = [-2.0, -0.5, 0.0, 0.5, 2.0]
    (k, got, normal), = check_sigma.tails(zs, cuts=(1.0,))
    assert (k, got) == (1.0, 0.2)  # 2 of 5 beyond 1 sigma, either side: 1 in 5 for one side
    assert normal == pytest.approx(0.1587, abs=1e-4)


def _season(year: int, rng: random.Random):
    """32 teams of 4 C, 3 L, 3 R, 6 D and 2 goalies, every team playing every other day."""
    skaters, goalies = [], []
    start = dt.date(year, 10, 1)
    for t in range(32):
        team = f"T{t:02d}"
        roster = [(1000 * t + i, pos) for i, pos in enumerate("CCCCLLLRRRDDDDDD")]
        for day in range(0, 170, 2):
            date = start + dt.timedelta(days=day + t % 2)
            game_id = year * 1000 + day * 32 + t
            for pid, pos in roster:
                stats = {"g": rng.random() < 0.15, "a": rng.random() < 0.25, "sog": rng.randint(0, 5),
                         "hit": rng.randint(0, 3), "blk": rng.randint(0, 3)}
                skaters.append(SkaterGame(pid, f"P{pid}", pos, team, "X", date, game_id,
                                          {k: float(v) for k, v in stats.items()}, toi=1000.0))
            starter = 1000 * t + 900 + (rng.random() < 0.35)
            for gid in (1000 * t + 900, 1000 * t + 901):
                saves = rng.randint(18, 32)
                goalies.append(GoalieGame(gid, f"G{gid}", team, "X", date, game_id, gid == starter, True,
                                          {"gs": float(gid == starter), "w": float(rng.random() < 0.5),
                                           "ga": float(rng.randint(0, 5)), "sv": float(saves)},
                                          shots_against=saves + 3.0))
    return sorted(skaters, key=lambda g: g.date), sorted(goalies, key=lambda g: g.date)


def test_from_day_runs_on_a_made_up_season(monkeypatch, capsys):
    rng = random.Random(3)
    seasons = {s: _season(s // 10_000, rng) for s in (20252026, 20242025, 20232024)}
    monkeypatch.setattr(check_sigma.nhl_stats, "skater_games", lambda s: seasons[s][0])
    monkeypatch.setattr(check_sigma.nhl_stats, "goalie_games", lambda s: seasons[s][1])
    monkeypatch.setattr(check_sigma.nhl_stats, "skater_birth_dates", lambda s: {})
    monkeypatch.setattr(sys, "argv", ["check_sigma", "--leagues", "1", "--from-day", "6", "1", "0"])
    check_sigma.main_()
    out = capsys.readouterr().out
    assert "== from Sun on (1 day still to play) ==" in out
    assert "== from Mon on (7 days still to play) ==" in out
    assert "== from Tue on (6 days still to play) ==" in out
    assert out.count("k 1.44:") == 3
    assert out.count("both goalie minimums met by then") == 2  # not for Monday


def test_from_day_and_ahead_dont_mix(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_sigma", "--ahead", "1", "--from-day", "6"])
    with pytest.raises(SystemExit):
        check_sigma.main_()


def test_slope_se_clusters_by_week():
    xs, ys = [-2.0, -1.0, 1.0, 2.0], [-1.6, -0.8, 0.8, 1.6]
    b, se = check_sigma.slope_se(xs, ys, ["w1", "w1", "w2", "w2"])
    assert (b, se) == (pytest.approx(0.8), pytest.approx(0.0))  # on a line: no error
    # Residuals +1, -1, -1, +1 at x -2, -1, 1, 2 (slope 0 by symmetry): week sums of x * e are
    # -2 + 1 = -1 and -1 + 2 = 1, so SE = sqrt(g / (g - 1) * 2) / Sxx = sqrt(2 * 2) / 10.
    b, se = check_sigma.slope_se(xs, [1.0, -1.0, -1.0, 1.0], ["w1", "w1", "w2", "w2"])
    assert b == pytest.approx(0.0)
    assert se == pytest.approx((2 * 2) ** 0.5 / 10)


def test_slope_difference_is_paired():
    """The same noise in two variants cancels in their difference: only the 0.2 apart is left."""
    xs, weeks = [-2.0, -1.0, 1.0, 2.0], ["w1", "w1", "w2", "w2"]
    noise = [1.0, -1.0, -1.0, 1.0]
    one = check_sigma.slope_terms(xs, [0.9 * x + e for x, e in zip(xs, noise)], weeks)
    other = check_sigma.slope_terms(xs, [0.7 * x + e for x, e in zip(xs, noise)], weeks)
    diff, se = check_sigma.slope_diff_se(one, other)
    assert (diff, se) == (pytest.approx(0.2), pytest.approx(0.0))
    assert check_sigma.slope_se(xs, [0.9 * x + e for x, e in zip(xs, noise)], weeks)[1] == pytest.approx(0.2)


def test_third_goalie_counts_only_when_filling_in():
    """Three goalies, two slots: the best two sit on Monday and the third starts. The plain
    lineup (on means) leaves him on the bench; filling in (the bot since 2026-12-08) counts
    him, in the projection (more expected starts) and in the outcome."""
    mon, tue = D, D + dt.timedelta(days=1)

    def night(acts):  # (pid, positions, mean, variance, P(start), actual)
        return [(1, ("G",), 0.6 * 10, 21.0, 0.6, acts[0]), (2, ("G",), 0.6 * 9, 21.0, 0.6, acts[1]),
                (3, ("G",), 0.5 * 5, 21.0, 0.5, acts[2])]
    nights = {mon: night((None, None, 4.0)), tue: night((7.0, 6.0, None))}
    plain = check_sigma.score_nights(nights)
    filled = check_sigma.score_nights(nights, fill_in=True)
    assert plain.got_g == 0.0  # 2 starts counted: under the 3-game minimum
    assert filled.got_g == 4.0 + 7.0 + 6.0  # 3 starts: the minimum met
    assert filled.exp_g > plain.exp_g
    assert plain.got_sk == filled.got_sk == 0.0


def test_variants_take_the_projection_and_the_outcome_they_name():
    week = {k: check_sigma.Week(i, 1.0, 10 * i, i, 10 * i, 0.0, 0.0)
            for i, k in enumerate(("now", "healthy", "now_r", "repl", "oracle", "fill", "botg", "gshare"))}
    out = check_sigma.variants_of(week)
    assert out["(c) daily lineup in the outcome"].expected == week["now"].expected
    assert out["(c) daily lineup in the outcome"].got == week["oracle"].got
    assert out["(iii-a) streamer in the outcome"].got == week["now_r"].got
    assert out["(i) as now"] == week["now"]


def test_replacement_level_is_the_next_half_round():
    pool = {"D": [(float(v), v) for v in range(100)], "G": [(1.0, 0)]}
    # 16 teams x 4 D drafted (99..36), the next 32 (35..4): their median
    assert check_sigma.replacement_level(pool)["D"] == 19.0


def test_decompose_runs_on_a_made_up_season(monkeypatch, capsys):
    rng = random.Random(5)
    seasons = {s: _season(s // 10_000, rng) for s in (20252026, 20242025, 20232024)}
    monkeypatch.setattr(check_sigma.nhl_stats, "skater_games", lambda s: seasons[s][0])
    monkeypatch.setattr(check_sigma.nhl_stats, "goalie_games", lambda s: seasons[s][1])
    monkeypatch.setattr(check_sigma.nhl_stats, "skater_birth_dates", lambda s: {})
    monkeypatch.setattr(sys, "argv", ["check_sigma", "--leagues", "1", "--decompose"])
    check_sigma.main_()
    out = capsys.readouterr().out
    assert "the margin's shrink by source" in out
    for name, _, _ in check_sigma.DECOMPOSE:
        assert name in out
