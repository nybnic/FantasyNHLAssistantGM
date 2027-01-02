"""Telegram in: taps on recommendations, commands, pasted Yahoo pages, and screenshots
(team pages, matchups, transactions: app, website or league chat) turned into rosters, adds and waivers.
"""
from __future__ import annotations

import csv
import datetime as dt
import difflib
import json
import logging
import re
from pathlib import Path

import requests

from clients import nhl_client, screenshot
from clients.names import normalize_name, normalize_text
from config.league import (MAX_ADDS_PER_SEASON, MY_TEAM, SCHEDULE, SEASON_START)
from config.settings import Settings
from engine import briefing
from league import parse, teams, weeks
from league import roster as roster_mod
from notify import telegram
from state import gm_state
from bot import board, common, messages
from bot.common import NHL_TIME, Outbox, _safe, current_opponent, learn_positions, nhl_date
from bot.dfo_archive import ARCHIVE_DIR

logger = logging.getLogger(__name__)

HELP = (
    "Assistant GM commands:\n"
    "/roster - the roster I think you have\n"
    "/myteam - then send screenshots of your Yahoo team page or paste its text, to correct your roster\n"
    "/week - this week's matchup: expected score, win odds, adds worth making\n"
    "/why Name - what the plan makes of him: his move's value this week, the next two and later, in expected "
    "wins, against what an add needs (/why Pospisil for Larsson for one move)\n"
    "Matchup screenshots (the Yahoo app's Matchup tab, scrolled through) - both rosters and the live score, "
    "then an updated plan\n"
    "Transactions screenshots (League > Transactions in the app or website, or the league chat) - every team's "
    "adds, drops and trades, so suggested free agents are free\n"
    "Standings and All Matchups screenshots (League tab) - the season odds start from the real standings and "
    "this week's pairings\n"
    "/opp - then paste your opponent's Yahoo team page, to update their roster "
    "(/opp Team Name for another team or a playoff opponent)\n"
    "/taken Name - a free agent I suggested is on someone's roster\n"
    "/notmine Name - a player I have on your roster who was never yours: removed, and any add I counted undone\n"
    "/dtd Name, /out Name - Yahoo shows a player of yours day-to-day or out and the dashboard doesn't yet: "
    "counted so until his team plays (/healthy Name to undo)\n"
    "/trade - trades worth proposing. /trade Knight for Bouchard - what one trade does to you and to them "
    "(several players: Knight, Tuch for Makar)\n"
    "/market - the trade market now: trades worth proposing, playoff-schedule swaps, sell high and buy low "
    "(also sent Tuesdays until the deadline)\n"
    "Tap Done on a recommendation once you've made it in Yahoo (on an add: Other drop if you dropped "
    "someone else), or Skip."
)


MYTEAM_HINT = "\n\nWrong? Send screenshots of your Yahoo team page, or /myteam and paste its text."


# Judgment call: screenshots sent within this of the previous one are one team page.
SCREENSHOT_WINDOW = dt.timedelta(minutes=5)
# One move seen twice: the same team, type and players within this of each other.
# The league chat dates moves sent together by the first one's time (15 min early
# on 2026-09-30), and "13m ago" is a minute off. Judgment call: wide enough for a
# wrong time zone, while a team re-adding a player it dropped that same day is rare.
TX_SAME_MOVE = dt.timedelta(hours=12)


# Judgment call: more new players than two weeks of adds in one roster update is
# a stale roster or a misread page, not adds (League > Transactions counts those).
MAX_NEW_AS_ADDS = 4
# A player on my roster within this many days who shows up "new" is the bot
# catching up (a misread screenshot, a missed row), not an add. Judgment call.
SEEN_MINE_DAYS = 30


def sync_webhook(settings: Settings, now: dt.datetime) -> str | None:
    """Point Telegram's webhook at the relay when one is configured, else remove
    it so getUpdates works. Returns a problem if Telegram can't deliver to it."""
    token = settings.telegram_bot_token
    want = f"{settings.relay_url}/telegram" if settings.relay_url else ""
    info = telegram.webhook_info(token)
    if info.get("url", "") != want:
        if want:
            telegram.set_webhook(token, want, settings.webhook_secret)
        else:
            telegram.delete_webhook(token)
        logger.info("Telegram webhook %s", "pointed at the relay" if want else "removed; polling instead")
        return None
    recent_error = now.timestamp() - info.get("last_error_date", 0) < 3600
    if want and info.get("pending_update_count") and recent_error:
        return (f"Telegram can't reach the relay ({info.get('last_error_message')}); "
                "your messages will arrive once it's back.")
    return None


def report_relay(problem: str | None, state: dict, outbox: Outbox, now: dt.datetime) -> None:
    """Warn, once a day, when instant replies aren't working."""
    if not problem:
        return
    logger.warning(problem)
    today = now.date().isoformat()
    if state["relay_alert"] != today:
        state["relay_alert"] = today
        outbox.send(f"Instant replies are down: {problem}")


def process_updates(settings: Settings, state: dict, players: list, league: dict, outbox: Outbox) -> str | None:
    """Handle new messages and taps. Returns the relay's problem starting runs, if any."""
    token, chat_id = settings.telegram_bot_token, settings.telegram_chat_id
    problem = None
    if settings.relay_url:
        try:
            updates, dispatch_error = telegram.get_relayed_updates(
                settings.relay_url, settings.relay_token, state["telegram_offset"])
        except requests.RequestException as exc:
            # Not a failed run: the relay keeps every update until a run reads it,
            # so nothing is lost, and the rest of the run doesn't need it.
            status = exc.response.status_code if exc.response is not None else None
            why = f"HTTP {status}" if status else type(exc).__name__
            try:
                why += f": {exc.response.json()['error'][:120]}"  # relay/worker.js says what failed
            except Exception:
                pass
            return (f"the relay can't be read ({why}, "
                    f"{telegram.RELAY_TRIES} tries), so your messages and taps wait until it's back; "
                    "it keeps them all.")
        if dispatch_error:
            problem = (f"the relay can't start runs ({dispatch_error}), so replies wait for the "
                       "half-hourly runs. A 401 means its GitHub token needs renewing (see README).")
    else:
        updates = telegram.get_updates(token, state["telegram_offset"])
    new_screenshots = set()
    for update in updates:
        state["telegram_offset"] = update["update_id"] + 1
        if "callback_query" in update:
            query = update["callback_query"]
            if str(query["message"]["chat"]["id"]) != chat_id:
                continue
            action, _, rec_id = query.get("data", "").partition(":")
            rec = state["pending"].pop(rec_id, None)
            if rec is None:
                telegram.answer_callback(token, query["id"], "Already recorded")
                continue
            if action == "done" and rec["type"] == "lineup":
                roster_mod.apply_lineup(players, {int(pid): slot for pid, slot in rec["assignment"].items()})
            if action == "other" and rec["type"] == "add":
                # Made, with a drop of Nico's own: added now, the drop named in his next message.
                rec = {**rec, "drop": None, "drop_name": None}
                state["awaiting_drop"] = rec_id
                outbox.send(f"Who did you drop for {rec['add'].get('name')}? Send the name.")
            if action in ("done", "other") and rec["type"] == "add":
                apply_add(players, rec)
                gm_state.record_add(state, rec["add"]["id"], rec["add"].get("name"), common.nhl_today(), "done")
                if rec["drop"] is not None:
                    teams.put_on_waivers(league, rec["drop"], common.nhl_today())
                    common.forget_mine(state, rec["drop"])
            if action == "taken" and rec["type"] == "add":
                teams.mark_taken(league, [rec["add"]["id"]])
            if action in ("taken", "skip") and rec["type"] == "add":
                state["plan_check"] = True  # the plan without him, right away
            state["decisions"].append({
                "rec_id": rec_id, "type": rec["type"], "date": rec["date"],
                "decision": "done" if action == "other" else action,
                "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                **(gm_state.add_players(rec) if rec["type"] == "add" else {}),
            })
            label = {"done": "Recorded: Done", "other": "Recorded: Done, which drop?",
                     "taken": "Taken: finding the next best"}.get(action, "Recorded: Skipped")
            telegram.mark_handled(token, chat_id, query["message"]["message_id"], label)
            telegram.answer_callback(token, query["id"], label)
        elif "message" in update:
            message = update["message"]
            if str(message["chat"]["id"]) != chat_id:
                _warn_other_chat(str(message["chat"]["id"]), chat_id, token)
                continue
            if _image(message):
                if kind := add_screenshot(message, settings, state, outbox):
                    new_screenshots.add(kind)
                continue
            text = message.get("text", "").strip()
            first_line, _, body = text.partition("\n")
            command, _, rest = first_line.partition(" ")
            command = command.lower().split("@")[0]
            if command == "/roster":
                outbox.send((roster_mod.describe(players) or "No roster yet.") + MYTEAM_HINT)
            elif command == "/myteam":
                myteam_command((rest + "\n" + body).strip(), state, players, league, outbox)
            elif command in ("/help", "/start"):
                outbox.send(HELP)
            elif command == "/week":
                state["week_requested"] = True
            elif command == "/opp":
                opp_command(rest.strip(), body, state, league, outbox)
            elif command == "/trade":
                state["trade_request"] = (rest + "\n" + body).strip()
            elif command == "/market":
                state["market_request"] = True
            elif command == "/taken":
                taken_command(rest + "\n" + body, league, outbox)
            elif command == "/notmine":
                notmine_command(rest + "\n" + body, state, players, outbox)
            elif command in ("/dtd", "/out", "/healthy"):
                tag_command(command[1:], rest + " " + body, state, players, outbox)
            elif command == "/why":
                why_command(rest + " " + body, outbox)
            elif command == "/save":
                if state["matchup_shots"]:
                    finish_matchup(state, players, league, outbox, save=True)
                elif state["screenshots"]:
                    finish_screenshots(state, players, league, outbox, save=True)
                else:
                    outbox.send("No screenshots to save.")
            elif state["awaiting_drop"] and not text.startswith("/"):
                rec_id, state["awaiting_drop"] = state["awaiting_drop"], None
                other_drop(rec_id, text, state, players, league, outbox)
            elif state["awaiting"] and not text.startswith("/"):
                team, state["awaiting"] = state["awaiting"], None
                if team == MY_TEAM:
                    update_my_roster(text, state, players, league, outbox)
                else:
                    update_team(team, text, league, outbox, state)
    if "team" in new_screenshots:
        finish_screenshots(state, players, league, outbox)
    if "matchup" in new_screenshots:
        finish_matchup(state, players, league, outbox)
    if "transactions" in new_screenshots:
        finish_transactions(state, players, league, outbox)
    if "standings" in new_screenshots:
        finish_standings(state, league, outbox)
    if "scoreboard" in new_screenshots:
        finish_scoreboard(state, league, outbox)
    if "web_matchup" in new_screenshots:
        finish_web_matchups(state, league, outbox)
    return problem


