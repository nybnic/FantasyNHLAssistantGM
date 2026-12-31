import datetime as dt

import pytest

from clients.dfo_lines import LineInfo
from engine import availability

TONIGHT = dt.date(2026, 11, 10)


def test_skater_injury_and_lineup_status():
    assert availability.skater(LineInfo(groups={"f1"}), True).prob == availability.HEALTHY_PLAY
    assert availability.skater(LineInfo(groups={"ir"}, injury="dtd"), True).prob == 0.0
    assert availability.skater(LineInfo(groups={"f3"}, injury="dtd"), True).prob == availability.DOUBTFUL_PLAY
    assert availability.skater(None, True).prob == availability.UNLISTED_PLAY
    # No chart for his team (fetch failed): unlisted means nothing.
    assert availability.skater(None, False).prob == availability.HEALTHY_PLAY


def test_dfo_status_decides_not_its_injured_section():
    # Celebrini, Oct 10: in DFO's injured section, "dtd". Out tonight (off the chart), then a day-to-day return.
    listed_dtd = LineInfo(groups={"ir"}, injury="dtd")
    assert availability.skater(listed_dtd, True, days_ahead=3, missed=2).prob == availability.HEALTHY_PLAY
    assert availability.skater(listed_dtd, True, days_ahead=1).prob == availability.DTD_RETURN[0]
    listed_out = LineInfo(groups={"ir"}, injury="out")  # out: the curve for the games he's missed, no IR floor
    assert availability.skater(listed_out, True, days_ahead=2).prob == availability.return_curve(1)[0]
    no_status = LineInfo(groups={"ir"})  # the section alone: IR
    assert availability.skater(no_status, True, days_ahead=2).prob == availability.return_curve(3)[0]
    goalie = LineInfo(groups={"ir"}, injury="dtd")
    assert availability.goalie(1, "A", TONIGHT, goalie, None, [], 0.6).prob == 0.0
    assert availability.goalie(1, "A", TONIGHT, goalie, None, [], 0.6, days_ahead=3).prob > 0.5


def test_goalie_uses_dailyfaceoff_when_it_names_a_starter():
    confirmed = {"goalie_name": "Jake Oettinger", "confirmed": True}
    assert availability.goalie(1, "Jake Oettinger", TONIGHT, None, confirmed, [], 0.7).prob == 0.97
    other = availability.goalie(2, "Casey DeSmith", TONIGHT, None, confirmed, [], 0.3)
    assert other.prob == pytest.approx(0.03)
    assert "Oettinger confirmed" in other.note


def test_goalie_start_share_blends_prior_with_recent_starts():
    starts = [(TONIGHT - dt.timedelta(days=d), 1) for d in range(20, 10, -1)]  # 10 straight starts
    share = availability.goalie(1, "A", TONIGHT, None, None, starts, 0.5).prob
    assert share == pytest.approx((4 * 0.5 + 10) / 14)


def test_back_to_back_flips_the_odds():
    starts = [(TONIGHT - dt.timedelta(days=3), 1), (TONIGHT - dt.timedelta(days=1), 1)]
    started_last_night = availability.goalie(1, "A", TONIGHT, None, None, starts, 0.7)
    backup = availability.goalie(2, "B", TONIGHT, None, None, starts, 0.3)
    assert started_last_night.prob < 0.35
    assert backup.prob > 0.6


def test_a_backup_blown_out_last_game_hands_the_next_start_back():
    # Knight started 7 of 10, then his backup gave up 6: Knight's odds rise, the backup's fall.
    starters = [1, 1, 1, 2, 1, 1, 2, 1, 1, 2]  # every other day, the last two days ago
    starts = [(TONIGHT - dt.timedelta(days=2 * (10 - i)), pid) for i, pid in enumerate(starters)]
    plain_knight = availability.goalie(1, "Knight", TONIGHT, None, None, starts, 0.65)
    plain_backup = availability.goalie(2, "Backup", TONIGHT, None, None, starts, 0.35)
    knight = availability.goalie(1, "Knight", TONIGHT, None, None, starts, 0.65, last_result="L bad")
    backup = availability.goalie(2, "Backup", TONIGHT, None, None, starts, 0.35, last_result="L bad")
    assert backup.prob == pytest.approx(availability.with_odds(plain_backup.prob, 0.32))
    assert backup.prob < plain_backup.prob and "after a blowout loss" in backup.note
    assert knight.prob > plain_knight.prob and "other goalie after a blowout loss" in knight.note
    # A win changes nothing; DailyFaceoff's pick still beats it all.
    assert availability.goalie(2, "Backup", TONIGHT, None, None, starts, 0.35, last_result="W").prob == plain_backup.prob
    assert availability.goalie(2, "Backup", TONIGHT, None, {"goalie_name": "Backup", "confirmed": True}, starts, 0.35,
                               last_result="L bad").prob == availability.CONFIRMED_START


