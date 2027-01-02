"""League rules for "Not for everyone!" (Yahoo H2H points, 16 teams).

Source of truth for every engine. Values below are the final settings as of
Sep 28 2026; update here if the commissioner changes anything.
"""
from __future__ import annotations

import datetime as dt
from typing import Mapping

TIMEZONE = "Europe/Helsinki"
LEAGUE_ID = 66759
LEAGUE_TEAMS = 16
MY_TEAM = "Nico's Groovy Team"

# Your regular-season opponents, week 1 first (Yahoo: My Team > Schedule).
# Playoff opponents (weeks 24-26) aren't known until then.
SCHEDULE: tuple[str, ...] = (
    "Bahelin Boys", "Retrot Chicken Wings", "Löllöt Höntsääjät", "Jättiläisentie Giants",
    "Viktorios", "HC Bulju", "HAN-NES", "Bottom three", "Bellova", "Lazy Lew", "Pastasauce",
    "Gwp", "Randy", "Vanilla Thunder", "Vantaa", "Bahelin Boys", "Retrot Chicken Wings",
    "Löllöt Höntsääjät", "Jättiläisentie Giants", "Viktorios", "HC Bulju", "HAN-NES", "Bottom three",
)

# Every team's regular-season matchups, week 1 first: a round robin of 15 weeks, then again from
# week 16. Weeks 1, 15 and 16-23 are as Yahoo's Matchups showed them (Nico's screenshots,
# 2027-01-02); weeks 9-14 are derived: the only standard (circle) round robin that fits those
# weeks and SCHEDULE. Checked: it gives all 16 teams' wins over weeks 9-13 exactly.
LEAGUE_ROUNDS: tuple[tuple[tuple[str, str], ...], ...] = (
    (  # week 1 and 16
        (MY_TEAM, "Bahelin Boys"), ("Bellova", "Jättiläisentie Giants"),
        ("Bottom three", "Viktorios"), ("Gwp", "Vanilla Thunder"),
        ("HAN-NES", "HC Bulju"), ("Lazy Lew", "Löllöt Höntsääjät"),
        ("Pastasauce", "Retrot Chicken Wings"), ("Randy", "Vantaa"),
    ),
    (  # week 2 and 17
        (MY_TEAM, "Retrot Chicken Wings"), ("Bahelin Boys", "Randy"),
        ("Bellova", "Viktorios"), ("Bottom three", "HC Bulju"),
        ("Gwp", "HAN-NES"), ("Jättiläisentie Giants", "Lazy Lew"),
        ("Löllöt Höntsääjät", "Pastasauce"), ("Vanilla Thunder", "Vantaa"),
    ),
    (  # week 3 and 18
        (MY_TEAM, "Löllöt Höntsääjät"), ("Bahelin Boys", "Vanilla Thunder"),
        ("Bellova", "HC Bulju"), ("Bottom three", "HAN-NES"),
        ("Gwp", "Vantaa"), ("Jättiläisentie Giants", "Pastasauce"),
        ("Lazy Lew", "Viktorios"), ("Randy", "Retrot Chicken Wings"),
    ),
    (  # week 4 and 19
        (MY_TEAM, "Jättiläisentie Giants"), ("Bahelin Boys", "Vantaa"),
        ("Bellova", "HAN-NES"), ("Bottom three", "Gwp"),
        ("HC Bulju", "Lazy Lew"), ("Löllöt Höntsääjät", "Randy"),
        ("Pastasauce", "Viktorios"), ("Retrot Chicken Wings", "Vanilla Thunder"),
    ),
    (  # week 5 and 20
        (MY_TEAM, "Viktorios"), ("Bahelin Boys", "Gwp"),
        ("Bellova", "Bottom three"), ("HAN-NES", "Lazy Lew"),
        ("HC Bulju", "Pastasauce"), ("Jättiläisentie Giants", "Randy"),
        ("Löllöt Höntsääjät", "Vanilla Thunder"), ("Retrot Chicken Wings", "Vantaa"),
    ),
    (  # week 6 and 21
        (MY_TEAM, "HC Bulju"), ("Bahelin Boys", "Retrot Chicken Wings"),
        ("Bellova", "Gwp"), ("Bottom three", "Lazy Lew"),
        ("HAN-NES", "Pastasauce"), ("Jättiläisentie Giants", "Vanilla Thunder"),
        ("Löllöt Höntsääjät", "Vantaa"), ("Randy", "Viktorios"),
    ),
    (  # week 7 and 22
        (MY_TEAM, "HAN-NES"), ("Bahelin Boys", "Löllöt Höntsääjät"),
        ("Bellova", "Lazy Lew"), ("Bottom three", "Pastasauce"),
        ("Gwp", "Retrot Chicken Wings"), ("HC Bulju", "Randy"),
        ("Jättiläisentie Giants", "Vantaa"), ("Vanilla Thunder", "Viktorios"),
    ),
    (  # week 8 and 23
        (MY_TEAM, "Bottom three"), ("Bahelin Boys", "Jättiläisentie Giants"),
        ("Bellova", "Pastasauce"), ("Gwp", "Lazy Lew"),
        ("HAN-NES", "Randy"), ("HC Bulju", "Vanilla Thunder"),
        ("Löllöt Höntsääjät", "Retrot Chicken Wings"), ("Vantaa", "Viktorios"),
    ),
    (  # week 9
        (MY_TEAM, "Bellova"), ("Bahelin Boys", "Viktorios"),
        ("Bottom three", "Randy"), ("Gwp", "Löllöt Höntsääjät"),
        ("HAN-NES", "Vanilla Thunder"), ("HC Bulju", "Vantaa"),
        ("Jättiläisentie Giants", "Retrot Chicken Wings"), ("Lazy Lew", "Pastasauce"),
    ),
    (  # week 10
        (MY_TEAM, "Lazy Lew"), ("Bahelin Boys", "HC Bulju"),
        ("Bellova", "Randy"), ("Bottom three", "Vanilla Thunder"),
        ("Gwp", "Pastasauce"), ("HAN-NES", "Vantaa"),
        ("Jättiläisentie Giants", "Löllöt Höntsääjät"), ("Retrot Chicken Wings", "Viktorios"),
    ),
    (  # week 11
        (MY_TEAM, "Pastasauce"), ("Bahelin Boys", "HAN-NES"),
        ("Bellova", "Vanilla Thunder"), ("Bottom three", "Vantaa"),
        ("Gwp", "Jättiläisentie Giants"), ("HC Bulju", "Retrot Chicken Wings"),
        ("Lazy Lew", "Randy"), ("Löllöt Höntsääjät", "Viktorios"),
    ),
    (  # week 12
        (MY_TEAM, "Gwp"), ("Bahelin Boys", "Bottom three"),
        ("Bellova", "Vantaa"), ("HAN-NES", "Retrot Chicken Wings"),
        ("HC Bulju", "Löllöt Höntsääjät"), ("Jättiläisentie Giants", "Viktorios"),
        ("Lazy Lew", "Vanilla Thunder"), ("Pastasauce", "Randy"),
    ),
    (  # week 13
        (MY_TEAM, "Randy"), ("Bahelin Boys", "Bellova"),
        ("Bottom three", "Retrot Chicken Wings"), ("Gwp", "Viktorios"),
        ("HAN-NES", "Löllöt Höntsääjät"), ("HC Bulju", "Jättiläisentie Giants"),
        ("Lazy Lew", "Vantaa"), ("Pastasauce", "Vanilla Thunder"),
    ),
    (  # week 14
        (MY_TEAM, "Vanilla Thunder"), ("Bahelin Boys", "Lazy Lew"),
        ("Bellova", "Retrot Chicken Wings"), ("Bottom three", "Löllöt Höntsääjät"),
        ("Gwp", "Randy"), ("HAN-NES", "Jättiläisentie Giants"),
        ("HC Bulju", "Viktorios"), ("Pastasauce", "Vantaa"),
    ),
    (  # week 15
        (MY_TEAM, "Vantaa"), ("Bahelin Boys", "Pastasauce"),
        ("Bellova", "Löllöt Höntsääjät"), ("Bottom three", "Jättiläisentie Giants"),
        ("Gwp", "HC Bulju"), ("HAN-NES", "Viktorios"),
        ("Lazy Lew", "Retrot Chicken Wings"), ("Randy", "Vanilla Thunder"),
    ),
)