def other_drop(rec_id: str, text: str, state: dict, players: list, league: dict, outbox: Outbox) -> None:
    """The drop Nico made for an add tapped "Other drop": off my roster, onto
    waivers, and into the add's decision (the scorecard compares against him)."""
    found = parse.find_players(text, parse.registry())
    mine = {p.id: p for p in players}
    dropped = next((p for p in found.players if p.id in mine), None)
    if not dropped:
        outbox.send(f"I couldn't find {text.strip()!r} on your roster. Send /myteam with your team page "
                    "to correct it.")
        return
    players[:] = [p for p in players if p.id != dropped.id]
    teams.put_on_waivers(league, dropped.id, common.nhl_today())
    common.forget_mine(state, dropped.id)
    for d in reversed(state["decisions"]):
        if d["rec_id"] == rec_id:
            d.update(drop=dropped.id, drop_name=mine[dropped.id].name)
            break
    outbox.send(f"Noted: you dropped {mine[dropped.id].name}.")


def _image(message: dict) -> str | None:
    """File id of a photo, or of an image sent as a file."""
    if message.get("photo"):
        return message["photo"][-1]["file_id"]  # the largest size
    doc = message.get("document") or {}
    return doc["file_id"] if doc.get("mime_type", "").startswith("image/") else None


def _fresh(draft: dict | None, at: dt.datetime) -> bool:
    return bool(draft) and at - dt.datetime.fromisoformat(draft["at"]) < SCREENSHOT_WINDOW


def add_screenshot(message: dict, settings: Settings, state: dict, outbox: Outbox) -> str | None:
    """Read a screenshot into a draft: returns "team" (a team page) or
    "matchup", or None if it couldn't be read. Screenshots within
    SCREENSHOT_WINDOW of each other add up. A team page belongs to the team
    named by /opp or /myteam, else the draft's, else mine."""
    at = dt.datetime.fromtimestamp(message["date"], dt.timezone.utc)
    try:
        image = telegram.download_file(settings.telegram_bot_token, _image(message))
    except telegram.TelegramError as e:
        outbox.send(f"Couldn't read that screenshot: {e}")
        return None
    except requests.RequestException:  # its text can hold the download URL, which holds the token
        outbox.send("Couldn't download that screenshot from Telegram; try again.")
        return None
    try:
        shot = screenshot.read(image, now=at.astimezone(briefing.LOCAL))
    except screenshot.ScreenshotError as e:
        _safe(archive_screenshot, image, message, None)
        outbox.send(f"Couldn't read that screenshot: {e}")
        return None
    _safe(archive_screenshot, image, message, shot)
    if shot["kind"] == "transactions":
        if not shot["rows"]:
            outbox.send("I couldn't read any transactions in that screenshot. Send League > Transactions "
                        "(app or website) or the league chat, with each move's date in view.")
            return None
        state["transaction_rows"] += shot["rows"]
        sent = at.astimezone(briefing.LOCAL).strftime("%Y-%m-%dT%H:%M")
        state["transaction_rows_at"] = max(state.get("transaction_rows_at") or "", sent)
        return "transactions"
    if shot["kind"] == "standings":
        state["standings_rows"] += shot["rows"]
        return "standings"
    if shot["kind"] == "web_matchup":
        state["web_matchups"].append({k: shot[k] for k in ("teams", "score", "orig", "live", "week")}
                                     | {"at": at.isoformat()})
        return "web_matchup"
    if shot["kind"] == "scoreboard":
        state["scoreboard_shots"].append({"week": shot["week"], "teams": shot["teams"], "pairs": shot["pairs"]})
        return "scoreboard"
    if shot["kind"] == "matchup":
        draft = (state["matchup_shots"] if _fresh(state["matchup_shots"], at)
                 else {"rows": [], "labels": [], "first_at": at.isoformat()})
        draft["rows"] += shot["rows"]
        draft["labels"] += shot["labels"][1]  # the opponent's side of the header
        draft["score"] = shot["score"] or draft.get("score")
        draft["projected"] = shot["projected"] or draft.get("projected")
        draft["week"] = shot.get("week") or draft.get("week")  # scrolled ones don't show it
        draft["totals"] = draft.get("totals") or shot.get("totals", False)
        draft["at"] = at.isoformat()
        state["matchup_shots"] = draft
        return "matchup"
    draft = state["screenshots"]
    fresh = _fresh(draft, at)
    named = state["awaiting"]
    team = named or (draft["team"] if fresh else MY_TEAM)
    state["awaiting"] = None
    if not fresh or draft["team"] != team:
        draft = {"team": team, "rows": [], "named": bool(named)}
    if not shot["rows"]:
        outbox.send("I couldn't find any players in that screenshot. Send the Team or Matchup tab of the Yahoo app.")
        return None
    draft["rows"] += shot["rows"]
    draft["at"] = at.isoformat()
    state["screenshots"] = draft
    return "team"


