"""scripts/check_news_return.py: which news counts, which games it scores, and the odds compared."""
import datetime as dt

from scripts import check_news_return as cnr

D0 = dt.date(2026, 11, 1)


def _row(date, injury="ir", news="He is expected to miss about a week.", news_at=D0, pid="1", group="ir",
         slot="ir1", team="COL", name="Test Player"):
    return {"date": date.isoformat(), "team": team, "name": name, "id": pid, "group": group, "slot": slot,
            "injury": injury, "gtd": "0", "news": news, "news_at": news_at.isoformat() if news_at else ""}


def test_only_injured_players_with_a_stated_timeline_count():
    rows = [
        _row(D0),  # a week: out until Nov 8
        _row(D0 + dt.timedelta(days=2)),  # the same news, read again
        _row(D0, pid="2", news="He is day-to-day."),  # no timeline
        _row(D0, pid="3", news="He will miss the rest of the season."),  # the season
        _row(D0, pid="4", injury="dtd"),  # day-to-day status: the news isn't read
        _row(D0, pid=""),  # no NHL id
    ]
    fcs = cnr.forecasts(rows, goalies={1})
    assert len(fcs) == 1
    fc = fcs[0]
    assert (fc.player_id, fc.until, fc.first_seen, fc.last_seen) == (1, dt.date(2026, 11, 8), D0, D0 + dt.timedelta(days=2))
    assert fc.goalie and fc.fresh


def test_news_whose_date_has_passed_is_stale():
    fcs = cnr.forecasts([_row(D0, news_at=D0 - dt.timedelta(days=30))])
    assert fcs[0].until == D0 - dt.timedelta(days=23) and not fcs[0].fresh


def test_score_takes_team_games_after_first_read_through_the_horizon():
    fc = cnr.forecasts([_row(D0), _row(D0 + dt.timedelta(days=3))])[0]
    games = [D0 + dt.timedelta(days=k) for k in (0, 2, 7, 9, 44, 46)]  # Nov 1 (read that day) ... Dec 17
    played = {1: {D0 + dt.timedelta(days=9): False}}
    through = D0 + dt.timedelta(days=60)
    rows = cnr.score([fc], {"COL": games}, played, through)
    # From after the first read to 42 days after the last (Nov 4 + 42 = Dec 16).
    assert [r.date for r in rows] == games[1:5]
    assert [r.played for r in rows] == [False, False, True, False]
    assert [r.days for r in rows] == [-4, 1, 3, 38]  # the stated day (Nov 8) is day 1
    # The live odds (a fresh date): some in the days before it, the 1-2 game curve from it;
    # the previous rule: none before, the 3-5 game curve.
    assert [r.model for r in rows] == [0.13, 0.32, 0.44, 0.67]
    assert [cnr.previous_rule(r) for r in rows] == [0.0, 0.19, 0.29, 0.59]
    # Stops at the last finished night.
    assert len(cnr.score([fc], {"COL": games}, played, D0 + dt.timedelta(days=8))) == 2


def test_buckets_follow_news_back_days():
    assert cnr.bucket_label(cnr.bucket_of(-9)) == "7+ d early"
    assert cnr.bucket_label(cnr.bucket_of(0)) == "0-6 d early"
    assert cnr.bucket_label(cnr.bucket_of(1)) == "day 1-2"
    assert cnr.bucket_label(cnr.bucket_of(13)) == "day 7-13"
    assert cnr.bucket_label(cnr.bucket_of(50)) == "42+ d after"


def test_first_game_back_only_counts_cases_old_enough_to_show_a_late_return():
    early = cnr.forecasts([_row(D0)])[0]  # stated Nov 8
    recent = cnr.forecasts([_row(D0 + dt.timedelta(days=20), pid="2", news_at=D0 + dt.timedelta(days=20))])[0]  # stated Nov 28
    games = [D0 + dt.timedelta(days=k) for k in range(2, 30, 2)]
    played = {1: {D0 + dt.timedelta(days=6): False}}  # back 2 days early
    rows = cnr.score([early, recent], {"COL": games}, played, D0 + dt.timedelta(days=29))
    line = cnr.first_games_back(rows, D0 + dt.timedelta(days=29))[0]
    assert "(1 cases" in line and "6 days before the stated day 100%" in line


def test_rate_and_se_cluster_by_player():
    fc1 = cnr.forecasts([_row(D0)])[0]
    fc2 = cnr.forecasts([_row(D0, pid="2")])[0]
    rows = [cnr.Row(fc1, D0, True, False)] * 4 + [cnr.Row(fc2, D0, False, False)] * 4
    rate, se = cnr.rate_and_se(rows, lambda r: r.played)
    assert rate == 0.5 and abs(se - 0.5 / 2 ** 0.5) < 1e-9  # two clusters, not eight games
