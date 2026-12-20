import datetime as dt

import pytest

from engine import matchup, trade
from engine.addprice import AddPrice
from league.roster import RosterPlayer
from tests.test_matchup import MON, WED, FakeContext, _game

ME = "Me"
KNIGHT = RosterPlayer(20, "Spencer Knight", "CHI", ["G"], "G")


def _rosters():
    return {
        ME: [KNIGHT, RosterPlayer(1, "Alex Tuch", "BUF", ["LW", "RW"], "LW")],
        "Bulju": [RosterPlayer(11, "Evan Bouchard", "EDM", ["D"]), RosterPlayer(12, "Quinn Hughes", "VAN", ["D"])],
        "Vantaa": [RosterPlayer(13, "Luke Hughes", "NJD", ["D"])],
    }


def test_resolve_matches_last_names_across_rosters():
    give, get, partner = trade.resolve("knight FOR Bouchard", ME, _rosters())
    assert ([p.id for p in give], [p.id for p in get], partner) == ([20], [11], "Bulju")
    give, get, _ = trade.resolve("Knight, Tuch for Quinn Hughes", ME, _rosters())
    assert [p.id for p in give] == [20, 1] and [p.id for p in get] == [12]


@pytest.mark.parametrize("text, problem", [
    ("Knight", "Send /trade"),
    ("Knight for Hughes", "could be"),
    ("Bouchard for Knight", "Not on your roster"),
    ("Knight for Bouchard, Luke Hughes", "different teams"),
    ("Knight for Nobody", "No rostered player"),
])
def test_resolve_explains_what_is_wrong(text, problem):
    assert problem in trade.resolve(text, ME, _rosters())


def _full(team, first_id, goalies):
    """A full roster of 1-point skaters plus `goalies` goalies, all on `team`."""
    skaters = matchup.ACTIVE_SPOTS - goalies
    return ([RosterPlayer(first_id + i, f"S{first_id + i}", team, ["C"], "BN") for i in range(skaters)]
            + [RosterPlayer(first_id + 50 + i, f"G{first_id + i}", team, ["G"], "BN") for i in range(goalies)])


def test_trading_a_goalie_away_below_two_makes_room_for_another():
    mine, theirs = _full("BOS", 100, 2), _full("NYR", 300, 2) + [RosterPlayer(11, "Star", "NYR", ["C"])]
    theirs = [p for p in theirs if p.id != 300]  # keep them at the limit
    pool = [RosterPlayer(900, "Free Goalie", "PHI", ["G"]), RosterPlayer(9, "Free Skater", "PHI", ["C"])]
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "PHI", "BOS")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[-1]], [theirs[-1]], pool, FakeContext(), schedule, {}, {})
    assert [p.id for p in result.me.adds] == [900]
    assert len(result.me.drops) == 1 and not result.me.drops[0].is_goalie


def test_a_hole_the_weekly_plan_would_fill_anyway_is_no_credit_to_the_trade():
    # My roster has an open spot either way; swapping equal players changes nothing.
    mine = _full("BOS", 100, 3)[1:]
    theirs = _full("NYR", 300, 3)
    pool = [RosterPlayer(9, "Free Skater", "PHI", ["C"])]
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "PHI", "BOS")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[0]], [theirs[0]], pool, FakeContext(), schedule, {}, {})
    assert result.me.per_week == pytest.approx(0)
    assert result.win_even == pytest.approx(0.5)
    assert "About even" in trade.text(result)


def test_a_better_player_shows_as_a_gain_for_me_and_a_loss_for_them():
    mine, theirs = _full("BOS", 100, 3), _full("NYR", 300, 3)
    theirs[0] = RosterPlayer(11, "Star", "NYR", ["C"])  # 4 xFP against everyone else's 1
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "BOS", "NYR")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[0]], [theirs[0]], [], FakeContext(), schedule, {}, {})
    assert result.me.per_week > 0 > result.them.per_week
    assert result.win_even > 0.5
    assert trade.text(result).startswith("Worth proposing")


def test_short_counts_starting_slots_a_roster_cant_fill_itself():
    # Three centers can fill C twice but no wing slot: 4 forward slots short, plus D and G.
    roster = [RosterPlayer(i, f"C{i}", "BOS", ["C"]) for i in range(3)] + [
        RosterPlayer(10 + i, f"D{i}", "BOS", ["D"]) for i in range(3)] + [RosterPlayer(20, "G", "BOS", ["G"])]
    assert sorted(trade.short(roster)) == ["D", "F", "F", "F", "F", "G"]
    assert trade.balance(roster) == "3F 3D 1G"
    assert trade.short(_full("BOS", 100, 2)[:0] + [
        RosterPlayer(i, "W", "BOS", ["C", "LW", "RW"]) for i in range(6)] + [
        RosterPlayer(10 + i, "D", "BOS", ["D"]) for i in range(4)] + [
        RosterPlayer(20 + i, "G", "BOS", ["G"]) for i in range(2)]) == []


