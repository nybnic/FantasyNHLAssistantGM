import pytest

from config.league import MY_TEAM, REGULAR_SEASON_WEEKS, SCHEDULE, league_pairs
from engine import season

TEAMS = sorted(set(SCHEDULE)) + [MY_TEAM]


def _even(points=200.0):
    return {t: (points, 30.0) for t in TEAMS}


def test_even_teams_make_the_playoffs_half_the_time_and_win_one_title_in_sixteen():
    odds = season.simulate(_even(), MY_TEAM, 2, 0.5, sims=6000)
    assert odds.playoffs == pytest.approx(0.5, abs=0.03)
    assert odds.title == pytest.approx(1 / 16, abs=0.015)
    assert odds.seed == pytest.approx(4.5, abs=0.3)
    assert 0.8 < odds.weight < 1.1  # an early week is about a typical one


def test_a_stronger_team_is_likelier_to_make_it_and_to_win():
    strengths = _even()
    strengths[MY_TEAM] = (230.0, 30.0)
    odds = season.simulate(strengths, MY_TEAM, 2, 0.5, sims=3000)
    assert odds.playoffs > 0.9 and odds.title > 0.25


def test_standings_decide_how_much_a_late_week_matters():
    bubble = {t: {"w": 10, "pf": 4000.0} for t in TEAMS}
    late = season.simulate(_even(), MY_TEAM, 21, 0.5, bubble, sims=3000)
    assert late.leverage > 0.3  # a win at 10-10 moves the playoff odds a lot
    locked = dict(bubble, **{MY_TEAM: {"w": 18, "pf": 4400.0}})
    odds = season.simulate(_even(), MY_TEAM, 21, 0.5, locked, sims=3000)
    assert odds.playoffs == 1.0 and odds.leverage < season.MIN_LEVERAGE
    assert "barely moves your playoff odds" in season.text(odds)


def test_this_weeks_leverage_is_paired_so_it_is_stable_across_seeds():
    weights = [season.simulate(_even(), MY_TEAM, 2, 0.5, sims=4000, seed=s).weight for s in (1, 2, 3)]
    assert max(weights) - min(weights) < 0.1


def test_no_odds_without_every_team_or_outside_the_regular_season():
    assert season.simulate({MY_TEAM: (200.0, 30.0)}, MY_TEAM, 2, 0.5) is None
    assert season.simulate(_even(), MY_TEAM, 24, 0.5) is None


def test_the_plan_line_reads_naturally():
    odds = season.SeasonOdds(playoffs=0.62, title=0.09, leverage=0.18, typical=0.12, seed=4.2)
    assert season.text(odds) == ("Season: playoffs 62% (seed ~4), title 9%. "
                                 "A win this week: playoffs +18 pts, 1.5x a typical week left.")


def test_this_weeks_known_pairings_are_played_when_they_cover_everyone():
    strengths = _even()
    others = [t for t in TEAMS if t not in (MY_TEAM, SCHEDULE[1])]
    pairs = [[others[i], others[i + 1]] for i in range(0, len(others), 2)]
    plain = season.simulate(strengths, MY_TEAM, 2, 0.5, sims=2000)
    partial = season.simulate(strengths, MY_TEAM, 2, 0.5, sims=2000, pairs=pairs[:3])
    assert partial == plain  # incomplete: the league's schedule
    known = season.simulate(strengths, MY_TEAM, 2, 0.5, sims=2000, pairs=pairs)
    assert known != plain and 0.4 < known.playoffs < 0.6


def test_the_league_schedule_has_every_team_once_a_week_and_my_opponents():
    for w in range(1, REGULAR_SEASON_WEEKS + 1):
        pairs = league_pairs(w)
        assert sorted(t for p in pairs for t in p) == sorted(TEAMS)
        assert {MY_TEAM, SCHEDULE[w - 1]} in [set(p) for p in pairs]
    assert len({frozenset(p) for w in range(1, 16) for p in league_pairs(w)}) == 16 * 15 / 2  # all meet once