def archive_screenshot(image: bytes, message: dict, shot: dict | None, root: Path | None = None) -> Path | None:
    """Every screenshot Nico sends, as Telegram delivered it, with what was
    read from it (kind "unread" if nothing), to the private data archive:
    Yahoo's data, so not here (Nico, 2026-10-05: so misreads can be checked)."""
    root = root or ARCHIVE_DIR
    if not (root / ".git").exists():
        return None
    at = dt.datetime.fromtimestamp(message["date"], dt.timezone.utc)
    kind = shot["kind"] if shot else "unread"
    stem = f"{at:%Y-%m-%dT%H%M%S}Z_{message.get('message_id', 0)}_{kind}"
    ext = "png" if image.startswith(b"\x89PNG") else "jpg"  # photos come as JPEG, files as sent
    path = root / "screenshots" / str(at.year) / f"{stem}.{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image)
    read = {"sent": at.isoformat(), "kind": kind, "as_file": "document" in message, "read": shot}
    path.with_suffix(".json").write_text(json.dumps(read, indent=1, default=str), encoding="utf-8")
    return path


def _tx_time(when: list) -> str:
    """ "2026-09-30T14:04" from (month, day, hour, minute), as shown on the phone."""
    month, day, hour, minute = when
    year = SEASON_START.year if month >= 7 else SEASON_START.year + 1
    return f"{year}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}"


def _tx_nhl_date(when: str) -> dt.date:
    """The NHL date of a transaction time as the phone shows it (Helsinki)."""
    return dt.datetime.fromisoformat(when).replace(tzinfo=briefing.LOCAL).astimezone(NHL_TIME).date()


def _tx_name(name: str) -> str:
    """ "astolarz" from "A. Stolarz" or "Anthony Stolarz": the app shows initials,
    the website and the league chat full names."""
    first, *rest = normalize_name(name).split() or [""]
    return first[:1] + "".join(rest) if rest else first


def _tx_key(row: dict) -> str:
    names = ",".join(_tx_name(p["name"]) for p in row["players"])
    teams_ = ",".join(normalize_name(t).replace(" ", "") for t in row["teams"])
    return f"{_tx_time(row['when'])}|{row['type']}|{teams_}|{names}"


def _tx_move(key: str) -> tuple[dt.datetime, tuple]:
    """A key's time, and the move itself (type, teams, players) in any order."""
    when, kind, teams_, names = key.split("|")
    return dt.datetime.fromisoformat(when), (kind, tuple(sorted(teams_.split(","))), tuple(sorted(names.split(","))))


# A name cut off at the screen's edge ("wsmi" for "wsmith", 2026-11-05) still names
# the same player in the same move, if at least this much of it shows.
TX_NAME_SHOWN = 4


def _same_names(a: tuple, b: tuple) -> bool:
    """Each name in `a` is one in `b`, or the start of it, or b's the start of it (one each)."""
    if len(a) != len(b):
        return False
    left = list(b)
    for name in a:
        match = next((n for n in left if n == name or (min(len(n), len(name)) >= TX_NAME_SHOWN
                                                       and (n.startswith(name) or name.startswith(n)))), None)
        if match is None:
            return False
        left.remove(match)
    return True


def _seen_move(key: str, moves: dict[tuple, list[dt.datetime]]) -> bool:
    when, (kind, teams_, names) = _tx_move(key)
    return any(abs(when - t) <= TX_SAME_MOVE
               for (k, ts, ns), times in moves.items() if k == kind and ts == teams_ and _same_names(names, ns)
               for t in times)


def finish_transactions(state: dict, players: list, league: dict, outbox: Outbox) -> None:
    """Apply League > Transactions rows not seen before, oldest first: adds
    and claims put a player on that team (off the free agents), drops free him,
    trades swap rosters; my own team's moves update my roster too. A move
    already made (he's on that team, or off it) changes nothing, and an add of
    a player another team holds is a misread, left out and said. Says what
    changed, and warns when the screenshots may not reach back to the last ones seen.
    A move already seen in another layout, at a time within TX_SAME_MOVE, is the same move.
    A set that reaches back to the moves already seen and up to the newest of
    them (the list's top, as it is scrolled first) makes every roster current
    as of when it was sent: league["moves_through"]."""
    rows, state["transaction_rows"] = state["transaction_rows"], []
    sent_at, state["transaction_rows_at"] = state.get("transaction_rows_at"), None
    seen = state["transactions_seen"]
    newest_seen = max(seen.values(), default=None)
    had_seen = bool(seen)
    moves: dict[tuple, list[dt.datetime]] = {}
    for key in seen:
        when, move = _tx_move(key)
        moves.setdefault(move, []).append(when)
    overlap = any(_seen_move(_tx_key(row), moves) for row in rows)
    fresh = []
    for i, row in enumerate(rows):
        key = _tx_key(row)
        if not _seen_move(key, moves):
            when, move = _tx_move(key)
            moves.setdefault(move, []).append(when)
            fresh.append((_tx_time(row["when"]), -i, key, row))  # same minute: the screen lists newest first
    registry = parse.registry()
    mine_ids = {p.id for p in players}
    rostered = teams.rostered_ids(league) | mine_ids
    changes: dict[str, list[str]] = {}
    taken_by_others: set[int] = set()
    problems = []

    def find(shown: dict, prefer: set[int]):
        found = parse.match_shown_names([{**shown, "team": "", "slot": None}], registry, prefer)
        if not found.players:
            problems.append(found.problems[0] if found.problems else shown["name"])
            return None
        learn_positions(found.players, found.tagged)
        return found.players[0]

    def on_team(team: str) -> set[int]:
        return {p.id for p in players} if team == MY_TEAM else {p.id for p in teams.players(league, team)}

    def holder(player_id: int) -> str | None:
        """The team that has him now, moves applied so far included."""
        return next((t for t in (MY_TEAM, *league["teams"]) if player_id in on_team(t)), None)

    def add(team: str, p, when: str | None = None) -> None:
        """`when` (the row's time) for an add or claim; None for a trade, which costs no add."""
        teams.add_player(league, team, p)  # off every other roster; mine isn't in league.json
        if team == MY_TEAM:
            league["taken"] = [pid for pid in league["taken"] if pid != p.id]
            already_mine = any(q.id == p.id for q in players)
            if not already_mine:
                p.slot = roster_mod.BENCH if roster_mod.lineup_known(players) else None
                players.append(p)
            if when:
                gm_state.record_add(state, p.id, p.name, _tx_nhl_date(when), "transactions", already_mine)
            if already_mine:
                return
        else:
            taken_by_others.add(p.id)
            if when:  # how much each team streams (opponent profiles, logged before they're used)
                state["league_adds"].setdefault(team, []).append(_tx_nhl_date(when).isoformat())
        changes.setdefault(team, []).append(f"+{p.name}")

    def drop(team: str, p, when: str | None = None) -> None:
        """`when` (the row's time) for a drop, which puts him on waivers; None for a trade."""
        if team == MY_TEAM:
            players[:] = [q for q in players if q.id != p.id]
            common.forget_mine(state, p.id)
        teams.remove_player(league, team, p.id)
        if when:
            teams.put_on_waivers(league, p.id, _tx_nhl_date(when))
        changes.setdefault(team, []).append(f"-{p.name}")

    for when, _, key, row in sorted(fresh):
        teams_ = [_league_team(t, league) for t in row["teams"]]
        if None in teams_:
            problems.append(f"team {row['teams'][teams_.index(None)]!r}")
            continue
        for shown in row["players"]:
            action = shown["action"]
            if action == "add":
                p = find(shown, {q["id"] for q in registry} - rostered)
                owner = p and holder(p.id)
                if owner and owner != teams_[0]:  # a misread: no one adds a player another team holds
                    problems.append(f"{p.name}: {teams_[0]}'s add, but I have him on {owner}")
                elif p and (owner != teams_[0] or owner == MY_TEAM):  # mine: may name a Done tap's add
                    add(teams_[0], p, when)
            elif action == "drop":
                p = find(shown, on_team(teams_[0]))
                owner = p and holder(p.id)
                if owner == teams_[0]:
                    drop(teams_[0], p, when)
                elif owner:
                    problems.append(f"{p.name}: {teams_[0]}'s drop, but I have him on {owner}")
                elif p:  # already applied, or a roster I had wrong: on waivers either way
                    teams.put_on_waivers(league, p.id, _tx_nhl_date(when))
            else:  # traded away by teams_[side] to the other
                side = int(action.split(":")[1])
                p = find(shown, on_team(teams_[side]))
                if p:
                    drop(teams_[side], p)
                    add(teams_[1 - side], p)
        seen[key] = when

    newest_shown = max((_tx_time(row["when"]) for row in rows), default=None)
    top_in_view = newest_shown is not None and (newest_seen is None or dt.datetime.fromisoformat(newest_shown)
                                                + TX_SAME_MOVE >= dt.datetime.fromisoformat(newest_seen))
    if sent_at and (overlap or not had_seen) and top_in_view and not problems:
        league["moves_through"] = max(league.get("moves_through") or "", sent_at)
    if not fresh:
        outbox.send("Those transactions are all ones I already have.")
        return
    times = sorted(f[0] for f in fresh)
    lines = [f"Transactions: {len(fresh)} new ({_tx_label(times[0])} - {_tx_label(times[-1])})."]
    lines += [f"{team}: {', '.join(moves)}" for team, moves in changes.items()]
    # Suggested adds these transactions show going to another team, each once
    # (pending keeps every card of a week, many for the same player).
    pending = list(dict.fromkeys(rec["add"]["name"] for rec in state["pending"].values()
                                 if rec["type"] == "add" and rec["add"]["id"] in taken_by_others
                                 and holder(rec["add"]["id"]) not in (None, MY_TEAM)))
    if pending:
        lines.append(f"Taken since I suggested them: {', '.join(pending)}. Send /week for the next best.")
    if had_seen and not overlap:
        lines.append("These don't reach back to the last transactions I saw, so moves in between may be missing: "
                     "scroll down and send the older ones too.")
    if problems:
        lines.append("Couldn't place: " + "; ".join(problems))
        lines.append(SMALL_TEXT_TIP)
    outbox.send("\n".join(lines))