def test_after_a_loss_the_pair_still_sums_to_one_early_in_the_season():
    # Two starts so far, one each (a raw 50%); the backup lost the last one badly.
    starts = [(TONIGHT - dt.timedelta(days=4), 1), (TONIGHT - dt.timedelta(days=2), 2)]
    knight = availability.goalie(1, "Knight", TONIGHT, None, None, starts, 0.62, last_result="L bad").prob
    backup = availability.goalie(2, "Backup", TONIGHT, None, None, starts, 0.38, last_result="L bad").prob
    assert knight + backup == pytest.approx(1.0, abs=0.02)


def test_start_result_reads_a_goalie_game():
    from clients.nhl_stats import GoalieGame

    def start(w, ga):
        return GoalieGame(1, "A", "BOS", "TOR", TONIGHT, 1, True, True, {"w": w, "ga": ga})
    assert availability.start_result(start(1, 5), relieved=False) == "W"
    assert availability.start_result(start(0, 3), relieved=False) == "L"
    assert availability.start_result(start(0, 5), relieved=False) == "L bad"
    assert availability.start_result(start(0, 2), relieved=True) == "L bad"


def test_injured_goalie_never_starts():
    info = LineInfo(groups={"g"}, goalie_depth=1, injury="out")
    assert availability.goalie(1, "A", TONIGHT, info, None, [], 0.7).prob == 0.0


def test_tonights_status_fades_along_the_return_curves():
    out, ir = LineInfo(groups={"f2"}, injury="out"), LineInfo(groups={"ir"}, injury="ir")
    short, long_ = availability.return_curve(1), availability.return_curve(20)
    assert availability.skater(out, True).prob == 0.0
    assert availability.skater(out, True, days_ahead=2).prob == short[0]  # out tonight: a 1-game absence
    assert availability.skater(out, True, days_ahead=10).prob == short[2]
    assert availability.skater(out, True, days_ahead=10, missed=19).prob == long_[2]  # out a month: slower
    # Just placed on IR: at least the 3-5 game curve. Past six weeks the last value holds.
    assert availability.skater(ir, True, days_ahead=10).prob == availability.return_curve(3)[2]
    assert availability.skater(ir, True, days_ahead=90, missed=19).prob == long_[-1]
    assert availability.skater(None, True, days_ahead=4).prob == short[1]  # scratched tonight
    dtd = LineInfo(groups={"f3"}, injury="dtd")
    assert availability.skater(dtd, True, 1).prob == 0.85
    assert availability.skater(dtd, True, 3).prob == availability.HEALTHY_PLAY
    # An injured goalie starts at his usual share once back.
    goalie = availability.goalie(1, "A", TONIGHT, ir, None, [], 0.6, days_ahead=30)
    assert goalie.prob == pytest.approx(availability.return_curve(3)[-1] * 0.6)
    assert availability.goalie(1, "A", TONIGHT, ir, None, [], 0.6).prob == 0.0


def test_return_curves_are_slower_the_longer_the_absence():
    curves = [curve for _, curve in availability.RETURN_CURVES]
    assert all(a > b for earlier, later in zip(curves, curves[1:]) for a, b in zip(earlier, later))
    assert all(list(c) == sorted(c) for c in curves)  # and rise with time