def test_a_trade_that_leaves_them_short_of_starters_is_flagged():
    mine = _full("BOS", 100, 3)
    theirs = [RosterPlayer(300 + i, f"F{i}", "NYR", ["C", "LW", "RW"]) for i in range(8)] + [
        RosterPlayer(400 + i, f"D{i}", "NYR", ["D"]) for i in range(4)] + [
        RosterPlayer(500 + i, f"G{i}", "NYR", ["G"]) for i in range(2)]
    schedule = {MON: [_game(MON, "BOS", "NYR")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[0]], [theirs[8]], [], FakeContext(), schedule, {}, {})
    assert result.them.short == ["D"]
    assert result.them.balance == ("8F 4D 2G", "9F 3D 2G")
    assert "short of starters (1 D)" in trade.text(result)


def test_screen_keeps_trades_they_would_not_see_as_a_loss():
    mine = [RosterPlayer(1, "My Star", "BOS", ["C"]), RosterPlayer(2, "My Depth", "BOS", ["C"])]
    theirs = {"Them": [RosterPlayer(11, "Their Star", "NYR", ["C"]), RosterPlayer(12, "Their Depth", "NYR", ["C"])]}
    value = {1: 5.0, 2: 3.0, 11: 6.0, 12: 2.0}
    # Their star went in round 1: my round-5 depth for him (a gain for me) doesn't
    # "feel" like enough to them; my own first-rounder does.
    rounds = {"my star": 1, "my depth": 5, "their star": 1, "their depth": 9}
    found = trade.screen(mine, theirs, [], value, rounds)
    assert [([p.id for p in give], get.id) for _, _, give, get in found] == [([1], 11)]
    assert found[0][0] == pytest.approx(1.0)
    assert [([p.id for p in give], get.id) for _, _, give, get in trade.screen(mine, theirs, [], value, {})] == [
        ([2], 11), ([1], 11)]  # without draft data every trade "feels" even


def test_screen_skips_trades_that_leave_them_short_of_starters():
    mine = [RosterPlayer(1, "My C", "BOS", ["C"])]
    their_d = [RosterPlayer(10 + i, f"D{i}", "NYR", ["D"]) for i in range(4)]
    value = {1: 3.0, **{p.id: 6.0 for p in their_d}}
    assert trade.screen(mine, {"Them": their_d}, [], value, {}) == []


def test_suggestions_text_without_any():
    assert "No trade" in trade.suggestions_text([])


def test_balance_counts_the_injured():
    from clients.dfo_lines import LineInfo
    roster = [RosterPlayer(1, "Hurt Guy", "BOS", ["C"]), RosterPlayer(2, "Fine Guy", "BOS", ["D"])]
    lines = {"BOS": {"hurt guy": LineInfo(groups={"ir"}, injury="ir"), "fine guy": LineInfo(groups={"d1"})}}
    assert trade.balance(roster, lines) == "1F 1D 0G (1 hurt)"


def test_a_hot_start_makes_an_undrafted_player_feel_like_an_early_pick():
    from dataclasses import dataclass as _dc

    @_dc
    class _Log:
        date: object
        stats: dict

    ctx = FakeContext()
    ctx.today = WED
    hot, star = RosterPlayer(1, "Hot Rookie", "BOS", ["C"]), RosterPlayer(2, "Cold Star", "NYR", ["C"])
    others = [RosterPlayer(10 + i, f"Depth {i}", "PHI", ["C"]) for i in range(40)]
    ctx.skater_games = {1: [_Log(MON, {"g": 3})] * 20, 2: [_Log(MON, {"sog": 1})] * 20,
                        **{p.id: [_Log(MON, {"sog": 2})] * 20 for p in others}}
    rounds = {"cold star": 1}
    feel = trade.feel_rounds([hot, star, *others], rounds, ctx)
    assert feel[1] == pytest.approx(0.5 * 16 + 0.5 * 1)  # 20 games in: half draft, half his rank (1st)
    assert feel[2] == pytest.approx(0.5 * 1 + 0.5 * 3)  # ranked 42nd: a third-rounder now
    assert trade.perceived([hot], rounds, feel) > trade.perceived([hot], rounds)
    ctx.skater_games = {}
    assert trade.feel_rounds([hot, star], rounds, ctx) == {1: 16, 2: 1}  # no games yet: the draft


def test_a_first_rounder_outweighs_a_fourth_and_a_sixth_but_not_a_second_and_a_third():
    star, mid, late, second, third = (RosterPlayer(i, n, "BOS", ["C"]) for i, n in
                                      enumerate(["Star", "Mid", "Late", "Second", "Third"]))
    rounds = {"star": 1, "mid": 4, "late": 6, "second": 2, "third": 3}
    assert trade.perceived([mid, late], rounds) < trade.perceived([star], rounds)
    assert trade.perceived([second, third], rounds) > trade.perceived([star], rounds)