SMALL_TEXT_TIP = ("Small text gets misread: zoom in so the list fills the screen's width, or send the "
                  "screenshot as a file (Telegram shrinks photos).")
# The 16 names are at most 0.50 alike (difflib ratio, 2026-10-05); OCR's
# misreads of them in a small website screenshot ("Pastasau", "Bahein Boys",
# "Belova", "Beliora") 0.71-0.95 like the right one.
TEAM_LIKE = 0.7
TEAM_MARGIN = 0.15


def _league_team(shown: str, league: dict) -> str | None:
    """The league's name for a team as a screenshot shows it ("Jattilaisentie
    Giants": OCR drops the umlauts), else the one name it's clearly closest to
    (OCR misread letters)."""
    names = {normalize_name(t).replace(" ", ""): t for t in (*SCHEDULE, *league["teams"], MY_TEAM)}
    squashed = normalize_name(shown).replace(" ", "")
    if squashed in names or not squashed:
        return names.get(squashed)
    (best, name), (second, _) = sorted(((difflib.SequenceMatcher(None, squashed, n).ratio(), n) for n in names),
                                       reverse=True)[:2]
    return names[name] if best >= TEAM_LIKE and best - second >= TEAM_MARGIN else None


def finish_standings(state: dict, league: dict, outbox: Outbox) -> None:
    """League > Standings rows into state["standings"]: the season simulation
    starts from them (engine/season.py). The weeks they include are the most
    games any team has played; rows for the same weeks add up across screenshots."""
    rows, state["standings_rows"] = state["standings_rows"], []
    teams_, problems = {}, []
    for row in rows:
        team = _league_team(row["team"], league)
        if team:
            teams_[team] = {k: row[k] for k in ("w", "l", "t", "pf")}
        else:
            problems.append(row["team"])
    if not teams_:
        outbox.send("I couldn't match any team in those standings." + (f" Read: {', '.join(problems)}" if problems else ""))
        return
    week = max(r["w"] + r["l"] + r["t"] for r in teams_.values())
    old = state["standings"] or {}
    if old.get("week", 0) > week:
        outbox.send(f"Those standings are older ({week} weeks played) than the ones saved ({old['week']}): "
                    "kept the newer ones.")
        return
    if old.get("week") == week:
        teams_ = {**old["teams"], **teams_}
    state["standings"] = {"week": week, "teams": teams_, "at": common.nhl_today().isoformat()}
    # Each week's points for (cumulative), kept: every team's week against our forecast (scripts/check_forecasts.py).
    state["league_weeks"].setdefault(str(week), {"pairs": [], "scores": {}})["points_for"] = {
        t: v["pf"] for t, v in teams_.items()}
    mine = teams_.get(MY_TEAM)
    lines = [f"Standings saved: {len(teams_)} of 16 teams, {week} week{'' if week == 1 else 's'} played."
             + (f" You: {mine['w']}-{mine['l']}-{mine['t']}, {mine['pf']:.2f} points for." if mine else "")]
    if len(teams_) < 16:
        lines.append("Scroll down and send the rest, so the season odds see every team.")
    if problems:
        lines.append("Couldn't match: " + ", ".join(problems))
    outbox.send("\n".join(lines))


def _matchup_week(pair: list[str], state: dict, today: dt.date) -> int | None:
    """The latest week up to today in which these two teams play each other:
    my schedule for mine, else the pairings All Matchups screenshots saved."""
    current = weeks.week_of(today) or 0
    for week in range(current, 0, -1):
        if MY_TEAM in pair:
            other = pair[1 - pair.index(MY_TEAM)]
            if (weeks.opponent(week) or state["opponents"].get(str(week))) == other:
                return week
        elif sorted(pair) in state["league_weeks"].get(str(week), {}).get("pairs", []):
            return week
    return None


def finish_web_matchups(state: dict, league: dict, outbox: Outbox) -> None:
    """Matchup headers from Yahoo's website into league_weeks[week]: each
    team's "Orig Proj" (Yahoo's forecast from before the week, which the
    website keeps) and "Live Proj"; for my matchup also results[week]
    ("yahoo_orig", mine first). The week is the label if shown, else the
    latest week the two teams meet."""
    shots, state["web_matchups"] = state["web_matchups"], []
    lines = []
    for shot in shots:
        pair = [_league_team(t or "", league) for t in shot["teams"]]
        if None in pair or not shot["orig"]:
            lines.append(f"Couldn't read the teams or Orig Proj in that matchup ({' vs '.join(map(str, shot['teams']))}).")
            continue
        week = shot["week"] or _matchup_week(pair, state, common.nhl_today())
        if not week:
            lines.append(f"Couldn't tell which week {pair[0]} vs {pair[1]} is.")
            continue
        entry = state["league_weeks"].setdefault(str(week), {"pairs": [], "scores": {}})
        for i, team in enumerate(pair):
            row = entry["scores"].setdefault(team, {})
            row["orig_proj"] = shot["orig"][i]
            if shot["live"]:
                row["live_proj"] = shot["live"][i]
        if sorted(pair) not in entry["pairs"]:
            entry["pairs"].append(sorted(pair))
        if MY_TEAM in pair:
            mine = pair.index(MY_TEAM)
            state["results"].setdefault(str(week), {"opponent": pair[1 - mine]})["yahoo_orig"] = [
                shot["orig"][mine], shot["orig"][1 - mine]]
        lines.append(f"Week {week}: Yahoo's original projection saved, {pair[0]} {shot['orig'][0]:.2f} - "
                     f"{pair[1]} {shot['orig'][1]:.2f}.")
    outbox.send("\n".join(lines))