def league_pairs(week: int) -> tuple[tuple[str, str], ...]:
    """The eight matchups of a regular-season week."""
    return LEAGUE_ROUNDS[(week - 1) % len(LEAGUE_ROUNDS)]


# Fantasy weeks run Monday-Sunday on NHL (Eastern) dates. Week 1 is short:
# Tue Sep 29 - Sun Oct 4 (confirmed in Yahoo). 26 weeks ending Apr 4 then
# need one two-week week: week 19 = Mon Feb 1 - Sun Feb 14, 2027 (confirmed
# in Yahoo's matchup view, 2026-10-01).
SEASON_START = dt.date(2026, 9, 29)
DOUBLE_WEEK = 19

# Fantasy points per stat. PPG/PPA/SHG/SHA are bonuses on top of the goal or
# assist itself, so a PP goal is worth g + ppg = 4.75.
SKATER_WEIGHTS: dict[str, float] = {
    "g": 4.0,
    "a": 2.75,
    "pm": 0.5,
    "pim": 0.3,
    "ppg": 0.75,
    "ppa": 0.5,
    "shg": 1.75,
    "sha": 1.5,
    "gwg": 2.0,
    "sog": 0.5,
    "fow": 0.1,
    "hit": 0.6,
    "blk": 0.8,
}