def test_an_injured_starters_starts_go_to_his_healthy_teammates(monkeypatch):
    # Garand (backup, share 0.25) behind Shesterkin (0.70, out on IR), a third goalie at 0.05.
    from clients.dfo_lines import LineInfo
    day = dt.date(2026, 10, 14)
    base = availability.start_share(2, day, None, [], 0.25)
    assert availability.start_share(2, day, None, [], 0.25, absent=0.7, rivals=0.05) == pytest.approx(
        base + 0.7 * base / (base + 0.05))
    assert availability.start_share(2, day, None, [], 0.25, absent=5.0, rivals=0.0) == availability.CONFIRMED_START

    shares = {1: 0.70, 2: 0.25, 3: 0.05}
    mates = [(1, LineInfo(groups={"ir"}, injury="ir"), 20), (2, LineInfo(groups={"g"}), 0), (3, None, 0)]

    def share_of(pid, info):
        return shares[pid]

    monkeypatch.setattr(availability, "ABSENT_TO_TEAMMATES", 0.0)
    assert availability.absences(2, day, 0, mates, [], share_of)[:2] == (0.0, 0.05)  # off: nothing freed
    monkeypatch.setattr(availability, "ABSENT_TO_TEAMMATES", 1.0)
    absent, rivals, back = availability.absences(2, day, 0, mates, [], share_of)
    assert (absent, rivals) == (pytest.approx(0.70), 0.05)  # out tonight: all of his share
    later, _, later_back = availability.absences(2, day, 30, mates, [], share_of)
    curve = availability.return_curve(max(21, availability.IR_MIN_MISSED))
    assert later == pytest.approx(0.70 * (1 - availability.ahead(curve, 30, 0.0)))  # some chance he's back
    assert later < absent
    # 2026-12-31 (Wedgewood behind Blackwood, Colorado's odds summed to 1.25): the starts he makes himself
    # once back come from the healthy ones, and the team's sum to 1.
    assert back == 0.0 and later_back == pytest.approx(0.70 * availability.ahead(curve, 30, 0.0))
    healthy = [availability.start_share(pid, day, None, [], own, later, other, later_back)
               for pid, own, other in ((2, 0.6, 0.5), (3, 0.5, 0.6))]
    assert sum(healthy) + later_back == pytest.approx(1.0) and healthy[0] / healthy[1] == pytest.approx(1.2)


def test_a_news_timeline_beats_the_return_curve():
    out_season = LineInfo(groups={"ir"}, injury="out", out_until=dt.date.max)
    four_weeks = LineInfo(groups={"ir"}, injury="ir", out_until=TONIGHT + dt.timedelta(days=28))
    curve_only = LineInfo(groups={"ir"}, injury="ir")
    assert availability.skater(out_season, True, 40, 2, TONIGHT).prob == 0.0
    assert availability.skater(four_weeks, True, 20, 0, TONIGHT).prob == 0.0
    after = availability.skater(four_weeks, True, 30, 0, TONIGHT).prob
    assert 0 < after == availability.ahead(availability.return_curve(1), 3, 0.0)  # fresh: a 1-2 game absence
    # No timeline, or no date to read it against: the return curve as before.
    assert availability.skater(curve_only, True, 20, 0, TONIGHT).prob == availability.skater(curve_only, True, 20).prob
    assert availability.skater(four_weeks, True, 20).prob == availability.skater(curve_only, True, 20).prob
    # A goalie out for the season starts nothing, however far ahead.
    later = TONIGHT + dt.timedelta(days=40)
    assert availability.goalie(1, "Igor Shesterkin", later, out_season, None, [], 0.7, days_ahead=40).prob == 0.0


def test_a_stated_date_still_ahead_comes_with_odds_of_beating_it():
    # check_news_return, 2026-12-06: players often play in the days before the stated date,
    # and from it come back like a 1-2 game absence.
    week = LineInfo(groups={"ir"}, injury="ir", out_until=TONIGHT + dt.timedelta(days=7))
    odds = [availability.news_back(week, TONIGHT, k) for k in range(0, 10)]
    assert odds[0] == 0.0  # listed out tonight
    assert odds[1:4] == [0.13, 0.13, 0.13]  # 6-4 days before the stated date
    assert odds[4:7] == [0.32, 0.32, 0.32]  # 3-1 days before: never above the stated day's
    assert odds == sorted(odds)  # the odds only rise toward and past the stated date
    assert odds[7:10] == [0.32, 0.32, 0.44]  # the stated day on: the 1-2 game curve
    # Far before it, nothing; out for the season, nothing ever.
    month = LineInfo(groups={"ir"}, injury="ir", out_until=TONIGHT + dt.timedelta(days=30))
    assert availability.news_back(month, TONIGHT, 20) == 0.0
    season = LineInfo(groups={"ir"}, injury="out", out_until=dt.date.max)
    assert availability.news_back(season, TONIGHT, 400) == 0.0


def test_a_stated_date_already_past_keeps_the_slower_curve():
    # Still listed after his date: those players stayed out longer (stale news).
    late = LineInfo(groups={"ir"}, injury="ir", out_until=TONIGHT - dt.timedelta(days=2))
    slow = availability.return_curve(availability.IR_MIN_MISSED)
    assert availability.news_back(late, TONIGHT, 0) == availability.ahead(slow, 3, 0.0)
    assert availability.news_back(late, TONIGHT, 5) == availability.ahead(slow, 8, 0.0)
    # The stated day itself counts as past (the bot reads it during that day).
    today = LineInfo(groups={"ir"}, injury="ir", out_until=TONIGHT)
    assert availability.news_back(today, TONIGHT, 1) == availability.ahead(slow, 2, 0.0)


