import pytest

from config.league import MY_TEAM, SCHEDULE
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
    assert partial == plain  # incomplete: random pairings as before
    known = season.simulate(strengths, MY_TEAM, 2, 0.5, sims=2000, pairs=pairs)
    assert known != plain and 0.4 < known.playoffs < 0.6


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
