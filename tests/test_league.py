import datetime as dt

import pytest

from bot import ingest
from league import parse, roster, teams, weeks
from league.roster import RosterPlayer
from scripts.seed_league import sections

REGISTRY = [
    {"id": 1, "name": "Nathan MacKinnon", "team": "COL", "position": "C"},
    {"id": 2, "name": "Sebastian Aho", "team": "CAR", "position": "C"},
    {"id": 3, "name": "Sebastian Aho", "team": "NYI", "position": "D"},
    {"id": 4, "name": "Tim Stützle", "team": "OTT", "position": "C"},
    {"id": 5, "name": "Kiefer Sherwood", "team": "SJS", "position": "L"},
    {"id": 6, "name": "J.T. Miller", "team": "NYR", "position": "C"},
]


def test_week_one_is_short_and_week_19_spans_the_february_break():
    assert weeks.week_span(1) == (dt.date(2026, 9, 29), dt.date(2026, 10, 4))
    assert weeks.week_span(2) == (dt.date(2026, 10, 5), dt.date(2026, 10, 11))
    assert weeks.week_span(19) == (dt.date(2027, 2, 1), dt.date(2027, 2, 14))
    assert weeks.week_span(26) == (dt.date(2027, 3, 29), dt.date(2027, 4, 4))
    assert weeks.week_of(dt.date(2026, 10, 4)) == 1
    assert weeks.week_of(dt.date(2027, 2, 10)) == 19
    assert weeks.week_of(dt.date(2027, 4, 5)) is None
    assert weeks.opponent(1) == "Bahelin Boys" and weeks.opponent(24) is None


def test_finds_players_in_yahoo_draft_results_and_browser_copies():
    text = "Nathan MacKinnon (COL - C)\nTim Stutzle (OTT - C,LW)\nKiefer SherwoodPlayer NoteSJ - LW,RW\nJT Miller"
    found = parse.find_players(text, REGISTRY)
    assert [(p.id, p.positions) for p in found.players] == [
        (1, ["C"]), (4, ["C", "LW"]), (5, ["LW", "RW"]), (6, ["C"])]
    assert found.problems == []


def test_same_name_players_are_told_apart_by_yahoo_position_or_team():
    assert [p.id for p in parse.find_players("Sebastian Aho (NYI - D)", REGISTRY).players] == [3]
    assert [p.id for p in parse.find_players("Sebastian Aho (CAR - C)", REGISTRY).players] == [2]
    found = parse.find_players("Sebastian Aho", REGISTRY)
    assert found.players == [] and "which one" in found.problems[0]


def test_draft_file_sections():
    text = "# comment\n[Team A]\nNathan MacKinnon (COL - C)\n\n[Team B]\nJ.T. Miller (NYR - C)\n"
    assert {k: v.strip() for k, v in sections(text).items()} == {
        "Team A": "Nathan MacKinnon (COL - C)", "Team B": "J.T. Miller (NYR - C)"}


def test_a_new_roster_moves_players_between_teams_and_off_the_taken_list():
    data = teams.load(path=teams.Path("does-not-exist.json"))
    teams.set_team(data, "A", [RosterPlayer(1, "X", "COL", ["C"]), RosterPlayer(2, "Y", "CAR", ["C"])],
                   dt.date(2026, 9, 28))
    teams.mark_taken(data, [3])
    teams.set_team(data, "B", [RosterPlayer(2, "Y", "CAR", ["C"]), RosterPlayer(3, "Z", "NYI", ["D"])],
                   dt.date(2026, 10, 5))
    assert [p.id for p in teams.players(data, "A")] == [1]
    assert data["taken"] == []
    assert teams.rostered_ids(data) == {1, 2, 3}
    assert teams.updated(data, "B") == "2026-10-05"


@pytest.mark.parametrize("path", ["data/league/draft_2026.txt"])
def test_draft_file_has_every_team(path):
    from config.league import LEAGUE_TEAMS, MY_TEAM, SCHEDULE

    names = set(sections(open(path, encoding="utf-8").read()))
    assert len(names) == LEAGUE_TEAMS and names == set(SCHEDULE) | {MY_TEAM}


