from clients.dfo_lines import LineInfo
from engine import ir
from league.roster import RosterPlayer

LINES = {"BOS": {"long out": LineInfo(groups={"ir"}, injury="ir"), "short out": LineInfo(groups={"f2"}, injury="out"),
                 "doubtful": LineInfo(groups={"f3"}, injury="dtd"), "healed": LineInfo(groups={"d2"})}}


def _p(pid, name, slot):
    return RosterPlayer(pid, name, "BOS", ["C"], slot)


def test_injured_players_fit_the_free_ir_slots_ir_first():
    roster = [_p(1, "Short Out", "C"), _p(2, "Long Out", "BN"), _p(3, "Doubtful", "C"), _p(4, "Fine", "C")]
    assert [(m.player.id, m.slot, m.status) for m in ir.moves(roster, LINES)] == [(2, "IR", "IR"), (1, "IR+", "O")]
    # IR+ taken: an "O" has nowhere to go, an "IR" still fits the IR slot.
    roster.append(_p(5, "Already There", "IR+"))
    assert [(m.player.id, m.slot) for m in ir.moves(roster, LINES)] == [(2, "IR")]


def test_a_healed_player_in_an_ir_slot_needs_a_spot():
    roster = [_p(1, "Healed", "IR+"), _p(2, "Long Out", "IR"), _p(3, "Fine", "C")]
    assert [p.id for p in ir.returning(roster, LINES)] == [1]
    text = ir.text([], ir.returning(roster, LINES), {1: "Fine"})
    assert "Healed is back in BOS's lineup" in text and "the plan drops Fine" in text
    assert ir.text([], ir.returning(roster, LINES)).endswith("any other move.")  # no plan yet: no name


def test_the_plan_assumes_the_ir_moves_without_touching_the_roster():
    roster = [_p(1, "Short Out", "C"), _p(4, "Fine", "C")]
    moves = ir.moves(roster, LINES)
    assert [p.slot for p in ir.after(roster, moves)] == ["IR+", "C"] and roster[0].slot == "C"
    assert "move Short Out to IR+" in ir.text(moves, []) and "an add needs no drop" in ir.text(moves, [])


def test_yahoos_likely_tag_follows_dfos_status():
    assert ir.likely_status(LineInfo(groups={"ir"}, injury="dtd")) is None  # day-to-day: stays active
    assert ir.likely_status(LineInfo(groups={"ir"}, injury="out")) == "O"
    assert ir.likely_status(LineInfo(groups={"ir"})) == "IR"
    assert ir.likely_status(LineInfo(groups={"f1"}, injury="ir")) == "IR"


def test_an_ir_player_in_ir_plus_slides_to_ir_to_free_it_for_an_o():
    """Nico, 2026-12-18: Samuelsson, IR in Yahoo, sat in IR+ with IR empty."""
    lines = {"BOS": {**LINES["BOS"], "parked": LineInfo(groups={"ir"}, injury="out", yahoo_tag="ir")}}
    roster = [_p(1, "Short Out", "C"), _p(5, "Parked", "IR+"), _p(4, "Fine", "C")]
    (m,) = ir.moves(roster, lines)
    assert (m.player.id, m.slot, m.slide.id) == (1, "IR+", 5)
    assert m.moving() == "Parked from IR+ to IR and Short Out to IR+"
    assert [p.slot for p in ir.after(roster, [m])] == ["IR+", "IR", "C"]
    assert "move Parked from IR+ to IR, then Short Out to IR+" in ir.text([m], [])
    # Yahoo tags him O: IR+ is his only slot, nothing moves.
    lines["BOS"]["parked"] = LineInfo(groups={"ir"}, injury="ir", yahoo_tag="out")
    assert ir.moves(roster, lines) == []
    # IR taken: no room to slide.
    lines["BOS"]["parked"] = LineInfo(groups={"ir"}, yahoo_tag="ir")
    assert ir.moves(roster + [_p(6, "Long Out", "IR")], lines) == []


def test_yahoos_tag_decides_the_slot_over_dfos_status():
    assert ir.likely_status(LineInfo(groups={"ir"}, injury="out", yahoo_tag="ir")) == "IR"
    assert ir.likely_status(LineInfo(groups={"ir"}, injury="ir", yahoo_tag="out")) == "O"
    assert ir.likely_status(LineInfo(groups={"ir"}, injury="ir", yahoo_tag="dtd")) is None


def test_the_player_back_can_be_the_one_dropped():
    roster = [_p(1, "Healed", "IR+"), _p(3, "Fine", "C")]
    assert ir.text([], ir.returning(roster, LINES), {1: "Healed"}).endswith(
        "any other move: the plan drops him, the cheapest to lose.")


def test_a_day_to_day_player_can_open_a_spot_in_ir_plus():
    """Nico, 2026-12-18: "the bot should always scan whether there's an unoptimized situation in the
    roster": Rakell, DTD, active, while IR+ could be freed by sliding Samuelsson (IR) to IR."""
    lines = {"BOS": {**LINES, **LINES["BOS"], "dtd": LineInfo(groups={"f2"}, yahoo_tag="dtd"),
                     "parked": LineInfo(groups={"ir"}, injury="out", yahoo_tag="ir")}}
    roster = [_p(1, "Dtd", "C"), _p(4, "Fine", "C")]
    assert [(m.player.id, m.slot, m.slide) for m in ir.dtd_options(roster, lines)] == [(1, "IR+", None)]
    (m,) = ir.dtd_options(roster + [_p(5, "Parked", "IR+")], lines)
    assert m.slide.id == 5 and m.moving() == "Parked from IR+ to IR and Dtd to IR+"
    lines["BOS"]["parked"] = LineInfo(groups={"ir"}, yahoo_tag="out")  # an O holds IR+: no room
    assert ir.dtd_options(roster + [_p(5, "Parked", "IR+")], lines) == []
    assert ir.day_to_day(LineInfo(groups={"f1"}, injury="dtd"))  # DFO's status when Yahoo's isn't known
    assert not ir.day_to_day(LineInfo(groups={"f1"}, injury="dtd", yahoo_tag="out"))  # Yahoo's tag first