def finish_scoreboard(state: dict, league: dict, outbox: Outbox) -> None:
    """All Matchups screenshots into state["league_weeks"][week]: the week's
    pairings (the season simulation plays them over config.league.league_pairs) and each
    team's score and Yahoo projection, as of today, plus the first ones seen
    ("first": before any games when sent on Monday, Yahoo's forecast to check)."""
    shots, state["scoreboard_shots"] = state["scoreboard_shots"], []
    today = common.nhl_today()
    weeks_seen, problems = set(), []
    labeled = next((s["week"] for s in shots if s["week"]), None)
    for shot in shots:  # a scrolled screenshot has no week label: it's the week of the one before it
        labeled = shot["week"] or labeled
        week = labeled or weeks.week_of(today)
        if not week:
            continue
        entry = state["league_weeks"].setdefault(str(week), {"pairs": [], "scores": {}})
        names = [_league_team(t["team"], league) for t in shot["teams"]]
        problems += [t["team"] for t, n in zip(shot["teams"], names) if n is None]
        for team, row in zip(names, shot["teams"]):
            if team:
                now = {"score": row["score"], "projected": row["projected"], "date": today.isoformat()}
                first = entry["scores"].get(team, {}).get("first") or dict(now)
                entry["scores"][team] = {**now, "first": first}
        for i, j in shot["pairs"]:
            pair = sorted((names[i], names[j])) if names[i] and names[j] else None
            if pair and pair not in entry["pairs"]:
                entry["pairs"].append(pair)
        weeks_seen.add(week)
    if not weeks_seen:
        outbox.send("I couldn't tell which week those matchups are.")
        return
    lines = [f"Week {w} matchups: {len(state['league_weeks'][str(w)]['pairs'])} of 8 pairings, "
             f"{len(state['league_weeks'][str(w)]['scores'])} of 16 scores saved." for w in sorted(weeks_seen)]
    if problems:
        lines.append("Couldn't match: " + ", ".join(problems))
    outbox.send("\n".join(lines))


def _tx_label(when: str) -> str:
    return dt.datetime.fromisoformat(when).strftime("%a %d %b %H:%M")


def _side(rows: list[dict], side: str) -> list[dict]:
    """One team's players from matchup rows, each once (screenshots overlap).
    Rows without a slot are left out: the Totals view also lists players
    dropped earlier in the week, who aren't on the roster any more."""
    seen, found = set(), []
    for row in rows:
        p = row[side]
        if p and row["slot"] and p["name"] not in seen:
            seen.add(p["name"])
            found.append({**p, "slot": row["slot"]})
    return found


def _goalie_points(rows: list[dict]) -> float | None:
    """Points from the G slots, or None if no goalie row was read."""
    goalies = [r["points"] or 0.0 for r in rows if r["slot"] == "G"]
    return sum(goalies) if goalies else None


MATCHUP_COLUMNS = ["at", "week", "view", "side", "fantasy_team", "slot", "name", "team", "positions", "points",
                   "projected"]


def archive_matchup(draft: dict, week: int, opponent: str | None, root: Path | None = None) -> Path | None:
    """Every player row a matchup screenshot shows, Yahoo's week projection
    included, to the private data archive (third-party data, Nico 2026-10-03):
    one file per set of screenshots, rewritten as more of the set arrives."""
    root = root or ARCHIVE_DIR
    if not (root / ".git").exists() or not draft.get("rows"):
        return None
    first = dt.datetime.fromisoformat(draft.get("first_at") or draft["at"])
    path = root / "yahoo_matchup" / str(first.year) / f"{first.astimezone(dt.timezone.utc):%Y-%m-%dT%H%M}Z.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    seen, out = set(), []
    for row in draft["rows"]:
        for side, team in (("mine", MY_TEAM), ("theirs", opponent or "")):
            p = row.get(side)
            if p and (side, p["name"]) not in seen:
                seen.add((side, p["name"]))
                out.append({"at": draft["at"], "week": week, "side": side, "fantasy_team": team,
                            "view": "totals" if draft.get("totals") else "",
                            "slot": row.get("slot") or "", "name": p["name"], "team": p.get("team", ""),
                            "positions": "/".join(p.get("positions") or []), "points": p.get("points"),
                            "projected": p.get("projected")})
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MATCHUP_COLUMNS)
        writer.writeheader()
        writer.writerows(out)
    return path


def official_final(entry: dict) -> str:
    """A week's result once Yahoo's final is known: the result reported from box
    scores (results[w]["final"]) takes Yahoo's score, and the scoreboard its
    margin. Returns the words for a result that flipped ("" if none did)."""
    old, score = entry.get("final"), entry["yahoo_final"]["score"]
    if not old or old.get("source") == "yahoo":
        return ""
    entry["final"] = {**old, "score": score, "source": "yahoo"}
    if entry.get("value"):
        entry["value"]["margin"] = round(score[0] - score[1], 2)
    side = lambda s: (s[0] > s[1]) - (s[0] < s[1])
    if side(old["score"]) == side(score):
        return ""
    return (f": you {('lost', 'tied', 'won')[side(score) + 1]}. Monday's report had "
            f"{old['score'][0]:.0f} - {old['score'][1]:.0f} from box scores; corrected")


def other_week(state: dict, draft: dict, opponent: str | None, current: int, outbox: Outbox) -> None:
    """Matchup screenshots of a week other than this one (the week picker):
    their rows are archived, a past week's score is kept as Yahoo's final, and
    nothing else changes: those rosters and slots were that week's."""
    week = draft["week"]
    state["matchup_shots"] = None
    names = {normalize_name(t): t for t in SCHEDULE}
    opponent = next((names[n] for n in map(normalize_name, draft["labels"]) if n in names), opponent)
    _safe(archive_matchup, draft, week, opponent)
    if week < current and draft.get("score"):
        entry = state["results"].setdefault(str(week), {"opponent": opponent})
        score = list(draft["score"])
        entry["yahoo_final"] = {"score": score, "at": draft["at"]}
        note = official_final(entry)
        outbox.send(f"Week {week} (a past week): {score[0]:.2f} - {score[1]:.2f} saved as Yahoo's final"
                    f"{note}. Rosters unchanged: that view shows that week's.")
    elif week < current:
        saved = state["results"].get(str(week), {}).get("yahoo_final")
        outbox.send(f"Week {week} vs {opponent or '?'} (a past week): its players saved; rosters and this week's "
                    "score unchanged. " + (f"Yahoo's final is saved: {saved['score'][0]:.2f} - "
                                           f"{saved['score'][1]:.2f}." if saved else
                                           "For Yahoo's final, send the top of it (the score)."))
    else:
        outbox.send(f"Those screenshots show week {week}, not this week ({current}): rosters and score unchanged.")


def day_shown_over(rows: list[dict], players: list) -> bool:
    """Matchup rows showing my whole side (at most one player short) and every
    player on both sides done for the day: "Final ..." or "No Game"."""
    mine = _side(rows, "mine")
    done = lambda p: re.sub(r"\W", "", (p.get("status") or "").lower()).startswith(("final", "nogame"))
    return (len(mine) >= max(roster_mod.MIN_PASTED, len(players) - 1)
            and all(done(p) for p in mine + _side(rows, "theirs")))


SHOWN_TEAM_MIN = 3  # players of one team a matchup's right side must show to say whose it is


def shown_team(theirs: list[dict], league: dict) -> str | None:
    """The team whose players a matchup's right side shows, when its header
    doesn't name it: the one owning more than half of those read (at least
    SHOWN_TEAM_MIN), else None."""
    owner = {p.id: t for t in league["teams"] if t != MY_TEAM for p in teams.players(league, t)}
    if not theirs or not owner:
        return None
    found = parse.match_shown_names(theirs, parse.registry(), set(owner)).players
    counts: dict[str, int] = {}
    for p in found:
        if p.id in owner:
            counts[owner[p.id]] = counts.get(owner[p.id], 0) + 1
    best = max(counts, key=counts.get, default=None)
    return best if best and counts[best] >= SHOWN_TEAM_MIN and 2 * counts[best] > len(found) else None


