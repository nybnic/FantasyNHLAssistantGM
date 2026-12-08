"""scripts/check_goalie_min.py: the live start odds it replays."""
import datetime as dt

from engine import availability as av
from scripts.check_goalie_min import live_week, report, report_games

MON = dt.date(2025, 11, 3)


def _past(starters: list[int]) -> list[tuple[dt.date, int]]:
    return [(MON - dt.timedelta(days=2 * (len(starters) - i)), g) for i, g in enumerate(starters)]


def test_live_week_matches_availability_and_back_to_back():
    past = _past([1, 1, 2, 1, 1, 2, 1, 1, 1, 2])
    prior = {1: 0.6, 2: 0.4}.get
    days = [MON + dt.timedelta(days=1), MON + dt.timedelta(days=2), MON + dt.timedelta(days=5)]
    team_dates = set(days)
    p = live_week(1, "AAA", MON, days, team_dates, past, prior, {})
    share = av.start_share(1, days[0], None, past, 0.6)
    assert abs(p[0] - share) < 1e-9  # no form records: his blended share
    assert abs(p[1] - av.second_of_back_to_back(av.start_share(1, days[1], None, past, 0.6))) < 1e-9
    assert abs(p[2] - share) < 1e-9


def test_live_week_form_moves_the_next_game():
    past = _past([1, 1, 2, 1, 1, 2, 1, 1, 1, 1])
    prior = {1: 0.6, 2: 0.4}.get
    day = [MON + dt.timedelta(days=1)]
    forms = {1: ("AAA", av.StartForm("L bad", 1, -3.0)), 2: ("AAA", av.StartForm("W", 5, 1.0))}
    pulled = live_week(1, "AAA", MON, day, set(day), past, prior, forms)[0]
    plain = live_week(1, "AAA", MON, day, set(day), past, prior, {})[0]
    assert pulled < plain - 0.1


def test_reports_take_any_number_of_variants(capsys):
    rows = [(4.0, 0.9, 4.2, 0.95, 4.4, 0.97, 5, True), (2.0, 0.3, 2.5, 0.4, 2.8, 0.5, 2, False)]
    report("x", rows, ("a", "b", "c"))
    report_games("x", {"live": [(0.7, True), (0.2, False)]})
    out = capsys.readouterr().out
    assert "Brier c - b" in out and "2 goalie-games" in out