def test_compare_yahoo_reads_a_pasted_projection_row():
    from scripts.compare_yahoo import parse_row

    line = ("Esa LindellPlayer NoteDAL - D\t8:00 pm @ BOS\tW (Sep 30)\t84\t313.24\t503\t163\t18%\t"
            "5.7\t22.9\t31.4\t16.8\t0.9\t0.9\t0\t1.9\t1\t85.7\t0\t36.5\t170")
    row = parse_row(line)
    assert row["gp"] == 84 and row["fpts"] == 313.24
    assert row["per_game"]["blk"] == pytest.approx(170 / 84)
    assert parse_row("Forwards/Defensemen\tOpp\tRoster Status") is None


def test_team_page_slots_come_from_the_row_start_or_the_line_above():
    text = ("Pos\tForwards\tAction\n"
            "C\nNathan MacKinnonPlayer NoteCOL - C\nDTD\n"
            "BN\tTim StutzlePlayer NoteOTT - C,LW\tvs BOS\n"
            "IR+\nKiefer SherwoodPlayer NoteSJ - LW,RW\nIR-LT\n"
            "J.T. Miller")
    found = parse.find_players(text, REGISTRY)
    assert [(p.id, p.slot) for p in found.players] == [(1, "C"), (4, "BN"), (5, "IR+"), (6, None)]
    assert found.tagged == {1, 4, 5}
    assert found.injury == {1: "DTD", 5: "IR-LT"}  # each tag line is the player's above it


def test_pasted_roster_replaces_mine_and_says_what_changed():
    players = [RosterPlayer(1, "Nathan MacKinnon", "COL", ["C"], "C"),
               RosterPlayer(6, "J.T. Miller", "NYR", ["C", "RW"], "BN"),
               RosterPlayer(9, "Gone Guy", "BOS", ["D"], "D")]
    pasted = [RosterPlayer(1, "Nathan MacKinnon", "COL", ["C"], "BN"),
              RosterPlayer(6, "J.T. Miller", "NYR", ["C"], None),  # no tag, no slot: keep both
              RosterPlayer(5, "Kiefer Sherwood", "SJS", ["LW", "RW"], "LW")]
    changes = roster.replace(players, pasted, tagged={1, 5})
    assert [(p.id, p.positions, p.slot) for p in players] == [
        (1, ["C"], "BN"), (6, ["C", "RW"], "BN"), (5, ["LW", "RW"], "LW")]
    assert changes == ["Added: Kiefer Sherwood", "Dropped: Gone Guy", "Slots: Nathan MacKinnon C->BN"]


def test_overfilled_slots_are_cleared_but_ir_kept():
    players = []
    pasted = [RosterPlayer(i, f"P{i}", "BOS", ["C"], "C") for i in range(3)]
    pasted.append(RosterPlayer(9, "Hurt", "BOS", ["D"], "IR"))
    changes = roster.replace(players, pasted, tagged=set())
    assert [p.slot for p in players] == [None, None, None, "IR"]
    assert "Too many players in C" in changes[-1]


SHOWN = [
    {"id": 20, "name": "Mark Scheifele", "team": "WPG", "position": "C"},
    {"id": 21, "name": "Esa Lindell", "team": "DAL", "position": "D"},
    {"id": 22, "name": "Adam Larsson", "team": "SEA", "position": "D"},
    {"id": 23, "name": "Andreas Larsson", "team": "BOS", "position": "D"},
    {"id": 20, "name": "Mark Scheifele", "team": "WPG", "position": "C"},  # current roster + last season
]


def _row(name, team="", positions=(), slot="BN"):
    return {"slot": slot, "name": name, "team": team, "positions": list(positions)}


def test_screenshot_names_match_on_initial_and_last_name():
    found = parse.match_shown_names([_row("M. SCHEIFELE", "WPG", ["C"], "C"), _row("E. LINDELL")], SHOWN)
    assert [(p.id, p.slot, p.positions) for p in found.players] == [(20, "C", ["C"]), (21, "BN", ["D"])]
    assert found.tagged == {20}


def test_screenshot_name_clashes_use_team_then_my_roster():
    assert [p.id for p in parse.match_shown_names([_row("A. LARSSON", "SEA")], SHOWN).players] == [22]
    assert [p.id for p in parse.match_shown_names([_row("A. LARSSON")], SHOWN, prefer={23}).players] == [23]
    found = parse.match_shown_names([_row("A. LARSSON"), _row("Z. NOBODY")], SHOWN)
    assert found.players == [] and len(found.problems) == 2


def test_overlapping_screenshots_count_a_player_once():
    rows = [_row("E. LINDELL", slot="D"), _row("E. LINDELL", slot="D")]
    assert len(parse.match_shown_names(rows, SHOWN).players) == 1