def test_the_gain_reads_as_a_typical_weeks_win_odds_not_this_weeks():
    mine, theirs = _full("BOS", 100, 3), _full("NYR", 300, 3)
    theirs[0] = RosterPlayer(11, "Star", "NYR", ["C"])
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "BOS", "NYR")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[0]], [theirs[0]], [], FakeContext(), schedule, {}, {})
    result.win_even = 0.57
    for text in (trade.text(result), trade.suggestions_text([result])):
        assert "typical week's win odds +7%" in text and "win 50%" not in text
    assert "next 6 weeks" in trade.suggestions_text([result])


def _two_for_one():
    """Two of my 1-point centers for their 4-point star, with a 3-point center free."""
    mine, theirs = _full("BOS", 100, 3), _full("NYR", 300, 3)
    theirs[0] = RosterPlayer(11, "Star", "NYR", ["C"])
    free = RosterPlayer(9, "Free Skater", "BOS", ["C"])
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "BOS", "NYR")]}
    return mine, theirs, free, schedule


PRICE = AddPrice(lam=0.12, later_weight=0.01, pace=1.0)  # an add must buy 12 points


def test_an_add_costs_its_price_in_points_over_the_weeks_the_plan_counts():
    assert trade.add_cost(AddPrice(lam=0.128, later_weight=0.00672, pace=1.3), 6.0) == pytest.approx(3.17, abs=0.01)
    # From Fri 30 Oct (the check, 2026-10-28): a gain counted ~3.5 weeks as my lowest skater, ~12.4 as a 7th+.
    friday = dt.date(2026, 10, 30)
    assert trade.counted_weeks("skater, lowest", friday) == pytest.approx(3.5, abs=0.05)
    assert trade.counted_weeks("skater, 4th-6th", friday) == pytest.approx(9.6, abs=0.05)
    assert trade.counted_weeks("skater, 7th+", friday) == pytest.approx(12.4, abs=0.05)
    assert trade.counted_weeks("skater, 7th+", dt.date(2027, 3, 29)) < 3  # week 26: its own days only


def test_an_add_the_trade_needs_is_charged_the_add_price():
    # Stamkos, McBain for Eichel read better than Stamkos for Eichel through a free Pospisil add (Nico, 2026-10-28).
    mine, theirs, free, schedule = _two_for_one()
    free_add = trade.evaluate(mine, theirs, "Them", mine[:2], [theirs[0]], [free], FakeContext(), schedule, {}, {})
    charged = trade.evaluate(mine, theirs, "Them", mine[:2], [theirs[0]], [free], FakeContext(), schedule, {}, {},
                             price=PRICE)
    # The 4-point star would be my best skater: his gain counted as a 7th+ one's from Mon 9 Nov.
    assert charged.me.tenure_bin == "skater, 7th+"
    per_week = 12 / trade.counted_weeks("skater, 7th+", MON)
    assert charged.me.adds == [free] and charged.me.add_cost == pytest.approx(per_week)
    assert charged.me.per_week == pytest.approx(free_add.me.per_week - per_week)
    assert charged.win_even < free_add.win_even
    assert f"(1 more add, charged {per_week:.1f} pts/week: the add price over the" in trade.text(charged)
    assert "an add the trade needs is charged the add price" in trade.text(charged)
    assert "charged" not in trade.text(free_add)


def test_a_hole_there_before_the_trade_is_not_charged():
    mine = _full("BOS", 100, 3)[1:]
    theirs = _full("NYR", 300, 3)
    pool = [RosterPlayer(9, "Free Skater", "PHI", ["C"])]
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "PHI", "BOS")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[0]], [theirs[0]], pool, FakeContext(), schedule, {}, {},
                            price=PRICE)
    assert result.me.add_cost == 0 and result.me.per_week == pytest.approx(0)


def test_a_goalie_the_trade_forces_me_to_add_is_charged_and_so_is_their_add():
    mine, theirs = _full("BOS", 100, 2), _full("NYR", 300, 2) + [RosterPlayer(11, "Star", "NYR", ["C"])]
    theirs = [p for p in theirs if p.id != 300]
    pool = [RosterPlayer(900, "Free Goalie", "PHI", ["G"]), RosterPlayer(9, "Free Skater", "PHI", ["C"])]
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "PHI", "BOS")]}
    result = trade.evaluate(mine, theirs, "Them", [mine[-1]], [theirs[-1]], pool, FakeContext(), schedule, {}, {},
                            price=PRICE)
    assert [p.id for p in result.me.adds] == [900] and result.me.tenure_bin.startswith("skater")
    assert result.me.add_cost == pytest.approx(12 / trade.counted_weeks(result.me.tenure_bin, MON))
    # Their 1-for-2 the other way: they're left a spot, filled and charged.
    mine, theirs, free, schedule = _two_for_one()
    result = trade.evaluate(theirs, mine, "Them", [theirs[0]], mine[:2], [free], FakeContext(), schedule, {}, {},
                            price=PRICE)
    assert result.them.adds == [free]
    assert result.them.add_cost == pytest.approx(12 / trade.counted_weeks(result.them.tenure_bin, MON))


