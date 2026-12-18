"""The IR and IR+ slots: who can go there, and who is coming back.

Moving an injured player out of the active roster frees his spot, so the
next add needs no drop. Yahoo decides eligibility by its own injury tag: the
bot knows it when a screenshot showed it (LineInfo.yahoo_tag), else
DailyFaceoff's status stands in for it (a DFO "ir" is likely Yahoo's IR, "out"
its O, which only IR+ takes), so the advice says to check Yahoo's tag. An IR
player sitting in IR+ slides to an empty IR slot when an O needs IR+. A player in an IR slot who is back in DFO's
lineup needs an active spot again: Yahoo won't allow any move until he has one.
"""
from __future__ import annotations

from dataclasses import dataclass

from clients.dfo_lines import LineInfo
from clients.names import normalize_name
from config.league import IR_SLOT_STATUSES
from league.roster import IR_SLOTS, RosterPlayer, SLOT_CAPACITY, active


@dataclass
class IrMove:
    player: RosterPlayer
    slot: str  # "IR" or "IR+"
    status: str  # Yahoo's likely tag: "IR" or "O"
    slide: RosterPlayer | None = None  # the IR player in IR+ moved to IR first, freeing IR+ (2026-12-18)

    def moving(self) -> str:
        """The IR move in words, for the card of the add it makes room for."""
        first = f"{self.slide.name} from IR+ to IR and " if self.slide else ""
        return f"{first}{self.player.name} to {self.slot}"


def _info(p: RosterPlayer, lines: dict[str, dict[str, LineInfo]]) -> LineInfo | None:
    return lines.get(p.team, {}).get(normalize_name(p.name))


def likely_status(info: LineInfo | None) -> str | None:
    """Yahoo's likely injury tag: the one a screenshot showed, else from DFO's status:
    "IR", "O", or None (no reason to move him; day-to-day players stay active, they
    often play next game)."""
    if info is None:
        return None
    if info.yahoo_tag:
        return {"ir": "IR", "out": "O"}.get(info.yahoo_tag)
    if info.injury == "ir" or (info.injury is None and "ir" in info.groups):  # DFO's status first
        return "IR"
    return "O" if info.injury == "out" else None


def free_slots(players: list[RosterPlayer]) -> list[str]:
    """The empty IR and IR+ slots, IR first."""
    return [s for s in IR_SLOTS for _ in range(SLOT_CAPACITY[s] - sum(p.slot == s for p in players))]


def slot_for(status: str | None, free: list[str]) -> str | None:
    """The free slot a player with Yahoo's likely tag `status` can go to: IR
    first, so IR+ stays free for an "O"."""
    return next((s for s in free if status in IR_SLOT_STATUSES[s]), None) if status else None


def slide_for(players: list[RosterPlayer], lines: dict[str, dict[str, LineInfo]], free: list[str]
              ) -> RosterPlayer | None:
    """The player in IR+ who could move to the empty IR slot (Yahoo tags him IR) and
    so free IR+, when IR is empty and IR+ isn't (Nico, 2026-12-18: Samuelsson, IR, in IR+)."""
    if "IR" not in free or "IR+" in free:
        return None
    return next((p for p in players if p.slot == "IR+" and likely_status(_info(p, lines)) == "IR"), None)


def day_to_day(info: LineInfo | None) -> bool:
    """Day-to-day by Yahoo's tag, else by DFO's status: Yahoo takes him in IR+."""
    if info is None:
        return False
    return info.yahoo_tag == "dtd" if info.yahoo_tag else info.injury == "dtd"


def dtd_options(players: list[RosterPlayer], lines: dict[str, dict[str, LineInfo]]) -> list[IrMove]:
    """Active day-to-day players who could go to IR+ (empty, or freed by an IR player
    sliding to IR) to open a spot for an add (Nico, 2026-12-18: "the bot should always scan
    whether there's an unoptimized situation in the roster", after Rakell, DTD, to IR+ for
    Knies). Not made by themselves as the IR and O moves are: he may play next game, so each
    is weighed as part of an add (matchup.candidate_moves)."""
    free = free_slots(players)
    slide = None if "IR+" in free else slide_for(players, lines, free)
    if "IR+" not in free and not slide:
        return []
    return [IrMove(p, "IR+", "DTD", slide=slide) for p in active(players) if day_to_day(_info(p, lines))]


def moves(players: list[RosterPlayer], lines: dict[str, dict[str, LineInfo]]) -> list[IrMove]:
    """Injured active players who fit an empty IR slot, one per slot. IR goes
    to the IR slot first, so IR+ stays free for an "O"; an "O" with IR+ taken by
    an IR player and IR empty goes there once that player slides to IR."""
    free = free_slots(players)
    injured = [(p, likely_status(_info(p, lines))) for p in active(players)]
    out = []
    for p, status in sorted(((p, s) for p, s in injured if s), key=lambda ps: ps[1] != "IR"):
        slot = slot_for(status, free)
        if slot:
            free.remove(slot)
            out.append(IrMove(p, slot, status))
        elif slid := slide_for(players, lines, free):
            free.remove("IR")
            out.append(IrMove(p, "IR+", status, slide=slid))
    return out


def returning(players: list[RosterPlayer], lines: dict[str, dict[str, LineInfo]]) -> list[RosterPlayer]:
    """Players in an IR slot whom DFO lists in his team's lineup, healthy."""
    back = []
    for p in players:
        info = _info(p, lines)
        if p.slot in IR_SLOTS and info and not info.injury and "ir" not in info.groups and info.groups:
            back.append(p)
    return back


def after(players: list[RosterPlayer], ir_moves: list[IrMove]) -> list[RosterPlayer]:
    """The roster with the IR moves made (copies; the real roster is unchanged)."""
    slot = {m.player.id: m.slot for m in ir_moves} | {m.slide.id: "IR" for m in ir_moves if m.slide}
    return [RosterPlayer(p.id, p.name, p.team, p.positions, slot.get(p.id, p.slot)) for p in players]


def text(ir_moves: list[IrMove], back: list[RosterPlayer], cuts: dict[int, str] | None = None) -> str:
    """The IR lines, or "" when there's nothing to do. `cuts`: player back ->
    the name of the plan's drop for him (bot/weekly.activate_returns)."""
    lines = []
    for m in ir_moves:
        tag = "IR" if m.status == "IR" else "out (Yahoo's O)"
        first = f"move {m.slide.name} from IR+ to IR, then " if m.slide else "move "
        lines.append(f"IR: {first}{m.player.name} to {m.slot} (listed {tag}; check Yahoo's tag). "
                     "It frees a roster spot, so an add needs no drop.")
    for p in back:
        cut = (cuts or {}).get(p.id)
        lines.append(f"IR: {p.name} is back in {p.team}'s lineup. He needs an active spot before Yahoo allows "
                     "any other move" + (".  " if not cut else ": the plan drops him, the cheapest to lose."
                                         if cut == p.name else f": the plan drops {cut}.").rstrip())
    return "\n".join(lines)