def test_a_row_cut_off_in_one_screenshot_takes_its_slot_from_the_other():
    # 2026-10-05: Celebrini at the bottom of one screenshot (no slot, no tag) and
    # on the bench in the next; the first copy kept his old C slot, three Cs.
    rows = [_row("M. SCHEIFELE", slot=None), _row("M. SCHEIFELE", "WPG", ["C"], "BN")]
    found = parse.match_shown_names(rows, SHOWN)
    assert [(p.id, p.slot, p.positions) for p in found.players] == [(20, "BN", ["C"])] and found.tagged == {20}


def test_the_add_ledger_starts_from_done_taps_and_counts_one_add_once(tmp_path):
    from state import gm_state
    path = tmp_path / "state.json"
    path.write_text('{"decisions": [{"type": "add", "decision": "done", "date": "2026-10-04", '
                    '"at": "2026-10-05T02:00:00+00:00"}, {"type": "add", "decision": "skip", "date": "2026-10-04", '
                    '"at": "2026-10-05T02:00:00+00:00"}]}', encoding="utf-8")
    state = gm_state.load(path)
    assert state["adds"] == [{"id": None, "name": None, "source": "done", "date": "2026-10-04"}]  # 22:00 in New York
    assert gm_state.record_add(state, 5, "A", dt.date(2026, 10, 6), "done")
    assert not gm_state.record_add(state, 5, "A", dt.date(2026, 10, 9), "transactions")  # the same add, learned again
    assert gm_state.record_add(state, 5, "A", dt.date(2026, 10, 20), "done")  # re-added two weeks later
    assert len(state["adds"]) == 3
    # A screenshot of an add from before the ledger, for a player already mine: it names that add.
    assert not gm_state.record_add(state, 7, "B", dt.date(2026, 10, 4), "transactions", already_mine=True)
    assert state["adds"][0] == {"id": 7, "name": "B", "source": "done", "date": "2026-10-04"}
    assert gm_state.record_add(state, 8, "C", dt.date(2026, 10, 4), "transactions", already_mine=True)


def test_shown_names_match_full_names_even_run_together():
    registry = [{"id": 1, "name": "Jack McBain", "team": "UTA", "position": "C"},
                {"id": 2, "name": "JJ Peterka", "team": "UTA", "position": "R"}]
    found = parse.match_shown_names([{"name": "Jack McBain"}, {"name": "JJPeterka"}], registry)
    assert [p.id for p in found.players] == [1, 2] and not found.problems


def test_shown_names_match_a_two_word_last_name_run_together():
    # 2026-10-12: Yahoo's "J. Eriksson Ek" read as "J. ERIKSSONEK"; he went unmatched,
    # off the opponent's saved roster, and the plan offered him as an add.
    registry = [{"id": 1, "name": "Joel Eriksson Ek", "team": "MIN", "position": "C"},
                {"id": 2, "name": "Olle Eriksson Ek", "team": "ANA", "position": "G"},
                {"id": 3, "name": "Brady Tkachuk", "team": "OTT", "position": "L"}]
    found = parse.match_shown_names([_row("J. ERIKSSONEK", "MIN", ["C"], "C"), _row("O. ERIKSSONEK")], registry)
    assert [p.id for p in found.players] == [1, 2] and not found.problems
    found = parse.match_shown_names([_row("J. SONEK"), _row("B. ERIKSSONEK")], registry)
    assert found.players == [] and len(found.problems) == 2


def test_a_last_name_cut_off_matches_on_its_start():
    # 2026-11-25: Yahoo showed "M. SAMUELSS..." (a DTD tag beside it), read "M. SAMUELSS":
    # no player by that name, so the matchup screenshots kept him unseen.
    registry = [{"id": 1, "name": "Mattias Samuelsson", "team": "BUF", "position": "D"},
                {"id": 2, "name": "Joel Eriksson Ek", "team": "MIN", "position": "C"},
                {"id": 3, "name": "Gustav Samuelsson", "team": "TOR", "position": "D"},
                {"id": 4, "name": "Gabriel Samuelsson", "team": "NYR", "position": "D"}]
    found = parse.match_shown_names([_row("M. SAMUELSS", "BUF", ["D"], "D"), _row("J. ERIKSS", "MIN")], registry)
    assert [(p.id, p.slot) for p in found.players] == [(1, "D"), (2, "BN")] and not found.problems