def test_a_teammate_known_out_frees_more_of_his_starts():
    curve = LineInfo(groups={"ir"}, injury="out")
    season = LineInfo(groups={"ir"}, injury="out", out_until=dt.date.max)

    def share_of(pid, info):
        return 0.7

    by_curve, *_ = availability.absences(2, TONIGHT, 7, [(1, curve, 2)], [], share_of)
    by_news, *_ = availability.absences(2, TONIGHT, 7, [(1, season, 2)], [], share_of)
    assert by_news == pytest.approx(availability.ABSENT_TO_TEAMMATES_KNOWN * 0.7)
    assert by_curve < by_news


def test_each_goalies_own_record_moves_who_starts_and_keeps_the_teams_total():
    pulled = availability.StartForm("L bad", 2, -5.0)  # Kuemper, 2026-10-20: pulled, then his partner started
    lost = availability.StartForm("L", 1, 0.0)
    assert availability.form_odds(None, 1) == 1.0
    assert availability.form_odds(pulled, 1) == pytest.approx(0.63 * 1.042 ** -5)
    assert availability.form_odds(pulled, 31) == 1.0  # past what was fit
    assert availability.form_odds(availability.StartForm("W", 1, 0.0), 1) == 1.0  # the reference
    assert availability.form_odds(availability.StartForm("L", 9, 0.0), 1) == availability.OWN_START_ODDS[0][("L", 3)]
    # Odds of 1 all round leave the share as it was; else the team's total holds.
    assert availability.with_form(0.6, 1.0, [(0.4, 1.0)]) == pytest.approx(0.6)
    k = availability.with_form(0.6, availability.form_odds(pulled, 1), [(0.4, availability.form_odds(lost, 1))])
    f = availability.with_form(0.4, availability.form_odds(lost, 1), [(0.6, availability.form_odds(pulled, 1))])
    assert k + f == pytest.approx(1.0) and k < 0.6
    # Days ahead to team games ahead: 1 only for the next game.
    assert availability.games_ahead(0, True) == 1 and availability.games_ahead(2, False) == 2
    assert availability.games_ahead(30, False) == 14
    out = availability.goalie(1, "K", TONIGHT, None, None, [], 0.6, form=(pulled, 0.5, [(0.4, 1.0)]))
    assert out.prob == pytest.approx(0.3 / 0.7) and "pulled or 5+ goals against in his last start, 2 games ago" in out.note


def test_back_to_back_with_three_goalies_splits_the_night_by_share():
    # Bug fix 2026-12-10: the two-goalie rule handed a third goalie (share 0.1) ~0.78 of a back-to-back's
    # second night, and a team's odds summed to 1.46 on those nights (scripts/replay.py --start-odds live-b2b).
    r = availability.BACK_TO_BACK_REPEAT
    assert availability.second_of_back_to_back(0.6) == pytest.approx(0.36 * r + 0.4 * (1 - 0.4 * r))
    assert availability.second_of_back_to_back(0.6, {2: 0.4}) == availability.second_of_back_to_back(0.6)
    shares = {1: 0.6, 2: 0.3, 3: 0.1}
    odds = {i: availability.second_of_back_to_back(s, {j: m for j, m in shares.items() if j != i})
            for i, s in shares.items()}
    assert sum(odds.values()) == pytest.approx(1.0)
    assert odds[3] < 0.2 < availability.second_of_back_to_back(0.1)
    # 2026-12-31 (Knight after a loss, 0.40 + 0.39): the first night's odds carry into the second. A goalie
    # less likely to start the first is likelier to start the second, and the team still starts one.
    first = {1: 0.4, 2: 0.5, 3: 0.1}
    second = {i: availability.second_of_back_to_back(s, {j: m for j, m in shares.items() if j != i},
                                                     (first[i], {j: f for j, f in first.items() if j != i}))
              for i, s in shares.items()}
    assert sum(second.values()) == pytest.approx(1.0)
    assert second[1] > odds[1] + 0.1 and 0.9 < first[1] + second[1] < 1.05
    same = availability.second_of_back_to_back(0.6, {2: 0.3, 3: 0.1}, (0.6, {2: 0.3, 3: 0.1}))
    assert same == pytest.approx(odds[1])  # everyone's share on the first night: as before
    # The starter known: the night goes to the others by share, not all to a third goalie.
    starts = [(TONIGHT - dt.timedelta(days=3), 2), (TONIGHT - dt.timedelta(days=1), 1)]
    third = availability.goalie(3, "C", TONIGHT, None, None, starts, 0.1, mates={1: 0.6, 2: 0.3}).prob
    backup = availability.goalie(2, "B", TONIGHT, None, None, starts, 0.3, mates={1: 0.6, 3: 0.1}).prob
    starter = availability.goalie(1, "A", TONIGHT, None, None, starts, 0.6, mates={2: 0.3, 3: 0.1}).prob
    s3 = availability.start_share(3, TONIGHT, None, starts, 0.1)  # 0.1 blended with the team's last starts
    starter_scaled = (1 - s3) * 0.6 / 0.9  # the mates' shares fill the 1 - s3 he leaves
    assert third == pytest.approx((1 - starter_scaled * r) * s3 / (1 - starter_scaled))
    assert third < 0.2 < 1 - (1 - s3) * r  # the old rule
    assert third + backup + starter == pytest.approx(1.0, abs=0.05)  # each share blends its own prior
    # Two goalies: as before.
    two = availability.goalie(2, "B", TONIGHT, None, None, starts, 0.3, mates={1: 0.7}).prob
    assert two == pytest.approx(availability.goalie(2, "B", TONIGHT, None, None, starts, 0.3).prob)