GOALIE_WEIGHTS: dict[str, float] = {
    "gs": 1.0,
    "w": 4.0,
    "ga": -1.0,
    "sv": 0.35,
    "so": 5.0,
}

STARTERS: dict[str, int] = {"C": 2, "LW": 2, "RW": 2, "D": 4, "G": 2}
BENCH_SLOTS = 2
# Which Yahoo injury statuses each injury slot accepts.
IR_SLOT_STATUSES: dict[str, set[str]] = {
    "IR": {"IR", "IR-LT", "IR-NR"},
    "IR+": {"IR", "IR-LT", "IR-NR", "DTD", "O"},
}

# "Weekly Deadline: Daily - Today": changes apply the same day and each
# player locks at his own game's start, so late games stay editable.
PER_GAME_LOCK = True

MAX_ADDS_PER_WEEK = 2
MAX_ADDS_PER_SEASON = 36  # "for entire season": playoffs included
# Continual rolling list: dropped (and post-draft) players sit on waivers for
# 1 day; a successful claim sends you to the back of the priority list.
# Free agents off waivers can be added instantly.
WAIVER_DAYS = 1
# Every undrafted player sits on waivers until this date (Yahoo shows "W (Sep 30)").
POST_DRAFT_WAIVERS_CLEAR = dt.date(2026, 9, 30)
INJURED_ADD_DIRECT_TO_IR = True

# "Min goalie appearances per team per week". Missing it zeroes ALL goalie
# points for the week. Relief appearances count, but only while the goalie is
# in an active G slot.
MIN_GOALIE_GAMES_PER_WEEK = 3

REGULAR_SEASON_WEEKS = 23
PLAYOFF_WEEKS = (24, 25, 26)
PLAYOFF_TEAMS = 8  # reseeded each round; a tied playoff week goes to the higher seed
# The prize pool's split (Nico, 2026-10-11, "lyöty lukkoon"): the regular
# season's winner (1st by wins), and the playoffs' top three. Third place
# assumes the semifinal losers play for it in week 26 (Yahoo's 3rd-place game).
PRIZE_SHARES = {"regular_season": 0.25, "champion": 0.45, "runner_up": 0.20, "third": 0.10}
SEASON_END = dt.date(2027, 4, 4)
TRADE_DEADLINE = dt.date(2027, 3, 3)


def fantasy_points(stats: Mapping[str, float], weights: Mapping[str, float]) -> float:
    return sum(w * stats.get(k, 0.0) for k, w in weights.items())