def test_a_stray_letter_after_a_last_name_matches_if_the_team_agrees():
    # 2026-11-29: Lazy Lew's page read "D. TOEWSE" (COL): no player by that name,
    # so Devon Toews fell off their roster.
    registry = [{"id": 1, "name": "Devon Toews", "team": "COL", "position": "D"},
                {"id": 2, "name": "Jonathan Toews", "team": "WPG", "position": "C"}]
    found = parse.match_shown_names([_row("D. TOEWSE", "COL", ["D"], "D")], registry)
    assert [(p.id, p.slot) for p in found.players] == [(1, "D")] and not found.problems
    assert [p.id for p in parse.match_shown_names([_row("D. TOEWSE")], registry, prefer={1}).players] == [1]
    # No team read and not on the team, another team, or a short name: not guessed.
    found = parse.match_shown_names([_row("D. TOEWSE"), _row("D. TOEWSE", "WPG"), _row("J. TOEWSE", "COL")], registry)
    assert found.players == [] and len(found.problems) == 3


def test_an_initial_i_read_as_l_still_matches():
    # 2026-12-07: Transactions read "l. Nabokov" for Ilya Nabokov, so Vanilla Thunder's add was left out.
    registry = [{"id": 1, "name": "Ilya Nabokov", "team": "COL", "position": "G"},
                {"id": 2, "name": "Luke Hughes", "team": "NJD", "position": "D"},
                {"id": 3, "name": "Ilya Hughes", "team": "XXX", "position": "C"}]
    found = parse.match_shown_names([_row("l. Nabokov"), _row("L. NABOKOV")], registry)
    assert [p.id for p in found.players] == [1] and not found.problems
    # The letter read wins when it names someone.
    assert [p.id for p in parse.match_shown_names([_row("L. Hughes")], registry).players] == [2]
    assert [p.id for p in parse.match_shown_names([_row("I. Hughes")], registry).players] == [3]


def test_a_first_name_with_its_i_read_as_l_still_matches():
    # 2026-12-21: the website's Transactions read "llya Nabokov", so Bellova's drop was left out.
    registry = [{"id": 1, "name": "Ilya Nabokov", "team": "COL", "position": "G"},
                {"id": 2, "name": "Luke Hughes", "team": "NJD", "position": "D"}]
    found = parse.match_shown_names([_row("llya Nabokov"), _row("ILYA NABOKOV"), _row("Iuke Hughes")], registry)
    assert [p.id for p in found.players] == [1, 2] and not found.problems
    # Only when the name read names no one, and not for a different last name.
    assert parse.match_shown_names([_row("llya Hughes")], registry).players == []


def test_a_first_name_one_letter_off_still_matches():
    # 2026-12-22: the league chat read "Danil Tarasov" for Daniil, so HC Bulju's drop was left out.
    registry = [{"id": 1, "name": "Daniil Tarasov", "team": "DET", "position": "G"},
                {"id": 2, "name": "Jake Middleton", "team": "CGY", "position": "D"},
                {"id": 3, "name": "Marshall Warren", "team": "NYI", "position": "D"},
                {"id": 4, "name": "Erik Karlsson", "team": "PIT", "position": "D"},
                {"id": 5, "name": "Eric Karlsson", "team": "XXX", "position": "D"}]
    for shown in ("Danil Tarasov", "Daniiil Tarasov", "Daniel Tarasov"):
        assert [p.id for p in parse.match_shown_names([_row(shown, positions=["G"])], registry).players] == [1]
    # Yahoo's own spelling is an alias, not a misread.
    assert [p.id for p in parse.match_shown_names([_row("Jacob Middleton")], registry).players] == [2]
    # The name read wins when it names someone; two who fit, another position or a different name: not guessed.
    assert [p.id for p in parse.match_shown_names([_row("Erik Karlsson")], registry).players] == [4]
    found = parse.match_shown_names([_row("Erix Karlsson"), _row("Danil Tarasov", positions=["LW"]),
                                     _row("Noah Warren", positions=["D"])], registry)
    assert found.players == [] and len(found.problems) == 3


def test_an_initial_without_a_space_after_its_dot_still_matches():
    # 2026-12-20: Transactions read "l.Nabokov" for Ilya Nabokov, so Bellova's add was left out.
    registry = [{"id": 1, "name": "Ilya Nabokov", "team": "COL", "position": "G"},
                {"id": 2, "name": "Mike Matheson", "team": "MTL", "position": "D"},
                {"id": 3, "name": "J.T. Miller", "team": "NYR", "position": "C"}]
    found = parse.match_shown_names([_row("l.Nabokov"), _row("I.NABOKOV"), _row("M.Matheson"),
                                     _row("J.T. Miller")], registry)
    assert [p.id for p in found.players] == [1, 2, 3] and not found.problems


