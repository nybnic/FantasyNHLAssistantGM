"""Find NHL players in text copied from Yahoo, however it's formatted.

Works on the draft results ("Nathan MacKinnon (COL - C)"), a team page
copied from the browser ("Nathan MacKinnonPlayer NoteCOL - C ...") or a
plain list of names: it looks for every known player's full name in each
line, then reads Yahoo's "TEAM - POS,POS" next to it when there is one, to
tell apart players with the same name (two Sebastian Ahos, two Elias
Petterssons) and to take Yahoo's position eligibility.

On a team page each row starts with the Yahoo slot (C, LW, RW, D, G, BN,
IR, IR+), on the player's line ("BN  Nathan MacKinnon ...") or on a line of
its own just above it; that becomes the player's `slot`.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from clients import nhl_client, nhl_stats
from clients.names import normalize_name, normalize_text
from league.roster import RosterPlayer
from model.context import current_season_id

NHL_TO_YAHOO_POS = {"C": "C", "L": "LW", "R": "RW", "D": "D", "G": "G"}
YAHOO_TO_NHL_TEAM = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL"}
# Browser copies glue it on: "Player NoteSJ - LW,RW".
_TEAM_POS = re.compile(r"(?<![A-Z])([A-Z]{2,3})\s-\s((?:C|LW|RW|D|G)(?:,(?:C|LW|RW|D|G))*)")
_SLOT = r"(BN|IR\+|IR|LW|RW|C|D|G)"
_SLOT_LINE = re.compile(rf"^\s*{_SLOT}\s*$")
_SLOT_LEAD = re.compile(rf"^\s*{_SLOT}\s")
# Yahoo's injury tag on a pasted team page: its own line under the player's ("DTD", "IR-LT").
# Not a bare "IR": that's also the next row's slot line.
_TAG_LINE = re.compile(r"^\s*(DTD|O|IR-LT|IR-NR|SUSP|NA)\s*$")


def registry() -> list[dict]:
    """Every player worth recognizing (id, name, team, NHL position): current
    NHL rosters first, then anyone who played last season."""
    last_season = current_season_id(dt.date.today()) - 10_001
    return nhl_client.current_rosters() + [
        {"id": g.player_id, "name": g.name, "team": g.team, "position": g.position}
        for g in nhl_stats.skater_games(last_season)
    ] + [
        {"id": g.player_id, "name": g.name, "team": g.team, "position": "G"}
        for g in nhl_stats.goalie_games(last_season)
    ]


@dataclass
class Found:
    players: list[RosterPlayer] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # lines that looked like a player but didn't resolve
    tagged: set[int] = field(default_factory=set)  # ids whose positions came from Yahoo's "TEAM - POS"
    injury: dict[int, str] = field(default_factory=dict)  # id -> Yahoo's injury tag shown ("DTD", "O", ...)


def _index(players: list[dict]) -> dict[str, dict[int, dict]]:
    by_name: dict[str, dict[int, dict]] = {}
    for p in players:
        by_name.setdefault(normalize_name(p["name"]), {}).setdefault(p["id"], p)
    return by_name


def find_players(text: str, players: list[dict]) -> Found:
    by_name = _index(players)
    names = sorted(by_name, key=len, reverse=True)
    found = Found()
    seen: set[int] = set()
    slot_above = None
    last_found = None  # the player of the line before: a tag line under it is his
    for line in text.splitlines():
        if (injury := _TAG_LINE.match(line)) and last_found is not None:
            found.injury.setdefault(last_found, injury.group(1))
            last_found = None
            continue
        if _SLOT_LINE.match(line):
            slot_above = _SLOT_LINE.match(line).group(1)
            continue
        norm = " " + normalize_text(re.sub(r"\s", " ", line))  # table copies are tab-separated
        hits = []
        for name in names:
            at = norm.find(" " + name)
            if at >= 0 and not any(a <= at < b for a, b, _ in hits):
                hits.append((at, at + len(name) + 1, name))
        tag = _TEAM_POS.search(line)
        if tag and len(hits) != 1:
            tag = None  # can't tell whose it is
        if not hits and tag:
            found.problems.append(f"{line.strip()[:60]}: no player by that name")
        if not hits:
            if line.strip():
                last_found = None
            continue
        last_found = None
        lead = _SLOT_LEAD.match(line)
        slot, slot_above = (lead.group(1) if lead else slot_above), None
        for _, _, name in sorted(hits):
            candidates = list(by_name[name].values())
            positions: list[str] = []
            if tag:
                team = YAHOO_TO_NHL_TEAM.get(tag.group(1), tag.group(1))
                positions = tag.group(2).split(",")
                if len(candidates) > 1:
                    candidates = [c for c in candidates if _plays(c, positions)] or candidates
                if len(candidates) > 1:
                    candidates = [c for c in candidates if c["team"] == team] or candidates
            if len(candidates) > 1:
                options = ", ".join(f"{c['team']} {c['position']}" for c in candidates)
                found.problems.append(f"{candidates[0]['name']}: which one ({options})? Add Yahoo's \"TEAM - POS\"")
                continue
            c = candidates[0]
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            if positions:
                found.tagged.add(c["id"])
            found.players.append(RosterPlayer(
                id=c["id"], name=c["name"], team=c["team"],
                positions=positions or [NHL_TO_YAHOO_POS[c["position"]]], slot=slot,
            ))
            last_found = c["id"] if len(hits) == 1 else None
            slot = None  # a slot belongs to the first player on its line
    return found


def _ends_run_together(words: list[str], squashed: str) -> bool:
    """Whether the name's last words, spaces dropped, are `squashed`:
    ["joel", "eriksson", "ek"] ends "erikssonek" and "joelerikssonek", not "sonek"."""
    return any("".join(words[i:]) == squashed for i in range(len(words)))


# Yahoo's app cuts a long name off with "..." when a tag (DTD, O) sits beside it:
# "M. SAMUELSS..." (2026-11-25), read without the dots. A name shown this far
# is the start of the player's last name, if his initial and team agree.
CUT_NAME_SHOWN = 4


# OCR can read a stray letter after the name: "D. TOEWSE" for Devon Toews (Lazy Lew's
# team page, 2026-11-29), who then fell off their roster. One letter more than a last
# name matches it only if the initial and the team read agree (or he's on the team already).


# OCR reads a capital I as a lowercase l (and back): "l. NABOKOV" for Ilya Nabokov
# (Transactions, 2026-12-07), whose add was then left out; "llya Nabokov" in full
# (the website, 2026-12-21), whose drop was. The other letter is tried when the one
# read names no one.
OCR_INITIALS = {"l": "i", "i": "l"}

# OCR can drop the space after the initial's dot: "l.Nabokov" for Ilya Nabokov
# (Transactions, 2026-12-20), which then read as one word and named no one.
INITIAL_RUN_ON = re.compile(r"^(\s*[^\W\d_])\.(?=[^\W\d_])")


# OCR can drop, add or misread a letter of a full first name: "Danil Tarasov" for Daniil
# (the league chat, 2026-11-05 and 2026-12-22), whose drop was left out. A first name
# this long, one letter off, matches when the last name and position agree and only he fits.
FIRST_NAME_SHOWN = 4


def _one_letter_off(a: str, b: str) -> bool:
    """Whether one letter dropped, added or changed turns `a` into `b`."""
    if len(a) > len(b):
        a, b = b, a
    same = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), len(a))
    return a != b and (a[same:] == b[same + 1:] or a[same + 1:] == b[same + 1:])


def _plays(player: dict, positions: list[str]) -> bool:
    """Whether Yahoo's positions fit the player's NHL one (any forward's, for a forward)."""
    return (NHL_TO_YAHOO_POS[player["position"]] in positions
            or (player["position"] in "CLR" and bool(set(positions) & {"C", "LW", "RW"})))


def _starts_cut_off(words: list[str], shown: str) -> bool:
    """Whether `shown` is the start of the name's last name (its last words, run
    together): "samuelss" of ["mattias", "samuelsson"], "erikss" of ["joel", "eriksson", "ek"]."""
    return any("".join(words[i:]).startswith(shown) for i in range(1 if len(words) > 1 else 0, len(words)))


def match_shown_names(rows: list[dict], players: list[dict], prefer: set[int] = frozenset()) -> Found:
    """Players from screenshot rows (clients/screenshot.py): {"slot", "name" as
    shown, e.g. "M. SCHEIFELE" or "Jack McBain", "team" or "", "positions" or []}.
    A name matches on first initial and last name (or the full name; a last name cut off at "..."
    on its start, with the team agreeing if read), then team and position narrow it
    down; still ambiguous, the player already on the team (`prefer`) wins."""
    unique = list({p["id"]: p for p in reversed(players)}.values())[::-1]  # first entry per id wins
    found = Found()
    for row in rows:
        shown = normalize_name(row["name"]).split()
        if len(shown) == 1 and INITIAL_RUN_ON.match(row["name"]):  # not "J.T. Miller"
            shown = normalize_name(INITIAL_RUN_ON.sub(r"\1. ", row["name"])).split()
        if not shown:
            continue
        initial = shown[0] if len(shown) > 1 and len(shown[0]) == 1 else None
        last = " ".join(shown[1:] if initial else shown)
        if initial in OCR_INITIALS and not any(
                (" " + normalize_name(p["name"])).endswith(" " + last) and normalize_name(p["name"]).startswith(initial)
                for p in unique):
            initial = OCR_INITIALS[initial]  # "l. Nabokov" for "I. Nabokov"
        candidates = [p for p in unique if (" " + normalize_name(p["name"])).endswith(" " + last)
                      and (initial is None or normalize_name(p["name"]).startswith(initial))]
        if not candidates and initial is None and len(shown) > 1 and shown[0][0] in OCR_INITIALS:
            # The same misread in a full first name: "llya Nabokov" for Ilya (Transactions, 2026-12-21).
            other = " ".join([OCR_INITIALS[shown[0][0]] + shown[0][1:], *shown[1:]])
            candidates = [p for p in unique if (" " + normalize_name(p["name"])).endswith(" " + other)]
        if not candidates:  # a name OCR ran together: "jjpeterka", "j erikssonek" (Joel Eriksson Ek)
            squashed = last.replace(" ", "")
            candidates = [p for p in unique if _ends_run_together(normalize_name(p["name"]).split(), squashed)
                          and (initial is None or normalize_name(p["name"]).startswith(initial))]
        positions = list(row.get("positions") or [])
        team = YAHOO_TO_NHL_TEAM.get(row.get("team") or "", row.get("team") or "")
        if not candidates and initial and len(squashed) >= CUT_NAME_SHOWN:  # cut off at "..."
            candidates = [p for p in unique if _starts_cut_off(normalize_name(p["name"]).split(), squashed)
                          and normalize_name(p["name"]).startswith(initial)
                          and (not team or p["team"] == team or p["id"] in prefer)]
        if not candidates and initial and len(squashed) > CUT_NAME_SHOWN:  # a stray letter read after it
            candidates = [p for p in unique if _ends_run_together(normalize_name(p["name"]).split(), squashed[:-1])
                          and normalize_name(p["name"]).startswith(initial)
                          and ((team and p["team"] == team) or p["id"] in prefer)]
        if not candidates and initial is None and len(shown) > 1 and len(shown[0]) >= FIRST_NAME_SHOWN:
            candidates = [p for p in unique if (names := normalize_name(p["name"]).split())[1:] == shown[1:]
                          and _one_letter_off(shown[0], names[0]) and (not positions or _plays(p, positions))]
        if len(candidates) > 1 and positions:
            candidates = [c for c in candidates if _plays(c, positions)] or candidates
        if len(candidates) > 1 and team:
            candidates = [c for c in candidates if c["team"] == team] or candidates
        if len(candidates) > 1:
            candidates = [c for c in candidates if c["id"] in prefer] or candidates
        if len(candidates) != 1:
            why = "which one?" if candidates else "no player by that name"
            found.problems.append(f"{row['name']} ({team or '?'}): {why}")
            continue
        c = candidates[0]
        if row.get("tag"):
            found.injury.setdefault(c["id"], row["tag"])
        if seen := next((p for p in found.players if p.id == c["id"]), None):
            # The same row in two overlapping screenshots: one cut off at the edge may lack its slot or tag.
            seen.slot = seen.slot or row.get("slot") or None
            if positions and c["id"] not in found.tagged:
                seen.positions = positions
                found.tagged.add(c["id"])
            continue
        if positions:
            found.tagged.add(c["id"])
        found.players.append(RosterPlayer(
            id=c["id"], name=c["name"], team=c["team"],
            positions=positions or [NHL_TO_YAHOO_POS[c["position"]]], slot=row.get("slot") or None,
        ))
    return found