def test_a_teams_shares_never_sum_past_one_and_a_stand_in_isnt_a_starter_for_good():
    """2026-12-27, Commesso for Knight: no projection and first on the chart while Knight was ill
    made Commesso a 0.65 starter, and the two shares summed to 1.1 (1.2 with a third goalie)."""
    first, second = LineInfo(groups={"g"}, goalie_depth=1), LineInfo(groups={"g"}, goalie_depth=2)
    assert availability.start_share(3, TONIGHT, first, [], None) == availability.NO_PROJECTION_SHARE
    assert availability.start_share(3, TONIGHT, second, [], None) == availability.NO_PROJECTION_SHARE
    assert availability.start_share(3, TONIGHT, None, [], None) == availability.UNKNOWN_SHARE
    a, b = 0.8, 0.5
    shares = [availability.start_share(1, TONIGHT, None, [], a, rivals=b),
              availability.start_share(2, TONIGHT, None, [], b, rivals=a)]
    assert sum(shares) == pytest.approx(1) and shares[0] / shares[1] == pytest.approx(a / b)
    assert availability.start_share(1, TONIGHT, None, [], 0.5, rivals=0.3) == 0.5  # under 1: as it is
    # The conditional logit keeps the scaled sum too.
    form = availability.StartForm("L", 1, 0.0)
    p = [availability.goalie(pid, "", TONIGHT, None, None, [], own, rivals=other,
                             form=(form, odds, [(other, other_odds)])).prob
         for pid, own, other, odds, other_odds in ((1, a, b, 0.4, 0.9), (2, b, a, 0.9, 0.4))]
    assert sum(p) == pytest.approx(1)


def test_games_missed_ill_dont_cost_a_goalie_his_share():
    days = [TONIGHT - dt.timedelta(days=2 * n) for n in range(12, 0, -1)]
    starts = [(d, 1 if i < 8 else 2) for i, d in enumerate(days)]  # he started 8, then missed 4 ill
    dressed = starts[:8]
    ill = availability.start_share(1, TONIGHT, None, starts, 0.7)
    back = availability.start_share(1, TONIGHT, None, starts, 0.7, own_starts=dressed)
    w = availability.EARLIER_WEIGHT  # his 2 starts before the last 10
    assert ill == pytest.approx((4 * 0.7 + 6 + 2 * w) / (14 + 2 * w)) and back == pytest.approx((4 * 0.7 + 8) / 12)


def test_starts_before_the_last_ten_count_a_little():
    # 2026-12-31, Greaves for Knight: 28 of 38 starts read as a 0.51 goalie, 19 of 39 as a backup.
    day = TONIGHT
    order = [1] * 22 + [2] * 6 + [1] * 5 + [2] * 5
    starts = [(day - dt.timedelta(days=2 * (len(order) - i)), pid) for i, pid in enumerate(order)]
    was = availability.start_share(1, day, None, starts, 0.6, earlier=0.0)
    assert was == pytest.approx((4 * 0.6 + 5) / 14)
    w = availability.EARLIER_WEIGHT
    now = availability.start_share(1, day, None, starts, 0.6)
    assert now == pytest.approx((4 * 0.6 + 5 + 22 * w) / (14 + 28 * w)) and was < now < 27 / 38
    assert availability.start_share(1, day, None, starts[-10:], 0.6) == was  # no earlier games: as before