def test_two_initials_without_a_space_after_them_still_match():
    # 2026-12-28: the league chat read "T.J.Hughes", so Viktorios' drop couldn't be placed, and
    # the move, already seen as "T.J. Hughes", counted as a new one.
    registry = [{"id": 1, "name": "T.J. Hughes", "team": "COL", "position": "R"},
                {"id": 2, "name": "Jack Hughes", "team": "NJD", "position": "C"},
                {"id": 3, "name": "J.T. Miller", "team": "NYR", "position": "C"}]
    for shown in ("T.J.Hughes", "T.J. Hughes", "T.J.HUGHES", "TJ Hughes", "T.Hughes"):
        found = parse.match_shown_names([_row(shown), _row("J.T.Miller")], registry)
        assert [p.id for p in found.players] == [1, 3] and not found.problems, shown
    assert ingest._tx_name("T.J.Hughes") == ingest._tx_name("T.J. Hughes") == ingest._tx_name("T. Hughes")


def test_a_shown_injury_tag_goes_with_the_player_matched():
    registry = [{"id": 1, "name": "Mattias Samuelsson", "team": "BUF", "position": "D"},
                {"id": 2, "name": "Kaiden Guhle", "team": "MTL", "position": "D"}]
    rows = [{**_row("M. SAMUELSS", "BUF", ["D"], "D"), "tag": "DTD"}, _row("K. GUHLE", "MTL", ["D"], "D"),
            {**_row("K. GUHLE", "MTL", ["D"], "D"), "tag": "O"}]  # an overlapping screenshot shows his tag
    assert parse.match_shown_names(rows, registry).injury == {1: "DTD", 2: "O"}
    # Too little shown, another team's player, or two who fit: not guessed.
    found = parse.match_shown_names([_row("M. SAM", "BUF"), _row("M. SAMUELSS", "TOR"), _row("G. SAMUELSS")], registry)
    assert found.players == [] and len(found.problems) == 3
    # The team read wrong, but he's on the team the screenshot is of.
    assert [p.id for p in parse.match_shown_names([_row("M. SAMUELSS", "TOR")], registry, prefer={1}).players] == [1]


def test_a_shown_player_without_his_slot_takes_the_one_left_he_fits():
    # 2026-10-13: the screenshots missed Forsberg's LW badge; his saved BN was full,
    # which cleared the whole lineup. LW is the one slot with room that he fits.
    players = [RosterPlayer(1, "Filip Forsberg", "NSH", ["LW"], "BN")]
    pasted = [RosterPlayer(1, "Filip Forsberg", "NSH", ["LW"], None),
              RosterPlayer(2, "Alex Tuch", "WSH", ["LW", "RW"], "LW"),
              RosterPlayer(3, "Jack McBain", "UTA", ["C", "LW"], "BN"),
              RosterPlayer(4, "Shane Pinto", "OTT", ["C"], "BN")]
    changes = roster.replace(players, pasted, tagged={1, 2, 3, 4})
    assert [p.slot for p in players] == ["LW", "LW", "BN", "BN"]
    assert not any("Too many" in c for c in changes)


def test_yahoo_names_that_differ_from_the_nhls_match_the_same_player():
    # Yahoo shows "William Borgen", the NHL "Will Borgen" (Nico, 2026-12-11).
    from bot.ingest import _named_mine
    from bot.messages import find_named
    nhl = [{"id": 8478840, "name": "Will Borgen", "team": "BOS", "position": "D"},
           {"id": 8477939, "name": "William Nylander", "team": "TOR", "position": "R"}]
    assert [p.id for p in parse.match_shown_names([_row("William Borgen", "BOS", ["D"])], nhl).players] == [8478840]
    assert [p.id for p in parse.match_shown_names([_row("W. BORGEN")], nhl).players] == [8478840]
    assert [p.id for p in parse.find_players("BN\tWilliam Borgen BOS - D", nhl).players] == [8478840]
    assert [p.id for p in parse.match_shown_names([_row("William Nylander")], nhl).players] == [8477939]
    assert find_named({8478840: "Will Borgen"}, "William Borgen") == [8478840]
    mine = [RosterPlayer(8478840, "Will Borgen", "BOS", ["D"], None)]
    assert _named_mine("Done William Borgen", mine) == [8478840]