def finish_matchup(state: dict, players: list, league: dict, outbox: Outbox, save: bool = False) -> None:
    """Save what matchup screenshots show: the live score at once, and both
    rosters once my side looks whole (at most one player short) or on /save.
    Then plan the week again on this run."""
    draft = state["matchup_shots"]
    at = dt.datetime.fromisoformat(draft["at"])
    day = at.astimezone(NHL_TIME).date()
    date = nhl_date(at)
    week = weeks.week_of(day)  # Sunday night, after the last puck: the week just played, or the new one (below)
    names = {normalize_name(t): t for t in (*SCHEDULE, *league["teams"])}
    named = [names[n] for n in map(normalize_name, draft["labels"]) if n in names and names[n] != MY_TEAM]
    opponent = named[0] if named else current_opponent(state, week) if week else None
    mine, theirs = _side(draft["rows"], "mine"), _side(draft["rows"], "theirs")
    shown = None if named else shown_team(theirs, league)
    new_week = weeks.week_of(date)
    shifted = False
    if week and new_week and new_week != week:
        # Sunday night after the last puck Yahoo shows either week: the one just played
        # or the new one (2026-11-30, 23:47 in New York: Lazy Lew's week 10 at 0 - 0 was
        # read as week 9's Bellova, and Bellova's roster became Lazy Lew's).
        upcoming = current_opponent(state, new_week)
        if draft.get("week") == new_week or (upcoming and upcoming in (*named, shown)):
            week, opponent, shifted = new_week, upcoming, True
    team = named[0] if named else shown
    this_weeks = current_opponent(state, week) if week else None
    if team and this_weeks and team != this_weeks and not draft.get("week"):
        # A past week's matchup without its week label: Yahoo's day turns at midnight
        # Pacific, so early Monday it still shows the week just played, and a scrolled
        # screenshot shows no label (2026-12-14, 00:17 in New York: week 11's Pastasauce,
        # scrolled down, was refused as "not this week's Gwp"). The week they last met.
        past = _matchup_week([MY_TEAM, team], state, day)
        if past and past < week:
            draft["week"], opponent = past, team
    if shown and opponent and shown != opponent and teams.players(league, opponent) and not draft.get("week"):
        state["matchup_shots"] = None
        outbox.send(f"The right side of that matchup is {shown}, not this week's {opponent}: "
                    "rosters and score unchanged.")
        return
    if draft.get("week") and week and draft["week"] != week:
        other_week(state, draft, opponent, week, outbox)
        return
    lines = []
    if draft.get("score") and week:
        games = _safe(nhl_client.games_on, day, default=[])
        # Before the day's first puck the score covers exactly the days before it;
        # after its last, the whole day once every player shown is done.
        through = (date if shifted  # the new week's score: none of its days yet
                   else day if not games or at < games[0].start
                   else date if date > day and day_shown_over(draft["rows"], players) else None)
        if through and weeks.week_of(through) != week:  # the week just played, every game over
            state["results"].setdefault(str(week), {"opponent": opponent})["yahoo_final"] = {
                "score": list(draft["score"]), "at": draft["at"]}
        state["live_score"] = {
            "week": week, "opponent": opponent, "at": draft["at"],
            "through": through.isoformat() if through else None,
            "score": list(draft["score"]), "projected": list(draft["projected"] or []),
            "goalies": [_goalie_points(mine), _goalie_points(theirs)],
        }
        if draft.get("projected"):  # Yahoo's first forecast of the week, kept for checking
            state["results"].setdefault(str(week), {"opponent": opponent}).setdefault("yahoo_first", {
                k: state["live_score"][k] for k in ("at", "through", "score", "projected")})
        _safe(archive_matchup, draft, week, opponent)
        line = f"Week {week} vs {opponent or '?'}: {draft['score'][0]:.2f} - {draft['score'][1]:.2f}"
        if draft.get("projected"):
            line += f" (Yahoo projects {draft['projected'][0]:.0f} - {draft['projected'][1]:.0f})"
        lines.append(line)

    registry = parse.registry()
    mine_ids = {p.id for p in players}
    found = parse.match_shown_names(mine, registry, mine_ids)
    if players and found.players and sum(p.id in mine_ids for p in found.players) < len(found.players) / 2:
        state["matchup_shots"] = None
        outbox.send("\n".join(lines + ["The left team doesn't look like yours, so no rosters were saved. "
                                        "Send your own matchup (your team is on the left)."]))
        return
    if not save and len(found.players) < max(roster_mod.MIN_PASTED, len(players) - 1):
        outbox.send("\n".join(lines + [f"Read {len(found.players)} of your players so far. Send the rest of "
                                        "the matchup screenshots, or /save to save just these."]))
        return
    state["matchup_shots"] = None
    learn_positions(found.players, found.tagged)
    before = {p.id for p in players}
    shown, kept = with_unseen(found.players, players)
    changes = roster_mod.replace(players, shown, found.tagged)
    lines.append("Your roster: " + ("; ".join(changes) if changes else "same as I had."))
    if kept:
        lines.append(kept_line(kept))
    lines += count_new_players(state, league, before, players, date)
    tag_lines = note_yahoo_tags(state, found, date)
    if opponent and theirs:
        found_them = parse.match_shown_names(theirs, registry, {p.id for p in teams.players(league, opponent)})
        learn_positions(found_them.players, found_them.tagged)
        lines += save_opponent(league, opponent, found_them.players, date)
        tag_lines += note_yahoo_tags(state, found_them, date)
        found.problems += found_them.problems
    lines += tag_lines
    if found.problems:
        lines.append("Couldn't place: " + "; ".join(found.problems))
    state["plan_check"] = True  # the score, or the plan if it changed, right after
    outbox.send("\n".join(lines))


UNSHOWN_KEPT = 2  # IR + IR+: rows a matchup's screenshots can leave out


def other_teams_lineup(players: list) -> None:
    """Another team's slots as read: their lineup slots are dropped (they're assumed to set
    their best lineup), but an IR or IR+ slot stays, as a player there can't score until he's
    moved back (2026-12-07: Pastasauce's Sherwood, shown in IR, was projected for 16.7 points)."""
    for p in players:
        if p.slot not in roster_mod.IR_SLOTS:
            p.slot = None


def save_opponent(league: dict, opponent: str, shown: list, date: dt.date) -> list[str]:
    """The opponent's side of a matchup screenshot. Yahoo's matchup view leaves out the IR
    and IR+ slots, so players it doesn't show are kept, up to those two: the bot had read
    every opponent's IR players as free agents (2026-11-01: Morrissey, Byram, Tippett, Faber
    weighed as IR stashes). Players shown that another team had came in a trade: whoever went
    the other way can't be told from here, so Nico is asked for the team page (2026-11-01:
    Viktorios showed Cooley and Dubois, Bottom three's; Bedard, gone to them, read as a free
    agent and was planned as an add). Returns what to tell Nico."""
    had = teams.players(league, opponent)
    owner = {p.id: t for t in league["teams"] if t != opponent for p in teams.players(league, t)}
    other_teams_lineup(shown)
    seen, had_ids = {p.id for p in shown}, {p.id for p in had}
    unseen = [p for p in had if p.id not in seen]
    # Hidden in IR slots: those not shown beyond the ones new players replaced (an add/drop
    # keeps the count), but none the transactions say were dropped (on waivers). With a
    # trade, sizes can change, so all of them, until the team page tells.
    traded = sorted({owner[p.id] for p in shown if p.id in owner})
    maybe = [p for p in unseen if str(p.id) not in league.get("waivers", {})]
    replaced = max(0, sum(p.id not in had_ids for p in shown) - (len(unseen) - len(maybe)))  # new, less known drops
    hidden = len(maybe) if traded else max(0, len(maybe) - replaced)
    kept = maybe[:hidden] if hidden <= UNSHOWN_KEPT else []
    teams.set_team(league, opponent, list(shown) + kept, date)
    new = [p.name for p in shown if p.id not in had_ids]
    gone = [p.name for p in unseen if p not in kept]
    changed = (f"new: {', '.join(new)}" if new else "") + ("; " if new and gone else "") + (
        f"gone: {', '.join(gone)}" if gone else "")
    lines = [f"{opponent}: " + (changed if had and changed else f"{len(shown)} players saved") + "."]
    if kept:
        lines.append(f"  Not shown, so kept (Yahoo's matchup leaves out IR slots): {', '.join(p.name for p in kept)}.")
    if traded:
        lines.append(f"  {', '.join(p.name for p in shown if p.id in owner)} came from {', '.join(traded)}: a trade? "
                     f"Send {opponent}'s team page so I know who went the other way.")
    return lines


def _whose(rows: list[dict], players: list, league: dict) -> str:
    """The team whose page these rows are when no /opp named it: the roster
    sharing at least half the players read, else mine (a page of my own
    team that the saved roster doesn't match, e.g. after many moves)."""
    shown = {p.id for p in parse.match_shown_names(rows, parse.registry()).players}
    rosters = {MY_TEAM: {p.id for p in players},
               **{t: {p["id"] for p in entry["players"]} for t, entry in league["teams"].items()}}
    best = max(rosters, key=lambda t: len(shown & rosters[t]))
    return best if shown and 2 * len(shown & rosters[best]) >= len(shown) else MY_TEAM