def test_the_other_teams_play_their_real_opponents_in_every_week_left():
    """Strong teams beat weak ones, so the final wins are those of the real matchups."""
    strong = set(TEAMS[:8])
    strengths = {t: (1000.0 if t in strong else 100.0, 1.0) for t in TEAMS}
    rows = season.standings_table(strengths, MY_TEAM, 20, 0.5, sims=200)
    for team in set(TEAMS) - {MY_TEAM, SCHEDULE[19]}:
        meets = [next(set(p) - {team} for p in league_pairs(w) if team in p).pop() for w in range(20, 24)]
        row = next(r for r in rows if r["team"] == team)
        if all((team in strong) != (o in strong) for o in meets):
            assert row["wins"] == (4 if team in strong else 0)
        low = sum(team in strong and o not in strong for o in meets)
        assert low <= row["wins"] <= low + sum((o in strong) == (team in strong) for o in meets)


def test_playoff_opponents_are_a_distribution_over_the_teams_i_could_meet_each_round():
    from config.league import LEAGUE_TEAMS, PLAYOFF_WEEKS
    teams = [f"T{i}" for i in range(LEAGUE_TEAMS)]
    strengths = {t: (200.0 + 5 * i, 30.0) for i, t in enumerate(teams)}
    schedule = tuple(teams[1 + (w % (LEAGUE_TEAMS - 1))] for w in range(30))
    paths = season.playoff_opponents(strengths, "T0", 20, 0.5, sims=4000, schedule=schedule)
    assert list(paths) == list(PLAYOFF_WEEKS)
    first, final = paths[PLAYOFF_WEEKS[0]], paths[PLAYOFF_WEEKS[-1]]
    assert 0 < final["playing"] < first["playing"] < 1  # fewer of me reach the final than the playoffs
    for w in paths.values():
        assert abs(sum(w["opponents"].values()) - 1) < 1e-9 and "T0" not in w["opponents"]
    # The same seasons as simulate's: the title odds don't change.
    odds = season.simulate(strengths, "T0", 20, 0.5, sims=4000, schedule=schedule)
    assert odds is not None and abs(odds.playoffs - first["playing"]) < 1e-9


def test_even_teams_share_the_prize_pool_evenly():
    """Every place is a 1-in-16 for even teams, so the expected share is 1/16 of the pool."""
    odds = season.simulate(_even(), MY_TEAM, 2, 0.5, sims=8000)
    for p in (odds.regular_season, odds.runner_up, odds.third):
        assert p == pytest.approx(1 / 16, abs=0.015)
    assert odds.prize == pytest.approx(1 / 16, abs=0.012)
    assert odds.title + odds.runner_up + odds.third <= odds.playoffs


def test_the_prize_adds_up_from_its_places():
    strengths = _even()
    strengths[MY_TEAM] = (220.0, 30.0)
    odds = season.simulate(strengths, MY_TEAM, 10, 0.6, sims=4000)
    shares = season.PRIZE_SHARES
    assert odds.prize == pytest.approx(shares["regular_season"] * odds.regular_season + shares["champion"] * odds.title
                                       + shares["runner_up"] * odds.runner_up + shares["third"] * odds.third, abs=1e-9)
    assert odds.prize > 1 / 16 and odds.prize_leverage > 0


def test_a_locked_first_seed_banks_the_regular_season_prize():
    standings = {t: {"w": 8, "pf": 4000.0} for t in TEAMS}
    standings[MY_TEAM] = {"w": 21, "pf": 4600.0}
    odds = season.simulate(_even(), MY_TEAM, 22, 0.5, standings, sims=2000)
    assert odds.regular_season == 1.0 and odds.prize >= season.PRIZE_SHARES["regular_season"]
    assert odds.prize_leverage == pytest.approx(0.0, abs=0.01)  # nothing left to win in the standings