def _hot_cold_ctx():
    from dataclasses import dataclass as _dc

    @_dc
    class _Log:
        date: object
        stats: dict

    ctx = FakeContext()
    ctx.today = WED
    ctx.xfp = {1: 3.0, 2: 2.0, 11: 4.0, 12: 1.0}
    # 1 scores 4 a game (projected 3): sell high. 11 scores 2 a game (projected 4): buy low.
    # 12 scores 0.5 a game (projected 1): cold, but below my median: not worth buying.
    ctx.skater_games = {1: [_Log(MON, {"g": 1})] * 20, 2: [_Log(MON, {"sog": 4})] * 20,
                        11: [_Log(MON, {"sog": 4})] * 20, 12: [_Log(MON, {"sog": 1})] * 20}
    return ctx


def test_the_market_lists_my_hot_skaters_and_their_cold_ones():
    ctx = _hot_cold_ctx()
    mine = [RosterPlayer(1, "Hot Mine", "BOS", ["C"], "C"), RosterPlayer(2, "Steady Mine", "BOS", ["C"], "C")]
    others = {"Them": [RosterPlayer(11, "Cold Star", "NYR", ["C"], "C"), RosterPlayer(12, "Cold Depth", "NYR", ["C"], "C")]}
    assert [x.player.id for x in trade.sell_high(mine, ctx, ME)] == [1]
    assert [(x.player.id, x.team) for x in trade.buy_low(others, mine, ctx)] == [(11, "Them")]
    ctx.skater_games = {1: ctx.skater_games[1][:10]}  # 10 games: too few to read a pace from
    assert trade.sell_high(mine, ctx, ME) == []


def test_playoff_games_count_each_players_team_in_the_playoff_weeks():
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "PHI", "BOS")]}
    players = [RosterPlayer(1, "A", "BOS", ["C"]), RosterPlayer(2, "B", "NYR", ["C"]), RosterPlayer(3, "C", "SEA", ["C"])]
    assert trade.playoff_games(players, schedule) == {1: 2, 2: 1, 3: 0}


def test_the_market_is_plain_data_with_trades_and_both_lists():
    ctx = _hot_cold_ctx()
    mine, theirs = _full("BOS", 100, 3), _full("NYR", 300, 3)
    theirs[0] = RosterPlayer(11, "Cold Star", "NYR", ["C"])
    schedule = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "BOS", "NYR")]}
    rounds = {"s": 1}  # every S... (digits dropped) a first-rounder: Cold Star feels like less
    m = trade.market(mine, {"Them": theirs}, [], ctx, schedule, {}, rounds, None, schedule, ME)
    assert m["buy_low"][0]["name"] == "Cold Star" and m["buy_low"][0]["playoff_games"] == 2
    assert m["horizon_weeks"] == trade.HORIZON_DAYS // 7 and m["playoff_games_max"] == 2
    assert m["trades"] and m["trades"][0]["get"][0]["name"] == "Cold Star"
    assert m["trades"][0]["get"][0]["pace"] == pytest.approx(2.0) and m["trades"][0]["me"] > 0
    import json
    json.dumps(m)  # kept in the ledger


def test_a_playoff_swap_trades_a_light_playoff_schedule_for_a_heavy_one_at_equal_value():
    mine, theirs = _full("BOS", 100, 3), _full("NYR", 300, 3)
    regular = {MON: [_game(MON, "BOS", "NYR")], WED: [_game(WED, "BOS", "NYR")]}
    days = [MON + dt.timedelta(days=i) for i in range(1, 6)]
    playoffs = {d: [_game(d, "NYR", "PHI")] for d in days} | {MON: [_game(MON, "BOS", "NYR")]}
    swaps = trade.playoff_swaps(mine, {"Them": theirs}, [], FakeContext(), regular, playoffs, {}, {})
    assert swaps and swaps[0]["get_team"] == "NYR" and swaps[0]["get_games"] - swaps[0]["give_games"] == 5
    assert swaps[0]["me"] == pytest.approx(0) and swaps[0]["me_playoffs"] > 0  # even now, more in the playoffs
    assert trade.playoff_swaps(mine, {"Them": theirs}, [], FakeContext(), regular, regular, {}, {}) == []  # no edge