def finish_screenshots(state: dict, players: list, league: dict, outbox: Outbox, save: bool = False) -> None:
    """Save the screenshot draft once it looks like the whole roster (at most
    one player short of what I had), or on /save."""
    team = state["screenshots"]["team"]
    if not state["screenshots"].get("named", True):
        team = state["screenshots"]["team"] = _whose(state["screenshots"]["rows"], players, league)
    current = players if team == MY_TEAM else teams.players(league, team)
    found = parse.match_shown_names(state["screenshots"]["rows"], parse.registry(), {p.id for p in current})
    n = len(found.players)
    if n > roster_mod.MAX_PLAYERS:
        state["screenshots"] = None
        outbox.send(f"Those screenshots show {n} players, more than a roster holds; nothing saved. Send them again.")
        return
    if not save and n < max(roster_mod.MIN_PASTED, len(current) - 1):
        problems = "\nCouldn't place: " + "; ".join(found.problems) if found.problems else ""
        outbox.send(f"{team}: read {n} players so far ({', '.join(p.name for p in found.players)}). "
                    f"Send the rest of the screenshots, or /save to save just these.{problems}")
        return
    if team == MY_TEAM:
        apply_my_roster(found, state, players, league, outbox, keep_unseen=True)
    else:
        save_team(team, found, league, outbox, state)


def apply_add(players: list, rec: dict) -> None:
    """Done on an add/drop: your roster changes the same way, including the
    IR move that opened its spot (rec["ir"]: player id -> IR slot)."""
    known = roster_mod.lineup_known(players)
    roster_mod.apply_lineup(players, {int(pid): slot for pid, slot in rec.get("ir", {}).items()})
    if rec["drop"] is not None:
        players[:] = [p for p in players if p.id != rec["drop"]]
    if all(p.id != rec["add"]["id"] for p in players):
        slot = rec.get("add_slot") or (roster_mod.BENCH if known else None)  # an IR stash goes to his IR slot
        players.append(roster_mod.RosterPlayer(**{**rec["add"], "slot": slot}))


def opp_command(team_arg: str, paste: str, state: dict, league: dict, outbox: Outbox) -> None:
    """/opp [Team Name], with a team's Yahoo page pasted below it or in the
    next message. Without a name it's this week's opponent; in the playoffs
    the name also records who you're playing."""
    today = common.nhl_today()
    week = weeks.week_of(today) or (1 if today < weeks.week_span(1)[0] else None)
    names = {normalize_name(t): t for t in (*SCHEDULE, *league["teams"])}
    if team_arg:
        team = names.get(normalize_name(team_arg))
        if not team:
            outbox.send(f"No team called {team_arg!r}. Teams: {', '.join(sorted(names.values()))}")
            return
        if week and not weeks.opponent(week):
            state["opponents"][str(week)] = team
            state["week_requested"] = True  # the playoff week's plan, now its opponent is known
    else:
        team = current_opponent(state, week) if week else None
        if not team:
            outbox.send("Which team? Send /opp Team Name, with their Yahoo team page pasted below it.")
            return
    if paste.strip():
        update_team(team, paste, league, outbox, state)
    else:
        state["awaiting"] = team
        outbox.send(f"OK - now send screenshots of {team}'s Yahoo team page, or paste its text.")


def myteam_command(paste: str, state: dict, players: list, league: dict, outbox: Outbox) -> None:
    """/myteam, with your Yahoo team page pasted below it or in the next message."""
    if paste:
        update_my_roster(paste, state, players, league, outbox)
    else:
        state["awaiting"] = MY_TEAM
        outbox.send("OK - now send screenshots of your Yahoo team page, or paste its text "
                    "(or one player per line with the slot first: \"BN Nathan MacKinnon\").")


def update_my_roster(paste: str, state: dict, players: list, league: dict, outbox: Outbox) -> None:
    found = parse.find_players(paste, parse.registry())
    n = len(found.players)
    if not roster_mod.MIN_PASTED <= n <= roster_mod.MAX_PLAYERS:
        problems = "\nCouldn't place: " + "; ".join(found.problems) if found.problems else ""
        outbox.send(f"I found {n} players, but a roster has {roster_mod.MIN_PASTED}-{roster_mod.MAX_PLAYERS}. "
                    f"Your roster is unchanged: paste the whole team page.{problems}")
        return
    apply_my_roster(found, state, players, league, outbox)


def apply_my_roster(found: parse.Found, state: dict, players: list, league: dict, outbox: Outbox,
                    keep_unseen: bool = False) -> None:
    """Make my roster what Yahoo shows. `keep_unseen` (screenshots, which can
    miss a row): players they don't show are kept if they show fewer than I have."""
    learn_positions(found.players, found.tagged)
    before = {p.id for p in players}
    shown, kept = with_unseen(found.players, players) if keep_unseen else (found.players, [])
    changes = roster_mod.replace(players, shown, found.tagged)
    lines = [f"Roster saved: {len(shown)} players."] + (changes or ["Same as I had."])
    if kept:
        lines.append(kept_line(kept))
    lines += count_new_players(state, league, before, players, common.nhl_today())
    lines += note_yahoo_tags(state, found, nhl_date(dt.datetime.now(dt.timezone.utc)))
    if found.problems:
        lines.append("Couldn't place: " + "; ".join(found.problems))
    outbox.send("\n".join(lines) + "\n\n" + roster_mod.describe(players))


def kept_line(kept: list[str]) -> str:
    them = "him" if len(kept) == 1 else "them"
    return (f"Not in these screenshots, so kept: {', '.join(kept)}. If you dropped {them}, send League > "
            f"Transactions screenshots; if {'he was' if len(kept) == 1 else 'they were'} never yours, "
            f"send /notmine {kept[0].split()[-1]}.")


def with_unseen(shown: list, players: list) -> tuple[list, list[str]]:
    """Screenshots that show fewer players than I have most likely missed a
    row (a bench goalie below the fold): keep my players they don't show, as
    they were. A real drop comes with an add, a Transactions row or a Done tap.
    Returns (the roster to save, names kept)."""
    seen = {p.id for p in shown}
    unseen = [p for p in players if p.id not in seen]
    if len(shown) >= len(players) or not unseen:
        return shown, []
    kept = [roster_mod.RosterPlayer(p.id, p.name, p.team, list(p.positions), p.slot) for p in unseen]
    return list(shown) + kept, [p.name for p in unseen]


def count_new_players(state: dict, league: dict, before: set[int], players: list, date: dt.date) -> list[str]:
    """Players new on my roster since `before` (ids) were added, so they count
    against the add budget, unless another team had them: then it was likely
    a trade, which costs no add. Either way they're off that team now.
    Returns what to tell Nico."""
    if not before:
        return []  # the first roster I see: nothing was added
    new = [p for p in players if p.id not in before]
    if len(new) > MAX_NEW_AS_ADDS:
        return [f"{len(new)} players are new to me, too many to be adds, so none were counted. To count "
                "the adds among them, send your League > Transactions screenshots."]
    owner = {p.id: t for t in league["teams"] for p in teams.players(league, t)}
    counted, traded, back = [], [], []
    for p in new:
        last_mine = state["seen_mine"].get(str(p.id))
        if last_mine and (date - dt.date.fromisoformat(last_mine)).days <= SEEN_MINE_DAYS:
            back.append(p.name)  # a correction: the bot had lost him, he never left
        elif p.id in owner:
            teams.remove_player(league, owner[p.id], p.id)
            traded.append(f"{p.name} ({owner[p.id]})")
        elif gm_state.record_add(state, p.id, p.name, date, "roster"):
            counted.append(p.name)
    lines = []
    if counted:
        lines.append(f"Counted as adds: {', '.join(counted)} ({MAX_ADDS_PER_SEASON - len(state['adds'])} left).")
    if back:
        lines.append(f"Back on your roster, not counted as adds (yours within {SEEN_MINE_DAYS} days): "
                     f"{', '.join(back)}.")
    if traded:
        lines.append(f"Not counted as adds, since another team had them (a trade?): {', '.join(traded)}. "
                     "If one was an add, send your League > Transactions screenshots.")
    return lines