def test_weekly_scores_come_from_the_standings_differences():
    lw = {"1": {"points_for": {"A": 100.0, "B": 90.0}}, "2": {"points_for": {"A": 210.0, "B": 170.0}},
          "4": {"points_for": {"A": 420.0, "B": 400.0}},  # week 3 skipped: weeks 3-4 only as a sum
          "5": {"points_for": {"A": 500.0, "B": 520.0}}}
    results = {"2": {"final": {"score": [111.0, 80.0]}}}
    assert season.weekly_scores(lw, results, "A") == {1: {"A": 100.0, "B": 90.0}, 2: {"A": 111.0, "B": 80.0},
                                                      5: {"A": 80.0, "B": 120.0}}


def test_all_play_takes_the_schedule_out():
    scores = {1: {"me": 200.0, "x": 100.0, "y": 150.0, "z": 250.0},
              2: {"me": 180.0, "x": 190.0, "y": 120.0, "z": 100.0}}
    results = {"1": {"final": {"score": [200.0, 250.0]}}, "2": {"final": {"score": [180.0, 190.0]}}}  # 0-2
    out = season.all_play(scores, "me", results)
    assert out["share"] == pytest.approx(4 / 6, abs=0.001) and out["expected_wins"] == pytest.approx(4 / 3, abs=0.01)
    assert out["actual_wins"] == 0 and out["luck"] == pytest.approx(-1.33, abs=0.01)
    assert out["table"][0]["team"] == "me" and out["rank"] == 1
    assert season.all_play({}, "me", results) is None


def test_a_win_this_week_raises_my_expected_share_of_the_pool():
    # On the bubble late in the season, a win must be worth part of the pool, never less than a loss
    # (seasons out of the playoffs once read as seed 1, so a loss "won" the regular-season prize).
    bubble = {t: {"w": 10, "pf": 4000.0} for t in TEAMS}
    odds = season.simulate(_even(), MY_TEAM, 21, 0.5, bubble, sims=4000)
    assert odds.prize_leverage > 0.02
    assert odds.regular_season <= odds.playoffs


def test_playoff_points_are_worth_part_of_the_pool_and_nothing_to_the_playoff_odds():
    plain = season.prize_change(_even(), MY_TEAM, 10, 0.5, 0.0, (0.0, 0.0, 0.0), sims=4000)
    assert plain == {"prize": 0.0, "playoffs": 0.0, "title": 0.0}
    po = season.prize_change(_even(), MY_TEAM, 10, 0.5, 0.0, (10.0, 10.0, 10.0), sims=4000)
    assert po["playoffs"] == 0.0 and po["title"] > 0.02 and po["prize"] > 0.01
    reg = season.prize_change(_even(), MY_TEAM, 10, 0.5, 10.0, (0.0, 0.0, 0.0), sims=4000)
    assert reg["playoffs"] > 0.05 and reg["prize"] > 0


def test_the_projected_standings_add_up_and_agree_with_my_odds():
    strengths = {t: (200.0 + 4 * i, 40.0) for i, t in enumerate(TEAMS)}
    standings = {t: {"w": i % 5, "l": 4 - i % 5, "t": 0, "pf": 900.0 + i} for i, t in enumerate(TEAMS)}
    odds = season.simulate(strengths, MY_TEAM, 6, 0.5, standings, sims=4000)
    rows = season.standings_table(strengths, MY_TEAM, 6, 0.5, standings, sims=4000)
    assert len(rows) == len(TEAMS)
    assert sum(r["playoffs"] for r in rows) == pytest.approx(season.PLAYOFF_TEAMS)
    assert sum(r["title"] for r in rows) == pytest.approx(1.0)
    assert sum(r["first"] for r in rows) == pytest.approx(1.0)
    mine = next(r for r in rows if r["team"] == MY_TEAM)
    assert mine["playoffs"] == pytest.approx(odds.playoffs)  # the same seasons
    assert [r["place"] for r in rows] == sorted(r["place"] for r in rows)
    assert all(r["wins_lo"] <= r["wins"] <= r["wins_hi"] and r["wins"] >= r["w"] for r in rows)
    assert season.standings_table(strengths, MY_TEAM, 30, 0.5, standings) is None
