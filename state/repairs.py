"""One-time repairs of bot-owned state after an incident (docs/operations.md,
Past incidents). Each runs once (state["repairs_done"]) and fixes exactly
what the incident did.
"""
from __future__ import annotations

import datetime as dt
import math
from zoneinfo import ZoneInfo

from clients.names import normalize_name
from config.league import TIMEZONE
from league import positions, teams
from league.roster import RosterPlayer

SCHENN, MURASHOV = 8475170, 8483703
STOLARZ, NIKISHIN, LINDHOLM = 8476932, 8482100, 8477496
ERIKSSON_EK = 8478493
SHERWOOD = 8480748
NABOKOV, DIPIETRO = 8484996, 8480022
SAMUELSSON, RAKELL = 8480807, 8476483
TARASOV, MIDDLETON = 8480193, 8478136
BOESER = 8478444


def apply(state: dict, players: list[RosterPlayer], league: dict) -> None:
    done = state.setdefault("repairs_done", [])
    for name, repair in REPAIRS:
        if name not in done:
            repair(state, players, league)
            done.append(name)


def _totals_view(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-01: a matchup screenshot of the week's Totals view listed Brayden
    # Schenn, dropped that day for Jack McBain, without a slot; he was saved to
    # my roster and counted as an add. Murashov's restoring here was a mistake:
    # Nico had dropped him (next repair).
    state["adds"] = [a for a in state["adds"]
                     if not (a["id"] == SCHENN and a["source"] == "roster" and a["date"] == "2026-10-01")]
    if any(p.id == SCHENN and p.slot is None for p in players) and all(p.id != MURASHOV for p in players):
        players[:] = [p for p in players if p.id != SCHENN] + [
            RosterPlayer(MURASHOV, "Sergei Murashov", "PIT", ["G"], "BN")]


def _murashov_dropped(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-01: Nico dropped Sergei Murashov (told in chat); the repair above
    # had put him back on the roster.
    players[:] = [p for p in players if p.id != MURASHOV]
    state["seen_mine"].pop(str(MURASHOV), None)
    teams.put_on_waivers(league, MURASHOV, dt.date(2026, 10, 1))


def _league_adds_from_log(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-03: other teams' adds were logged only from 2026-10-01 (4 of 13
    # seen), though every Transactions screenshot since Sep 30 was applied.
    # Rebuild the log from transactions_seen, and date the rosters by the
    # newest move seen (when it was sent isn't recorded: a lower bound).
    names = {normalize_name(t).replace(" ", ""): t for t in league["teams"]}
    adds: dict[str, list[str]] = {}
    for key, when in sorted(state["transactions_seen"].items(), key=lambda kv: kv[1]):
        _, kind, team, who = key.split("|")
        if kind not in ("add", "add/drop") or team not in names:
            continue
        nhl_date = (dt.datetime.fromisoformat(when).replace(tzinfo=ZoneInfo(TIMEZONE))
                    .astimezone(ZoneInfo("America/New_York")).date().isoformat())
        adds.setdefault(names[team], []).extend([nhl_date] * (len(who.split(",")) if kind == "add" else 1))
    state["league_adds"] = adds
    if state["transactions_seen"] and not league.get("moves_through"):
        league["moves_through"] = max(state["transactions_seen"].values())


# Nico's League > Standings and All Matchups screenshots of 2026-10-03 10:53
# Helsinki, sent in a development session before the bot could read them:
# week 1's pairings, and each team's score and Yahoo projection then (through
# Oct 2's games).
WEEK_1_BOARD = [
    ("Nico's Groovy Team", 87.40, 175.62, "Bahelin Boys", 114.25, 166.68),
    ("HAN-NES", 96.35, 174.62, "HC Bulju", 114.95, 204.09),
    ("Viktorios", 99.25, 178.96, "Bottom three", 145.15, 215.92),
    ("Gwp", 101.20, 170.36, "Vanilla Thunder", 86.00, 150.76),
    ("Retrot Chicken Wings", 93.80, 174.75, "Pastasauce", 94.55, 176.29),
    ("Lazy Lew", 119.20, 207.19, "Löllöt Höntsääjät", 86.85, 156.30),
    ("Randy", 80.65, 162.98, "Vantaa", 134.85, 206.77),
    ("Bellova", 65.45, 142.92, "Jättiläisentie Giants", 85.15, 139.48),
]


def _week_1_board(state: dict, players: list[RosterPlayer], league: dict) -> None:
    week = state.setdefault("league_weeks", {}).setdefault("1", {"pairs": [], "scores": {}})
    for a, a_score, a_proj, b, b_score, b_proj in WEEK_1_BOARD:
        if sorted((a, b)) not in week["pairs"]:
            week["pairs"].append(sorted((a, b)))
        for team, score, proj in ((a, a_score, a_proj), (b, b_score, b_proj)):
            week["scores"].setdefault(team, {"score": score, "projected": proj, "date": "2026-10-03"})
    if not state.get("standings"):  # everyone 0-0-0 before week 1 ends
        state["standings"] = {"week": 0, "at": "2026-10-03",
                              "teams": {t: {"w": 0, "l": 0, "t": 0, "pf": 0.0}
                                        for row in WEEK_1_BOARD for t in (row[0], row[3])}}


def _week_1_orig_proj(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-03: Nico sent the website's week 1 matchup header in chat: Yahoo's
    # original projection, 188.20 - 165.01 (Live Proj 175.62 - 166.68).
    state.setdefault("results", {}).setdefault("1", {"opponent": "Bahelin Boys"})["yahoo_orig"] = [188.20, 165.01]
    scores = state.setdefault("league_weeks", {}).setdefault("1", {"pairs": [], "scores": {}})["scores"]
    for team, orig, live in (("Nico's Groovy Team", 188.20, 175.62), ("Bahelin Boys", 165.01, 166.68)):
        scores.setdefault(team, {}).update(orig_proj=orig, live_proj=live)


# scripts/retro_forecast.py, run 2026-10-03 (Check workflow): week 1 from the
# drafted rosters as of Sep 29, no injury report or confirmed goalies.
# Team: (expected, sd, P(goalie minimum)).
WEEK_1_RETRO = {
    "Pastasauce": (160.11, 28.14, 0.578), "Vanilla Thunder": (152.44, 27.79, 0.606),
    "Nico's Groovy Team": (160.91, 28.15, 0.928), "Viktorios": (166.93, 28.9, 0.617),
    "HAN-NES": (169.67, 29.16, 0.92), "Gwp": (142.47, 25.87, 0.45), "Löllöt Höntsääjät": (140.31, 25.63, 0.408),
    "Vantaa": (161.63, 27.84, 0.489), "Bottom three": (159.89, 28.39, 0.858), "Lazy Lew": (145.24, 25.06, 0.326),
    "Randy": (167.67, 28.71, 0.589), "HC Bulju": (157.21, 27.9, 0.545), "Bellova": (158.35, 28.22, 0.625),
    "Bahelin Boys": (160.01, 29.08, 0.782), "Jättiläisentie Giants": (162.35, 29.45, 0.708),
    "Retrot Chicken Wings": (174.54, 30.01, 0.728),
}


def _week_1_retro_forecast(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-03: week 1's first plan came mid-week (Thu Oct 1), so our forecast
    # from before its games is rebuilt (Nico asked): marked "retro", so it's
    # never mistaken for one made at the time.
    week = state.setdefault("league_weeks", {}).setdefault("1", {"pairs": [], "scores": {}})
    week["ours"] = {"at": "2026-09-29", "retro": "rebuilt 2026-10-03 by scripts/retro_forecast.py: drafted "
                    "rosters, no injury report or confirmed goalies", "moves_through": "2026-09-28",
                    "teams": {t: {"expected": e, "sd": sd, "so_far": 0.0, "goalie_min": g}
                              for t, (e, sd, g) in WEEK_1_RETRO.items()}}
    (me, me_sd, _), (them, them_sd, _) = WEEK_1_RETRO["Nico's Groovy Team"], WEEK_1_RETRO["Bahelin Boys"]
    win = 0.5 * (1 + math.erf((me - them) / math.sqrt(2 * (me_sd ** 2 + them_sd ** 2))))
    state.setdefault("results", {}).setdefault("1", {"opponent": "Bahelin Boys"})["retro"] = {
        "expected": [me, them], "sd": [me_sd, them_sd], "win": round(win, 4)}


# Nico's lineup in his team screenshots of 2026-10-05 08:25 Helsinki, as the
# fixed reader reads them (Celebrini's slot was in the second screenshot).
LINEUP_OCT_5 = {8480855: "C", 8476460: "C", 8476887: "LW", 8477949: "LW", 8485406: "RW", 8474564: "RW",
                8476457: "D", 8476902: "D", 8480865: "D", 8480145: "D", 8484801: "BN", 8480807: "BN",
                8481519: "G", 8478872: "G"}
MISREAD_MOVES = ["2026-09-30T10:59|add|nicosgroovyteam|elindell,astolarz",
                 "2026-10-01T10:32|add/drop|gwp|astolarz,anikishin",
                 "2026-10-02T10:21|add/drop|lazylew|vpodlkolzin,mwood,elindholm"]


def _stolarz_misread(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-05: in a website Transactions screenshot, three rows took the
    # player of the row below them (its team or date unread): Nico's Lindell
    # add took Gwp's Stolarz add, Gwp's Stolarz drop took Bottom three's
    # Nikishin add, Lazy Lew's add/drop took Gwp's Lindholm add. Stolarz went
    # on my roster as an add, and Nikishin and Lindholm moved teams. Then
    # team screenshots read Celebrini twice, the first without his slot, so
    # every slot was cleared. Nico never had Stolarz.
    players[:] = [p for p in players if p.id != STOLARZ]
    state["adds"] = [a for a in state["adds"] if not (a["id"] == STOLARZ and a["source"] == "transactions")]
    state["seen_mine"].pop(str(STOLARZ), None)
    if {p.id for p in players} == set(LINEUP_OCT_5) and all(p.slot is None for p in players):
        for p in players:
            p.slot = LINEUP_OCT_5[p.id]
    for pid, wrong, right in ((NIKISHIN, "Gwp", "Bottom three"), (LINDHOLM, "Lazy Lew", "Gwp")):
        entry = next((q for q in league["teams"].get(wrong, {}).get("players", []) if q["id"] == pid), None)
        if entry and right in league["teams"]:
            teams.add_player(league, right, RosterPlayer(**{**entry, "slot": None}))
    for team, date, real in (("Gwp", "2026-10-01", 0), ("Lazy Lew", "2026-10-02", 1)):  # adds logged twice
        logged = state["league_adds"].get(team, [])
        if logged.count(date) > real:
            logged.remove(date)
    for key in MISREAD_MOVES:
        state["transactions_seen"].pop(key, None)



# Nico's screenshot of the website's Standings, sent in a development session
# on 2026-10-05 after week 1: team, W, L, T, points for.
WEEK_1_STANDINGS = [
    ("Lazy Lew", 1, 0, 0, 244.50), ("Vantaa", 1, 0, 0, 205.90), ("Bottom three", 1, 0, 0, 198.80),
    ("HC Bulju", 1, 0, 0, 196.45), ("Retrot Chicken Wings", 1, 0, 0, 192.00), ("Bahelin Boys", 1, 0, 0, 189.40),
    ("Gwp", 1, 0, 0, 175.15), ("Jättiläisentie Giants", 1, 0, 0, 153.25), ("Randy", 0, 1, 0, 191.40),
    ("Pastasauce", 0, 1, 0, 187.90), ("Viktorios", 0, 1, 0, 186.50), ("HAN-NES", 0, 1, 0, 182.40),
    ("Nico's Groovy Team", 0, 1, 0, 163.85), ("Löllöt Höntsääjät", 0, 1, 0, 150.05),
    ("Vanilla Thunder", 0, 1, 0, 146.75), ("Bellova", 0, 1, 0, 143.80),
]


def _week_1_standings(state: dict, players: list[RosterPlayer], league: dict) -> None:
    if (state.get("standings") or {}).get("week", 0) < 1:
        state["standings"] = {"week": 1, "at": "2026-10-05",
                              "teams": {t: {"w": w, "l": l, "t": tie, "pf": pf} for t, w, l, tie, pf in WEEK_1_STANDINGS}}
    state.setdefault("results", {}).setdefault("1", {"opponent": "Bahelin Boys"}).setdefault(
        "yahoo_final", {"score": [163.85, 189.40], "at": "2026-10-05T12:00+00:00"})

# Nico's League > Standings screenshot of 2026-10-18 17:25 Helsinki, sent in a
# Claude session (not to the bot): two weeks played. The simulation had run
# from week 1's, so his week-2 loss was missing from the playoff odds (89%).
WEEK_2_STANDINGS = [
    ("Lazy Lew", 2, 0, 0, 488.20), ("Retrot Chicken Wings", 2, 0, 0, 444.10), ("Bahelin Boys", 2, 0, 0, 439.95),
    ("HC Bulju", 2, 0, 0, 436.35), ("Pastasauce", 1, 1, 0, 430.70), ("Bottom three", 1, 1, 0, 425.60),
    ("HAN-NES", 1, 1, 0, 405.50), ("Vantaa", 1, 1, 0, 392.75), ("Jättiläisentie Giants", 1, 1, 0, 390.55),
    ("Bellova", 1, 1, 0, 357.20), ("Vanilla Thunder", 1, 1, 0, 341.55), ("Gwp", 1, 1, 0, 310.15),
    ("Randy", 0, 2, 0, 438.35), ("Löllöt Höntsääjät", 0, 2, 0, 373.35), ("Nico's Groovy Team", 0, 2, 0, 369.35),
    ("Viktorios", 0, 2, 0, 364.35),
]


def _week_2_standings(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # Left alone if a newer screenshot has reached the bot since.
    if (state.get("standings") or {}).get("week", 0) < 2:
        state["standings"] = {"week": 2, "at": "2026-10-18",
                              "teams": {t: {"w": w, "l": l, "t": tie, "pf": pf} for t, w, l, tie, pf in WEEK_2_STANDINGS}}
    # Week 2's final, Yahoo's: points for minus week 1's (163.85, 192.00).
    state.setdefault("results", {}).setdefault("2", {"opponent": "Retrot Chicken Wings"}).setdefault(
        "yahoo_final", {"score": [205.50, 252.10], "at": "2026-10-18T14:25+00:00"})


def _eriksson_ek_unread(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-12: Löllöt Höntsääjät's team screenshots read "J. ERIKSSONEK" (Joel
    # Eriksson Ek, their C), which matched no one; the roster was saved without
    # him: first the plan offered him as an add, then (marked taken by Nico) their
    # projection went without him. Left alone if a later screenshot or
    # transaction has put him on a team's roster.
    team = "Löllöt Höntsääjät"
    if team in league["teams"] and all(p["id"] != ERIKSSON_EK for e in league["teams"].values() for p in e["players"]):
        teams.add_player(league, team, RosterPlayer(ERIKSSON_EK, "Joel Eriksson Ek", "MIN", ["C"], None))


# Nico's Team tab screenshots of 2026-10-13 19:42 Helsinki: player id -> slot.
LINEUP_OCT_13 = {8484801: "C", 8476460: "C", 8477949: "LW", 8476887: "LW", 8485406: "RW", 8474564: "RW",
                 8480807: "D", 8476457: "D", 8480865: "D", 8480145: "D", 8481519: "G", 8478872: "G",
                 8480855: "BN", 8481596: "BN"}


def _forsberg_slot_unread(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-13: the screenshots read no slot for Forsberg (his old BN was
    # full) and a "C • SJ" line as a player, so every slot was cleared.
    # Left alone if the roster has changed since.
    if {p.id for p in players} == set(LINEUP_OCT_13) and all(p.slot is None for p in players):
        for p in players:
            p.slot = LINEUP_OCT_13[p.id]


def _score_after_last_puck(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-15: matchup screenshots sent 06:52 Helsinki (23:52 New York), every
    # game of both rosters over (Final or No Game on all 28 rows), were dated
    # Wednesday after its first puck, so the score was dropped (through None) and
    # the reply gave box scores through Tuesday: "91-98, win 39%" against Yahoo's
    # 120.05-103.80. The score covers every day before Thursday 15 Oct.
    live = state.get("live_score") or {}
    if live.get("at") == "2026-10-15T03:53:14+00:00" and live.get("through") is None:
        live["through"] = "2026-10-15"


def _no_game_unread(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-17: matchup screenshots sent 06:47 Helsinki, every row Final or No
    # Game, but three "No Game"s went unread (clients/screenshot.py measured them
    # from the other side's taller name box), so the score was dropped (through
    # None) and the reply gave box scores missing Friday: "192-170, win 87%"
    # against Yahoo's 203.15-196.85. The score covers every day before Saturday 17 Oct.
    live = state.get("live_score") or {}
    if live.get("at") == "2026-10-17T03:47:39+00:00" and live.get("through") is None:
        live["through"] = "2026-10-17"


# The scoreboard (engine/scorecard.week_value) plays the drafted roster against
# the real one, day by day. The draft (Yahoo, Sep 28: state/roster.json's seed,
# 1e9e0d5) and my active roster each day since, from the day_rosters snapshots
# in git history (Oct 1 on) and the seed roster with Samuelsson on IR+ (a669458)
# for Sep 29-30.
DRAFT_ROSTER = [
    (8484801, "Macklin Celebrini", "SJS", ["C"]), (8476460, "Mark Scheifele", "WPG", ["C"]),
    (8476887, "Filip Forsberg", "NSH", ["LW"]), (8477949, "Alex Tuch", "WSH", ["LW", "RW"]),
    (8485406, "Porter Martone", "PHI", ["RW"]), (8474564, "Steven Stamkos", "NSH", ["C", "RW"]),
    (8480865, "Noah Dobson", "MTL", ["D"]), (8480807, "Mattias Samuelsson", "BUF", ["D"]),
    (8480145, "Neal Pionk", "WPG", ["D"]), (8476457, "Adam Larsson", "SEA", ["D"]),
    (SCHENN, "Brayden Schenn", "NYI", ["C", "LW"]), (8478872, "Karel Vejmelka", "UTA", ["G"]),
    (8481519, "Spencer Knight", "CHI", ["G"]), (MURASHOV, "Sergei Murashov", "PIT", ["G"]),
]
CELEBRINI, SAMUELSSON, MARTONE = 8484801, 8480807, 8485406
LINDELL, MCBAIN, PINTO, LANDESKOG, MERILAINEN = 8476902, 8480855, 8481596, 8476455, 8482447
SINCE_DRAFT = [  # (first NHL date, out, in) of my active roster
    ("2026-10-01", [SCHENN, MURASHOV], [SAMUELSSON, LINDELL, MCBAIN]),  # Samuelsson back from IR+
    ("2026-10-07", [CELEBRINI], [PINTO]),  # Celebrini to IR
    ("2026-10-12", [LINDELL], [CELEBRINI]),
    ("2026-10-16", [MARTONE], [LANDESKOG]),
    ("2026-10-20", [PINTO], [MERILAINEN]),
]
SINCE_DRAFT_PLAYERS = {LINDELL: ("Esa Lindell", "DAL", ["D"]), MCBAIN: ("Jack McBain", "UTA", ["C", "LW"]),
                       PINTO: ("Shane Pinto", "OTT", ["C"]), LANDESKOG: ("Gabriel Landeskog", "COL", ["LW", "RW"]),
                       MERILAINEN: ("Leevi Meriläinen", "VAN", ["G"])}


def _since_draft_days(last: dt.date) -> dict[str, list[int]]:
    roster = {p[0] for p in DRAFT_ROSTER} - {SAMUELSSON}  # on IR+ from the start
    changes = {d: (out, into) for d, out, into in SINCE_DRAFT}
    days, d = {}, dt.date(2026, 9, 29)
    while d <= last:
        if d.isoformat() in changes:
            out, into = changes[d.isoformat()]
            roster = (roster - set(out)) | set(into)
        days[d.isoformat()] = sorted(roster)
        d += dt.timedelta(days=1)
    return days


def _scoreboard_since_draft(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-21: the scoreboard needs the drafted roster and every day's roster;
    # day_rosters keeps 14 days. Days the bot has recorded itself stay as they are.
    state["draft_roster"] = [{"id": i, "name": n, "team": t, "positions": pos} for i, n, t, pos in DRAFT_ROSTER]
    for i, n, t, pos in DRAFT_ROSTER:
        state.setdefault("my_players", {}).setdefault(str(i), {"name": n, "team": t, "positions": pos})
    for i, (n, t, pos) in SINCE_DRAFT_PLAYERS.items():
        state["my_players"].setdefault(str(i), {"name": n, "team": t, "positions": pos})
    for day, ids in _since_draft_days(dt.date(2026, 10, 20)).items():
        state.setdefault("my_days", {}).setdefault(day, ids)


def _points_for_by_week(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-21: standings keep only the latest week; each week's points for
    # (cumulative) now go to league_weeks too, so every team's week can be checked
    # against our forecast (scripts/check_forecasts.py). Weeks 1-2 from the
    # repairs above, the latest from the saved standings.
    weeks_ = {1: {t: pf for t, *_, pf in WEEK_1_STANDINGS}, 2: {t: pf for t, *_, pf in WEEK_2_STANDINGS}}
    latest = state.get("standings") or {}
    if latest.get("week"):
        weeks_[latest["week"]] = {t: v["pf"] for t, v in latest["teams"].items()}
    for week, pf in weeks_.items():
        state.setdefault("league_weeks", {}).setdefault(str(week), {"pairs": [], "scores": {}}).setdefault(
            "points_for", pf)


# The plan's last forecast of each move I made since the Board kept them (Oct 9),
# from state/board.json in git history: the latest Board on or before the move's
# day that had it in the plan. Pinto (Oct 7) and McBain (Oct 1) predate it.
MOVE_FORECASTS = {
    f"{LANDESKOG}:{MARTONE}": {"date": "2026-10-14", "at": "2026-10-15T03:53+00:00", "value": 0.1062,
                               "now_wins": 0.0476, "ahead_wins": [0.065, -0.0375], "week_pts": 4.01,
                               "ahead_week_pts": [7.61, -4.57], "later_wins": 0.0312, "price": 0.0851},
    f"{MERILAINEN}:{PINTO}": {"date": "2026-10-20", "at": "2026-10-20T17:31+00:00", "value": 0.4495,
                              "now_wins": 0.1321, "ahead_wins": [-0.035, 0.0179], "week_pts": 14.05,
                              "ahead_week_pts": [-4.16, 2.21], "later_wins": 0.3346, "price": 0.1241},
}


def _move_forecasts(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-21: each move is now checked against the plan's forecast of it;
    # the forecasts are logged from now on, these two from git history.
    for key, f in MOVE_FORECASTS.items():
        state.setdefault("move_forecasts", {}).setdefault(key, f)


# Nico's two screenshots of HC Bulju's team page (Yahoo app), sent in a development
# session on 2026-10-22 (14:40) and read with clients/screenshot.py: id, name, NHL
# team and positions as Yahoo showed them. Thomas Chabot was in IR+ ("O").
HC_BULJU_OCT_22 = [
    (8483445, "Cutter Gauthier", "ANA", ["C", "LW", "RW"]), (8475158, "Ryan O'Reilly", "NSH", ["C"]),
    (8486067, "Gavin McKenna", "TOR", ["LW"]), (8480893, "Kirill Marchenko", "TOR", ["LW", "RW"]),
    (8476389, "Vincent Trocheck", "UTA", ["C", "RW"]), (8477960, "Adrian Kempe", "LAK", ["RW"]),
    (8478460, "Zach Werenski", "CBJ", ["D"]), (8480803, "Evan Bouchard", "EDM", ["D"]),
    (8479410, "Mikhail Sergachev", "UTA", ["D"]), (8476958, "Jaccob Slavin", "CAR", ["D"]),
    (8479542, "Brandon Hagel", "TBL", ["LW", "RW"]), (8485406, "Porter Martone", "PHI", ["RW"]),
    (8478469, "Thomas Chabot", "OTT", ["D"]), (8478435, "Dan Vladar", "PHI", ["G"]),
    (8474596, "Jake Allen", "NJD", ["G"]),
]


def _hc_bulju_team_page(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-22: HC Bulju's page as bot/ingest.save_team would have saved it: the same 15
    # players the transactions had left them with, now dated, with Yahoo's positions learned
    # (Marchenko LW/RW, Trocheck C/RW; both had one) and Marchenko's team (TOR, not CBJ).
    # Slots stay unset, as for every other team: Chabot's IR+ is read from DFO's status.
    roster = [RosterPlayer(pid, name, team, pos, None) for pid, name, team, pos in HC_BULJU_OCT_22]
    teams.set_team(league, "HC Bulju", roster, dt.date(2026, 10, 22))
    known = positions.load()
    if positions.learn(known, {p.id: p.positions for p in roster}):
        positions.save(known)


# Week 4's first plan (2026-10-19 05:26 UTC) as state/board.json had it (git ad3cbf8): each
# night's projection, mine and the Giants', before record_plan kept them.
WEEK_4_FIRST_BY_DAY = [
    {"2026-10-19": 21.31, "2026-10-20": 37.99, "2026-10-21": 9.83, "2026-10-22": 45.44, "2026-10-23": 13.73,
     "2026-10-24": 50.26, "2026-10-25": 37.08},
    {"2026-10-19": 14.85, "2026-10-20": 52.03, "2026-10-21": 8.49, "2026-10-22": 37.85, "2026-10-23": 16.93,
     "2026-10-24": 49.52, "2026-10-25": 16.61},
]


def _week_4_forecast_by_day(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-23 (Nico): the dashboard's race draws the week's first forecast through the days
    # already played; week 4's was logged before record_plan kept each night's projection.
    from engine import matchup  # the final score as the odds read it (the race's line ends there)
    first = state.get("results", {}).get("4", {}).get("first")
    if not first or first["at"] != "2026-10-19T05:26+00:00" or "by_day" in first:
        return
    me, them = (matchup.TeamWeek("", s, e, 0, 0, 0, 0, 1.0) for s, e in zip(first["so_far"], first["expected"]))
    first["by_day"] = WEEK_4_FIRST_BY_DAY
    first["final"] = [round(x, 2) for x in matchup.final_scores(me, them)]


def _yahoo_finals(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-26 (Nico: "it says that I lost last week even if I actually won"): Monday's result
    # was scored from box scores though Yahoo's final (a past week's matchup screenshot, 04:49
    # UTC) was saved: week 4 read 221.45 - 222.65, Yahoo's 221.60 - 209.65 (the opponent's
    # lineup guessed 13 pts high). Every week with Yahoo's final takes it, the scoreboard its margin.
    from bot.ingest import official_final
    for entry in state.get("results", {}).values():
        if entry.get("yahoo_final"):
            official_final(entry)


COOLEY = 8483431


def _cooley_positions(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-28 (Nico: "Cooley is C,LW"): Yahoo has never shown Logan Cooley to the bot, so he
    # took his NHL position, C only, and read as Bottom three's third pure center when weighing
    # trades for him. Yahoo's C/LW, learned as a screenshot would, and on their roster.
    known = positions.load()
    if positions.learn(known, {COOLEY: ["C", "LW"]}):
        positions.save(known)
    for p in league.get("teams", {}).get("Bottom three", {}).get("players", []):
        if p["id"] == COOLEY:
            p["positions"] = ["C", "LW"]


# Nico's two screenshots of Randy's team page (Yahoo app), sent in a development session on
# 2026-10-30 (09:58): id, name, NHL team and positions as Yahoo showed them. Joonas
# Korpisalo was in IR+ ("IR"); Bobby McMann, on Randy's roster since the draft, was gone.
RANDY_OCT_30 = [
    (8478402, "Connor McDavid", "EDM", ["C"]), (8475754, "Brock Nelson", "COL", ["C"]),
    (8482116, "Tim Stützle", "OTT", ["C", "LW"]), (8477478, "William Carrier", "CAR", ["LW"]),
    (8482155, "Alex Laferriere", "LAK", ["C", "LW", "RW"]), (8483609, "Adam Klapka", "CGY", ["RW"]),
    (8476885, "Jacob Trouba", "SJS", ["D"]), (8477986, "Brandon Montour", "SEA", ["D"]),
    (8483521, "Noah Warren", "ANA", ["D"]), (8478136, "Jake Middleton", "CGY", ["D"]),
    (8476880, "Tom Wilson", "WSH", ["RW"]), (8476468, "J.T. Miller", "NYR", ["C", "LW", "RW"]),
    (8476883, "Andrei Vasilevskiy", "TBL", ["G"]), (8482137, "Yaroslav Askarov", "SJS", ["G"]),
    (8476914, "Joonas Korpisalo", "NYR", ["G"]),
]


def _randy_team_page(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-30: Randy's page as bot/ingest.save_team would have saved it (McMann off, Warren
    # on, unseen in the transactions), with Yahoo's positions learned. Slots stay unset, as for
    # every other team: Korpisalo's IR+ is read from DFO's status.
    roster = [RosterPlayer(pid, name, team, pos, None) for pid, name, team, pos in RANDY_OCT_30]
    teams.set_team(league, "Randy", roster, dt.date(2026, 10, 30))
    known = positions.load()
    if positions.learn(known, {p.id: p.positions for p in roster}):
        positions.save(known)


CROSBY = 8471675


def _crosby_to_bellova(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-10-31 (Nico: "Crosby is not FA, he is owned by Bellova"): Viktorios's team page
    # (2026-10-28) showed Matthew Tkachuk, Bellova's, and not Sidney Crosby, a trade the
    # transactions never showed. Tkachuk moved off Bellova; Crosby went to the free agents.
    if CROSBY not in teams.rostered_ids(league):
        teams.add_player(league, "Bellova", RosterPlayer(CROSBY, "Sidney Crosby", "PIT", ["C"], None))


# Nico's screenshots of Yahoo's Starting Rosters, all 16 teams (Sat 31 Oct, sent 2026-11-01 07:23
# Helsinki): where the bot's rosters differed. Players a matchup screenshot had dropped, since
# Yahoo's matchup view leaves out IR slots (bot/ingest.save_opponent, fixed the same day), and
# Bedard, traded to Bottom three for Cooley and Dubois, read as a free agent (planned as an add).
LEAGUE_OCT_31_MISSING = [
    ("Bottom three", 8484144, "Connor Bedard", "CHI", ["C", "RW"]),
    ("Bahelin Boys", 8482122, "Brock Faber", "MIN", ["D"]),
    ("Jättiläisentie Giants", 8481524, "Bowen Byram", "CHI", ["D"]),
    ("Jättiläisentie Giants", 8480015, "Owen Tippett", "PHI", ["LW", "RW"]),
    ("Viktorios", 8477504, "Josh Morrissey", "WPG", ["D"]),
]
# Yahoo's positions there that the bot had narrower; Hellebuyck's NHL team (NJ, not WPG).
LEAGUE_OCT_31_POSITIONS = {8475172: ["C", "LW", "RW"], 8484186: ["LW", "RW"], 8477933: ["C", "RW"]}
HELLEBUYCK = 8476945


def _league_rosters_oct_31(state: dict, players: list[RosterPlayer], league: dict) -> None:
    for team, pid, name, nhl_team, pos in LEAGUE_OCT_31_MISSING:
        if team in league["teams"] and pid not in {p["id"] for p in league["teams"][team]["players"]}:
            teams.add_player(league, team, RosterPlayer(pid, name, nhl_team, pos, None))
    for entry in league["teams"].values():
        for p in entry["players"]:
            if p["id"] in LEAGUE_OCT_31_POSITIONS:
                p["positions"] = list(LEAGUE_OCT_31_POSITIONS[p["id"]])
            if p["id"] == HELLEBUYCK:
                p["team"] = "NJD"
    known = positions.load()
    if positions.learn(known, {pid: pos for _, pid, _, _, pos in LEAGUE_OCT_31_MISSING} | LEAGUE_OCT_31_POSITIONS):
        positions.save(known)


def _week_5_from_yahoo(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-11-02 (Nico: "again the weekly message counted the score from box score, not yahoo
    # screenshots"): week 5's report said 230 - 291 from box scores alone, though Yahoo's score
    # through Saturday was saved (224.05 - 178.65; the box scores had the opponent at 231 by then,
    # Cooley, Dubois and Morrissey counted on every day). Its result is reported again, anchored
    # on Yahoo's score, saying it corrects the first (unless Yahoo's final came in meanwhile).
    entry = state.get("results", {}).get("5") or {}
    final = entry.get("final")
    if final and final.get("source") == "box scores" and not entry.get("yahoo_final"):
        entry["corrects"] = final["score"]
        entry.pop("final")
        entry.pop("value", None)


def _stats_api_one_page(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-11-20 to 21: the NHL stats API answered 100 rows of each query
    # (clients/nhl_stats.py now pages), so the box-score check logged beside
    # Thursday's matchup screenshot read 0-0 against Yahoo's 149-120. Yahoo's
    # own score in it was right; the box score is unknown.
    for c in state["results"].get("8", {}).get("live", []):
        if c.get("through") == "2026-11-20" and c.get("box") == [0.0, 0.0]:
            c["box"] = None


# Nico's League > Standings screenshots of 2026-11-23 13:34 Helsinki, after week 8.
# The bot saved 15 of 16: OCR read his own (highlighted) row's record and points
# for as one line ("4-4-01863.00", clients/screenshot._record_and_points now
# splits it), so he was missing from the season odds.
WEEK_8_STANDINGS = [
    ("Lazy Lew", 7, 1, 0, 1960.40), ("Bellova", 6, 2, 0, 1886.30), ("Vanilla Thunder", 6, 2, 0, 1756.25),
    ("Retrot Chicken Wings", 6, 2, 0, 1748.35), ("HC Bulju", 5, 3, 0, 1853.05),
    ("Löllöt Höntsääjät", 4, 4, 0, 1950.60), ("Nico's Groovy Team", 4, 4, 0, 1863.00),
    ("Viktorios", 4, 4, 0, 1789.60), ("Gwp", 4, 4, 0, 1524.70), ("Randy", 3, 5, 0, 1827.00),
    ("Pastasauce", 3, 5, 0, 1735.00), ("HAN-NES", 3, 5, 0, 1686.50), ("Vantaa", 3, 5, 0, 1669.45),
    ("Bottom three", 2, 6, 0, 1775.00), ("Bahelin Boys", 2, 6, 0, 1572.30), ("Jättiläisentie Giants", 2, 6, 0, 1557.60),
]


def _week_8_standings(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # Left alone if a newer screenshot has reached the bot since.
    if (state.get("standings") or {}).get("week", 0) <= 8:
        state["standings"] = {"week": 8, "at": "2026-11-23",
                              "teams": {t: {"w": w, "l": l, "t": tie, "pf": pf} for t, w, l, tie, pf in WEEK_8_STANDINGS}}
    state.setdefault("league_weeks", {}).setdefault("8", {"pairs": [], "scores": {}})["points_for"] = {
        t: pf for t, *_, pf in WEEK_8_STANDINGS}


TOEWS = 8478038


def _toews_to_lazy_lew(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-11-29 (Nico: "D. Toews is in Lazy Lew roster"): their team page read "D. TOEWSE",
    # no player by that name (league/parse.match_shown_names now allows the stray letter),
    # so the 09:32 UTC run saved their roster without him and he counted as a free agent.
    if TOEWS not in teams.rostered_ids(league):
        teams.add_player(league, "Lazy Lew", RosterPlayer(TOEWS, "Devon Toews", "COL", ["D"], None))


# Bellova's roster as their week-9 final matchup screenshot showed it (2026-11-30 04:45 UTC).
BELLOVA_NOV_30 = [
    (8480023, "Robert Thomas", "STL", ["C"]), (8471675, "Sidney Crosby", "PIT", ["C"]),
    (8475798, "Mikael Granlund", "ANA", ["C", "LW"]), (8480801, "Brady Tkachuk", "FLA", ["C", "LW"]),
    (8480208, "Drake Batherson", "OTT", ["LW", "RW"]), (8479987, "Morgan Geekie", "BOS", ["C", "LW", "RW"]),
    (8478178, "Darren Raddysh", "TOR", ["D"]), (8482730, "Brandt Clarke", "LAK", ["D"]),
    (8483506, "Sam Rinzel", "CHI", ["D"]), (8484768, "Zayne Parekh", "CGY", ["D"]),
    (8478009, "Ilya Sorokin", "NYI", ["G"]), (8475311, "Darcy Kuemper", "LAK", ["G"]),
    (8481028, "Martin Pospisil", "CGY", ["C", "RW"]), (8484170, "Jacob Fowler", "MTL", ["G"]),
]
NAZAR = 8483493
LAZY_LEW_SHOT = "2026-11-30T04:47:00+00:00"


def _lazy_lew_as_bellova(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-11-30, 04:47 UTC (23:47 in New York, Sunday's last puck over): Nico's matchup
    # screenshot of week 10 against Lazy Lew (0 - 0, no team name read) was taken for week
    # 9's Bellova (bot/ingest.finish_matchup now tells by the players and the new week).
    # Lazy Lew's players became Bellova's, Bellova's free agents, week 9's final score
    # (219.40 - 241.60, the 04:45 screenshot) was overwritten by 0 - 0, and the plan sent
    # at 04:48 picked up Tkachuk, Clarke and Sorokin against an empty Lazy Lew.
    shown = teams.players(league, "Bellova")
    if any(p.id == NAZAR for p in shown):
        kept = teams.players(league, "Lazy Lew")  # Pettersson, IR+: the matchup view leaves him out
        teams.set_team(league, "Lazy Lew", shown + [p for p in kept if p.id not in {q.id for q in shown}],
                       dt.date(2026, 11, 30))
        teams.set_team(league, "Bellova", [RosterPlayer(i, n, t, pos, None) for i, n, t, pos in BELLOVA_NOV_30],
                       dt.date(2026, 11, 30))
    week_9 = state["results"].setdefault("9", {"opponent": "Bellova"})
    week_9.setdefault("yahoo_final", {"score": [219.4, 241.6], "at": "2026-11-30T04:45:24+00:00"})
    live = state.get("live_score") or {}
    if live.get("at") == LAZY_LEW_SHOT and live.get("week") == 9:
        state["live_score"] = {**live, "week": 10, "opponent": "Lazy Lew", "through": "2026-11-30"}
        week_10 = state["results"].setdefault("10", {"opponent": "Lazy Lew"})
        week_10.setdefault("yahoo_first", {k: state["live_score"][k] for k in ("at", "through", "score", "projected")})
    bad = lambda entry: (entry or {}).get("at", "").startswith("2026-11-30T04:48")
    week_10 = state["results"].get("10", {})
    for key in ("first", "last"):
        if bad(week_10.get(key)):
            del week_10[key]
    if bad(state.get("league_weeks", {}).get("10", {}).get("ours")):
        del state["league_weeks"]["10"]["ours"]
    for key in [k for k, v in state.get("move_forecasts", {}).items() if bad(v)]:
        del state["move_forecasts"][key]
    state["pending"].pop("add-2026-11-30-0448-8480801", None)
    if (state.get("plan") or {}).get("at", "").startswith("2026-11-30T04:48"):
        state["plan"]["moves"] = []
        state["week_requested"] = True  # week 10's plan again, against Lazy Lew's real roster


def _sherwood_in_ir(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-07: Nico's week 11 matchup screenshots showed Pastasauce's Kiefer Sherwood in
    # their IR slot, but other teams' slots were all cleared (bot/ingest.other_teams_lineup
    # now keeps IR and IR+), so he was projected for 16.7 points he can't score.
    for p in league["teams"].get("Pastasauce", {}).get("players", []):
        if p["id"] == SHERWOOD and p["slot"] is None:
            p["slot"] = "IR"
            state["plan_check"] = True  # the plan again on this run, against their real lineup


def _nabokov_to_vanilla_thunder(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-07 (Nico: "Ilya Nabokov is a goalie (bot did not recognize him)"): Transactions
    # read Vanilla Thunder's 19:30 add/drop as "l. Nabokov" for Michael DiPietro. The drop was
    # applied, the add was no player by that name (league/parse.OCR_INITIALS now tries "I"),
    # so Nabokov stayed a free agent the plan could suggest.
    misread = "2026-12-07T19:30|add/drop|vanillathunder|lnabokov,mdipietro" in state.get("transactions_seen", {})
    if misread and NABOKOV not in teams.rostered_ids(league) | {p.id for p in players}:
        teams.add_player(league, "Vanilla Thunder", RosterPlayer(NABOKOV, "Ilya Nabokov", "COL", ["G"], None))
        state["league_adds"].setdefault("Vanilla Thunder", []).append("2026-12-07")
        state["plan_check"] = True


def _nabokov_to_bellova(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-20 (Nico: "Bot couldn't place ilya nabokov"): Transactions read Bellova's 11:15
    # add/drop as "l.Nabokov" (no space after the dot) for Mike Matheson. The drop was applied,
    # the add was no player by that name (clients/names._DOT_RUN_ON now splits it), so
    # Nabokov stayed a free agent the plan could suggest.
    misread = "2026-12-20T11:15|add/drop|bellova|lnabokov,mmatheson" in state.get("transactions_seen", {})
    if misread and NABOKOV not in teams.rostered_ids(league) | {p.id for p in players}:
        teams.add_player(league, "Bellova", RosterPlayer(NABOKOV, "Ilya Nabokov", "COL", ["G"], None))
        state["league_adds"].setdefault("Bellova", []).append("2026-12-20")
        state["plan_check"] = True


def _nabokov_off_bellova(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-21 (Nico: "Bot did not again recognize ilya nabokov"): the website's Transactions
    # read Bellova's 10:00 add/drop as Semyon Varlamov for "llya Nabokov" (a capital I read as l
    # in the full first name). The add was applied, the drop was no player by that name
    # (league/parse now tries "I" there too), so Nabokov stayed on Bellova.
    misread = "2026-12-21T10:00|add/drop|bellova|svarlamov,lnabokov" in state.get("transactions_seen", {})
    if misread and NABOKOV in {p.id for p in teams.players(league, "Bellova")}:
        teams.remove_player(league, "Bellova", NABOKOV)
        teams.put_on_waivers(league, NABOKOV, dt.date(2026, 12, 21))
        state["plan_check"] = True


def _tarasov_off_hc_bulju(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-22 (Nico: "The bot did not recognise Daniil Tarasov"): the league chat's "HC Bulju
    # dropped Daniil Tarasov" (03:30) was read as "Danil Tarasov", no player by that name
    # (league/parse now takes a first name one letter off), so he stayed on HC Bulju. He was the
    # only move of that 06:45 screenshot not placed, so rosters are current as of it.
    misread = "2026-12-22T03:30|drop|hcbulju|dtarasov" in state.get("transactions_seen", {})
    if misread and TARASOV in {p.id for p in teams.players(league, "HC Bulju")}:
        teams.remove_player(league, "HC Bulju", TARASOV)
        teams.put_on_waivers(league, TARASOV, dt.date(2026, 12, 21))  # 03:30 in Helsinki: the 21st's NHL date
        league["moves_through"] = max(league.get("moves_through") or "", "2026-12-22T06:45")
        state["plan_check"] = True


def _middleton_off_randy(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # Found with Tarasov, 2026-12-22: Randy's 18 Nov add/drop, William Borgen for "Jacob Middleton"
    # (the NHL's Jake; clients/names.NAME_ALIASES now has him), left Middleton on Randy. No team has
    # added him since; his waivers are long over.
    misread = "2026-11-18T21:53|add/drop|randy|wborgen,jmiddleton" in state.get("transactions_seen", {})
    if misread and MIDDLETON in {p.id for p in teams.players(league, "Randy")}:
        teams.remove_player(league, "Randy", MIDDLETON)
        state["plan_check"] = True


def _samuelsson_ir_tag(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-18 (Nico: "Samuelsson is IR"): Yahoo's IR tags were read as "out" (Yahoo's O,
    # IR+ only; bot/ingest.YAHOO_TAG_STATUS now reads them as "ir"), so his tag says out.
    tag = state.get("injury_tags", {}).get(str(SAMUELSSON))
    if tag and tag["status"] == "out":
        tag["status"] = "ir"
        state["plan_check"] = True


def _boeser_to_vanilla_thunder(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-28 (Nico: "Fix that boeser is as per latest bot screenshot"): the league chat's
    # "Vanilla Thunder added Brock Boeser" (17:57) was read right, but Bottom three's drop of him
    # was in no screenshot, so the add was taken for a misread. He was the only move of that
    # 18:00 screenshot not placed, so rosters are current as of it.
    unplaced = "2026-12-28T17:57|add|vanillathunder|bboeser" in state.get("transactions_seen", {})
    if unplaced and BOESER in {p.id for p in teams.players(league, "Bottom three")}:
        teams.add_player(league, "Vanilla Thunder", RosterPlayer(BOESER, "Brock Boeser", "VAN", ["LW", "RW"], None))
        state["league_adds"].setdefault("Vanilla Thunder", []).append("2026-12-28")
        league["moves_through"] = max(league.get("moves_through") or "", "2026-12-28T18:00")
        state["plan_check"] = True


def _week_14_cut_off_row(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2026-12-29 (Nico: "Bot reads that the situation is 0-0"): the matchup's scrolled-down
    # screenshots start with a cut-off row (Roy, Lauzon), whose numbers were read as the score:
    # their projections on Monday (19.20 - 18.06, truly 0 - 0) and 0.00s on Tuesday (truly
    # 34.45 - 35.35, from the first screenshot). clients/screenshot now takes the score only from its card.
    week = state["results"].get("14", {})
    marks = {m["through"]: m for m in week.get("live", [])}
    if (monday := marks.get("2026-12-28")) and monday["yahoo"] == [19.2, 18.06]:
        monday["yahoo"] = [0.0, 0.0]
    if (first := week.get("yahoo_first")) and first["score"] == [19.2, 18.06]:
        first["score"] = [0.0, 0.0]
    if (tuesday := marks.get("2026-12-29")) and tuesday["yahoo"] == [0.0, 0.0]:
        tuesday.update(yahoo=[34.45, 35.35], yahoo_projected=[])
    live = state.get("live_score") or {}
    if live.get("week") == 14 and live.get("through") == "2026-12-29" and live["score"] == [0.0, 0.0]:
        state["live_score"] = {**live, "score": [34.45, 35.35], "projected": []}
        state["plan_check"] = True


def _ir_tags_read_as_out(state: dict, players: list[RosterPlayer], league: dict) -> None:
    # 2027-01-02: the 04:21 UTC screenshot's tags for both of my IR players were read as Yahoo's O
    # (out, IR+ only); Nico's Starting Rosters screenshot of 11:50 Helsinki shows IR for both.
    for pid in (SAMUELSSON, RAKELL):
        tag = state.get("injury_tags", {}).get(str(pid))
        if tag and tag["status"] == "out" and tag.get("source") == "yahoo" and tag["date"] == "2027-01-02":
            tag["status"] = "ir"
            state["plan_check"] = True


REPAIRS = [("2026-10-01 totals view", _totals_view), ("2026-10-01 murashov dropped", _murashov_dropped),
           ("2026-10-03 league adds from the log", _league_adds_from_log),
           ("2026-10-03 week 1 board and standings", _week_1_board),
           ("2026-10-03 week 1 orig proj", _week_1_orig_proj),
           ("2026-10-03 week 1 retro forecast", _week_1_retro_forecast),
           ("2026-10-05 stolarz misread", _stolarz_misread),
           ("2026-10-05 week 1 standings", _week_1_standings),
           ("2026-10-12 eriksson ek unread", _eriksson_ek_unread),
           ("2026-10-13 forsberg slot unread", _forsberg_slot_unread),
           ("2026-10-15 score after the last puck", _score_after_last_puck),
           ("2026-10-17 no game unread", _no_game_unread),
           ("2026-10-18 week 2 standings", _week_2_standings),
           ("2026-10-21 scoreboard since the draft", _scoreboard_since_draft),
           ("2026-10-21 points for by week", _points_for_by_week),
           ("2026-10-21 move forecasts", _move_forecasts),
           ("2026-10-22 hc bulju team page", _hc_bulju_team_page),
           ("2026-10-23 week 4 forecast by day", _week_4_forecast_by_day),
           ("2026-10-26 yahoo finals", _yahoo_finals),
           ("2026-10-28 cooley positions", _cooley_positions),
           ("2026-10-30 randy team page", _randy_team_page),
           ("2026-10-31 crosby to bellova", _crosby_to_bellova),
           ("2026-11-01 league rosters oct 31", _league_rosters_oct_31),
           ("2026-11-02 week 5 from yahoo", _week_5_from_yahoo),
           ("2026-11-21 stats api one page", _stats_api_one_page),
           ("2026-11-23 week 8 standings", _week_8_standings),
           ("2026-11-29 toews to lazy lew", _toews_to_lazy_lew),
           ("2026-11-30 lazy lew as bellova", _lazy_lew_as_bellova),
           ("2026-12-07 sherwood in ir", _sherwood_in_ir),
           ("2026-12-07 nabokov to vanilla thunder", _nabokov_to_vanilla_thunder),
           ("2026-12-18 samuelsson ir tag", _samuelsson_ir_tag),
           ("2026-12-20 nabokov to bellova", _nabokov_to_bellova),
           ("2026-12-21 nabokov off bellova", _nabokov_off_bellova),
           ("2026-12-22 tarasov off hc bulju", _tarasov_off_hc_bulju),
           ("2026-12-22 middleton off randy", _middleton_off_randy),
           ("2026-12-28 boeser to vanilla thunder", _boeser_to_vanilla_thunder),
           ("2026-12-29 week 14 cut-off row", _week_14_cut_off_row),
           ("2027-01-02 ir tags read as out", _ir_tags_read_as_out)]