def update_team(team: str, paste: str, league: dict, outbox: Outbox, state: dict | None = None) -> None:
    found = parse.find_players(paste, parse.registry())
    if not found.players:
        outbox.send(f"I couldn't find any players in that. {team}'s roster is unchanged.")
        return
    save_team(team, found, league, outbox, state)


def save_team(team: str, found: parse.Found, league: dict, outbox: Outbox, state: dict | None = None) -> None:
    learn_positions(found.players, found.tagged)
    other_teams_lineup(found.players)
    before = teams.players(league, team) if team in league["teams"] else []
    owner = {p.id: t for t in league["teams"] if t != team for p in teams.players(league, t)}
    teams.set_team(league, team, found.players, common.nhl_today())
    lines = [f"{team}: {len(found.players)} players saved."]
    lines += [f"  {p.name} ({p.team}, {'/'.join(p.positions)})" for p in found.players]
    lines += traded_back(team, before, found.players, owner, league)
    if state is not None:
        lines += note_yahoo_tags(state, found, nhl_date(dt.datetime.now(dt.timezone.utc)))
    if found.problems:
        lines.append("Couldn't place: " + "; ".join(found.problems))
    lines.append("Send /week for the updated forecast.")
    outbox.send("\n".join(lines))


def traded_back(team: str, before: list, shown: list, owner: dict, league: dict) -> list[str]:
    """A team page that shows players another team had (and only one other team) and lacks
    some of its own was most likely a trade: the players gone went to that team, not to the
    free agents (2026-10-28: Viktorios's page showed Matthew Tkachuk, Bellova's, without
    Sidney Crosby, who read as a free agent). Returns what to tell Nico."""
    shown_ids = {p.id for p in shown}
    came_from = {owner[p.id] for p in shown if p.id in owner}
    gone = [p for p in before if p.id not in shown_ids]
    if len(came_from) != 1 or not gone:
        return []
    other = came_from.pop()
    for p in gone:
        teams.add_player(league, other, p)
    got = [p.name for p in shown if owner.get(p.id) == other]
    return [f"A trade with {other}? {', '.join(got)} came from them, so {', '.join(p.name for p in gone)} "
            f"went to them, not to the free agents."]


def taken_command(text: str, league: dict, outbox: Outbox) -> None:
    found = parse.find_players(text.replace(",", "\n"), parse.registry())
    if not found.players:
        outbox.send("Who? Send /taken followed by the player's name.")
        return
    teams.mark_taken(league, [p.id for p in found.players])
    outbox.send("Noted, not a free agent: " + ", ".join(p.name for p in found.players))


def why_command(text: str, outbox: Outbox) -> None:
    """/why Name (or /why Add for Drop): the latest plan's Board on him, so the
    answer is what the plan computed, not a new run."""
    query = " ".join(text.split())
    if not query:
        outbox.send("Who? Send /why followed by a name (or /why Pospisil for Larsson).")
        return
    outbox.send(messages.why_text(board.load(), query))


def notmine_command(text: str, state: dict, players: list, outbox: Outbox) -> None:
    """/notmine Name: a player the bot put on my roster by mistake (a misread
    screenshot). Off the roster, and an add counted for him is undone; no
    waivers, since nobody dropped him."""
    if not text.strip():
        outbox.send("Who? Send /notmine followed by the player's name.")
        return
    mine = {p.id: p.name for p in players}
    ids = _named_mine(text, players)
    if not ids:
        outbox.send(f"{text.strip()}: not on the roster I have. Send /roster to see it.")
        return
    players[:] = [p for p in players if p.id not in ids]
    undone = [a for a in state["adds"] if a["id"] in ids]
    state["adds"] = [a for a in state["adds"] if a["id"] not in ids]
    for pid in ids:
        common.forget_mine(state, pid)
    line = f"Removed from your roster: {', '.join(mine[pid] for pid in ids)}."
    if undone:
        line += f" Add{'s' if len(undone) > 1 else ''} undone: {MAX_ADDS_PER_SEASON - len(state['adds'])} left."
    outbox.send(line)


def _named_mine(text: str, players: list) -> list[int]:
    """My players named in `text`: by full name, else by last name."""
    words = " " + " ".join(normalize_text(text.replace(",", " ")).split()) + " "
    mine = {p.id: p.name for p in players}
    full = [pid for pid, name in mine.items() if f" {normalize_name(name)} " in words]
    return full or [pid for pid, name in mine.items() if f" {normalize_name(name).split()[-1]} " in words]


def tag_command(status: str, text: str, state: dict, players: list, outbox: Outbox) -> None:
    """/dtd Name, /out Name: Yahoo's injury tag on a player of mine that DFO's
    chart doesn't show yet, read as DFO's status would be (engine/availability.py)
    until his team has played or DFO lists him (common.team_lines). /healthy Name
    clears it. Then the plan is checked again."""
    if not text.strip():
        outbox.send(f"Who? Send /{status} followed by the player's name.")
        return
    named = {p.id: p for p in players if p.id in _named_mine(text, players)}
    if not named:
        outbox.send(f"{text.strip()}: not on the roster I have. Send /roster to see it.")
        return
    tags = state.setdefault("injury_tags", {})
    date = nhl_date(dt.datetime.now(dt.timezone.utc))
    lines = []
    for p in named.values():
        if status == "healthy":
            had = tags.pop(str(p.id), None)
            lines.append(f"{p.name}: your tag cleared, DailyFaceoff's status stands." if had
                         else f"{p.name} had no tag from you: DailyFaceoff's status stands.")
            continue
        tags[str(p.id)] = {"name": p.name, "team": p.team, "status": status, "date": date.isoformat()}
        lines.append(f"{p.name}: {common.TAG_STATUS[status]}, from you, until {p.team} play next or "
                     f"DailyFaceoff lists him (its news wins). /healthy {p.name.split()[-1]} to undo.")
    outbox.send("\n".join(lines) + "\nChecking the plan with it.")
    state["plan_check"] = True


# Yahoo's tags, as the injury status they stand for (engine/availability.py). "NA" (not
# active: the minors) is none of DFO's statuses, so it's left to DFO's chart. Yahoo's IR
# tags read as DFO's "ir", not "out" (2026-12-18: Samuelsson, IR in Yahoo, was read as O,
# so only IR+ looked open to him and the bot called a Rakell IR+ stash impossible).
YAHOO_TAG_STATUS = {"DTD": "dtd", "O": "out", "IR": "ir", "IR-LT": "ir", "IR-NR": "ir", "SUSP": "out"}


def note_yahoo_tags(state: dict, found: parse.Found, date: dt.date) -> list[str]:
    """Yahoo's injury tags on the players a screenshot or pasted page showed (roadmap
    item 10): each goes into state["injury_tags"] as /dtd and /out would put it, from
    Yahoo. A player shown without one loses a tag Yahoo gave him earlier; tags Nico set
    himself stay until /healthy or they lapse. Returns what changed, to tell Nico."""
    tags = state.setdefault("injury_tags", {})
    lines = []
    for p in found.players:
        status = YAHOO_TAG_STATUS.get(found.injury.get(p.id) or "")
        had = tags.get(str(p.id))
        if status:
            if not had or had.get("source") == "yahoo" or had["status"] != status:
                if not had or had["status"] != status:
                    lines.append(f"{p.name}: {common.TAG_STATUS[status]}, from Yahoo.")
                tags[str(p.id)] = {"name": p.name, "team": p.team, "status": status, "date": date.isoformat(),
                                   "source": "yahoo"}
        elif had and had.get("source") == "yahoo":
            del tags[str(p.id)]
            lines.append(f"{p.name}: no longer tagged in Yahoo.")
    return lines


def _warn_other_chat(sender: str, chat_id: str, token: str) -> None:
    """Say why a message went unanswered. Actions logs are public, so only the
    last digits of each ID are shown."""
    hint = " - that's the bot's own ID, not yours" if chat_id == token.split(":")[0] else ""
    logger.warning("Ignored a message from chat ...%s: TELEGRAM_CHAT_ID is ...%s%s",
                   sender[-3:], chat_id[-3:], hint)
