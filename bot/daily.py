"""The evening briefing (a diff against Yahoo's Start Active), /trade, following NHL trades,
and the daily data check.
"""
from __future__ import annotations

import datetime as dt
import logging


from clients import dfo_lines, goalie_client, health, nhl_client
from config.league import (MY_TEAM, PLAYOFF_WEEKS, TRADE_DEADLINE)
from engine import addprice, briefing, ir, season, trade
from league import draft, positions, teams, weeks
from league import roster as roster_mod
from model import context
from bot import board, common, messages
from bot.common import NHL_TIME, Outbox, _safe, free_agents

logger = logging.getLogger(__name__)

def sync_teams(players: list, league: dict | None = None) -> None:
    """Follow trades: take each player's current NHL team, mine and every other
    team's (2026-11-01: Hellebuyck, traded to NJ, was still projected on WPG's schedule)."""
    team_of = {p["id"]: p["team"] for p in nhl_client.current_rosters()}
    for p in players:
        p.team = team_of.get(p.id, p.team)
    for entry in (league or {}).get("teams", {}).values():
        for p in entry["players"]:
            p["team"] = team_of.get(p["id"], p["team"])


def sync_positions(players: list, league: dict, known: dict[int, list[str]] | None = None) -> list[str]:
    """Yahoo's position eligibility, as last shown (state/positions.json), on every
    saved roster: a roster keeps the positions it was saved with, so one saved
    before a screenshot showed more never learned them (2026-11-25: Bellova's
    Granlund saved as C only, Yahoo C,LW, benched behind two Cs in every
    projection; 17 points of theirs and 13 points of my win% missing until a matchup
    screenshot re-saved them). Returns "Name C -> C/LW" for each change."""
    known = positions.load() if known is None else known
    changed = []
    for p in players:
        if (pos := known.get(p.id)) and pos != p.positions:
            changed.append(f"{p.name} {'/'.join(p.positions)} -> {'/'.join(pos)}")
            p.positions = list(pos)
    for entry in league.get("teams", {}).values():
        for p in entry["players"]:
            if (pos := known.get(p["id"])) and pos != p.get("positions"):
                changed.append(f"{p['name']} {'/'.join(p.get('positions') or [])} -> {'/'.join(pos)}")
                p["positions"] = list(pos)
    if changed:
        logger.info("Yahoo positions onto saved rosters: %s", "; ".join(changed))
    return changed


def briefing_step(state: dict, players: list, now: dt.datetime, force: bool, outbox: Outbox,
                  build_context=context.build) -> None:
    date = now.astimezone(NHL_TIME).date()
    games = nhl_client.games_on(date)
    if not games or not roster_mod.active(players):
        return
    key = date.isoformat()
    record = state["briefings"].get(key)
    if not force:
        if now < briefing.briefing_due(date, games[0].start) or briefing.quiet(now):
            return
        if now >= games[-1].start or (record and record["updates"] >= 1):
            return
        if record is None and briefing.briefing_closed(now, date):
            logger.info("Briefing window for %s closed before any run reached it", key)
            return

    ctx = build_context(date)
    team_lines = common.team_lines({p.team for p in players}, state, date)  # with /dtd, /out tags
    starters = _safe(goalie_client.get_starters, date, default={})
    result = briefing.plan(players, ctx, date, games, team_lines, starters, now)
    ir_note = _new_ir_note(state, players, ctx, team_lines)

    if record is None:
        message_text = briefing.start_active_text(result)  # one line when Start Active is fine
        state["briefings"][key] = {"sent": True, "recommended": result.optimal, "updates": 0}
    else:
        baseline = {int(pid): slot for pid, slot in record["recommended"].items()}
        worth_sending = result.value_of(result.optimal) - result.value_of(baseline) >= briefing.UPDATE_GAIN
        message_text = briefing.text(result, update_of=baseline) if worth_sending else None
        if worth_sending:
            record["recommended"] = result.optimal
            record["updates"] += 1

    if not message_text:
        logger.info("Lineup for %s already optimal (gain %.2f); nothing sent", key, result.gain)
        if ir_note:
            outbox.send(ir_note)
        return
    if ir_note:
        message_text += "\n\n" + ir_note
    rec_id = f"lineup-{key}-{now:%H%M}"
    message_id = outbox.send(message_text, [("Done", f"done:{rec_id}"), ("Skip", f"skip:{rec_id}")])
    state["pending"][rec_id] = {"type": "lineup", "date": key, "assignment": result.optimal, "message_id": message_id}


def _new_ir_note(state: dict, players: list, ctx, team_lines: dict) -> str:
    """The IR lines the briefing hasn't said yet (each IR move or return once,
    while it stays true; the weekly plan repeats them all)."""
    ir_moves, back = ir.moves(players, team_lines), ir.returning(players, team_lines)
    keys = {f"{m.player.id}:{m.slot}": m for m in ir_moves} | {f"{p.id}:back": p for p in back}
    new = [k for k in keys if k not in state["ir_noted"]]
    state["ir_noted"] = sorted(keys)
    if not new:
        return ""
    cuts = {a["back"]: a["drop_name"] for a in (state.get("plan") or {}).get("activations", [])}
    return ir.text([m for k, m in keys.items() if k in new and isinstance(m, ir.IrMove)],
                   [p for k, p in keys.items() if k in new and not isinstance(p, ir.IrMove)], cuts)


def add_price() -> addprice.AddPrice | None:
    """The latest plan run's add price (state/board.json): it moves only when
    adds are made or saved, so the last Board's stands."""
    price = ((board.load() or {}).get("header") or {}).get("price")
    return addprice.AddPrice(**price) if price else None


def trade_step(state: dict, players: list, league: dict, now: dt.datetime, outbox: Outbox,
               build_context=context.build) -> None:
    """Answer /trade: both teams' points per week before and after, or with
    no players named, the trades worth proposing."""
    request, state["trade_request"] = state["trade_request"], None
    if request is None:
        return
    date = now.astimezone(NHL_TIME).date()
    if date > TRADE_DEADLINE:
        outbox.send(f"The trade deadline was {TRADE_DEADLINE:%d %b}.")
        return
    others = {t: teams.players(league, t) for t in league["teams"]}
    parsed = trade.resolve(request, MY_TEAM, {MY_TEAM: players, **others}) if request else None
    if isinstance(parsed, str):
        outbox.send(parsed)
        return
    schedule = {d: nhl_client.games_on(d) for d in trade.horizon(date) if weeks.week_of(d)}
    if not schedule:
        outbox.send("No regular-season games left to judge a trade on.")
        return
    lines = common.team_lines(nhl_client.current_teams(), state, date)
    pool, ctx, rounds, price = free_agents(players, league), build_context(date), draft.rounds(), add_price()
    if parsed is None:
        outbox.send(trade.suggestions_text(trade.suggest(players, others, pool, ctx, schedule, lines, {}, rounds,
                                                         price)))
        return
    give, get, partner = parsed
    result = trade.evaluate(players, others[partner], partner, give, get, pool, ctx, schedule, lines, {}, rounds,
                            price)
    note = ""
    updated = teams.updated(league, partner)
    if updated and (date - dt.date.fromisoformat(updated)).days >= 1:
        note = (f"\n{partner}'s roster is from {dt.date.fromisoformat(updated):%d %b}: "
                "send League > Transactions screenshots (or /opp with their page) if it has changed.")
    outbox.send(trade.text(result) + note)


# The trade market goes out once a week, on Tuesday from noon local (after Monday's
# plan and result, before the week's trade talk), until the trade deadline.
MARKET_DAY, MARKET_TIME = 1, dt.time(12, 0)


def market_due(state: dict, now: dt.datetime) -> bool:
    local = now.astimezone(briefing.LOCAL)
    date = now.astimezone(NHL_TIME).date()
    week = weeks.week_of(date)
    return (week is not None and date <= TRADE_DEADLINE and local.weekday() == MARKET_DAY
            and local.time() >= MARKET_TIME and not briefing.quiet(now)
            and (state.get("trade_market") or {}).get("sent_week") != week)


def trade_market_step(state: dict, players: list, league: dict, now: dt.datetime, outbox: Outbox,
                      build_context=context.build, force: bool = False) -> None:
    """The week's trade market (engine/trade.market): the trades worth proposing, who to sell
    high and buy low, each with his playoff games. Sent once a week (`market_due`), kept in
    the ledger (state["trade_market"]: the latest for the dashboard, every suggestion in `log`).
    /market (`state["market_request"]`) sends it now; Tuesday's then waits for next week."""
    requested, state["market_request"] = state.get("market_request", False), False
    date = now.astimezone(NHL_TIME).date()
    if requested and date > TRADE_DEADLINE:
        outbox.send(f"The trade deadline was {TRADE_DEADLINE:%d %b}.")
        return
    if not (force or requested or market_due(state, now)):
        return
    week = weeks.week_of(date)
    others = {t: teams.players(league, t) for t in league["teams"] if t != MY_TEAM}
    schedule = {d: nhl_client.games_on(d) for d in trade.horizon(date) if weeks.week_of(d)}
    playoffs = {d: nhl_client.games_on(d) for w in PLAYOFF_WEEKS for d in weeks.days(w)}
    lines = common.team_lines(nhl_client.current_teams(), state, date)
    pool, ctx = free_agents(players, league), build_context(date)
    rounds, price = draft.rounds(), add_price()
    m = trade.market(players, others, pool, ctx, schedule, lines, rounds, price, playoffs, MY_TEAM)
    m["playoff_swaps"] = _safe(playoff_swaps, state, players, others, pool, ctx, schedule, playoffs, lines,
                               rounds, price, week) or []
    m |= {"week": week, "at": now.isoformat(timespec="minutes"), "deadline": TRADE_DEADLINE.isoformat(),
          "rosters_through": (through := teams.moves_through(league)) and through.isoformat()}
    entry = state.setdefault("trade_market", {})
    entry["latest"], entry["sent_week"] = m, week
    entry.setdefault("log", []).extend({"week": week, "date": date.isoformat(), "partner": t["partner"],
                                        "give": [p["name"] for p in t["give"]], "get": [p["name"] for p in t["get"]],
                                        "me": t["me"], "them": t["them"]} for t in m["trades"])
    outbox.send(messages.trade_market_text(m, date), html=True)


# A playoff swap is listed when it adds this much to my expected share of the prize pool (a judgment
# call: 0.5 pts of the pool, a sixth of what winning this week adds on 20 Dec).
SWAP_MIN_POOL = 0.005
SWAP_LIST = 3


def playoff_swaps(state: dict, players: list, others: dict, pool: list, ctx, schedule, playoffs, lines, rounds,
                  price, week: int) -> list[dict]:
    """Equal value now, more games in the fantasy playoffs (`trade.playoff_swaps`), each read in the
    prize pool (`season.prize_change`: the next weeks' change every regular week left, the playoff
    change each playoff week) with the latest plan run's strengths (the Board) and the standings.
    Tested: a schedule edge seen at the deadline comes true in full (`scripts/check_playoff_schedule.py`)."""
    strengths = (((board.load() or {}).get("header") or {}).get("season") or {}).get("strengths")
    if not strengths:
        return []
    strengths = {t: tuple(v) for t, v in strengths.items()}
    standings = (state.get("standings") or {}).get("teams")
    out = []
    for s in trade.playoff_swaps(players, others, pool, ctx, schedule, playoffs, lines, rounds, price):
        worth = season.prize_change(strengths, MY_TEAM, week, 0.5, s["me"], (s["me_playoffs"],) * len(PLAYOFF_WEEKS),
                                    standings)
        if worth and worth["prize"] >= SWAP_MIN_POOL:
            out.append(s | {"pool": round(worth["prize"], 4), "title": round(worth["title"], 4),
                            "playoffs": round(worth["playoffs"], 4)})
    return sorted(out, key=lambda s: -s["pool"])[:SWAP_LIST]


def alert_health(state: dict, outbox: Outbox, now: dt.datetime) -> None:
    """Say which data sources had trouble this run, once a day per source."""
    today = now.date().isoformat()
    new = {s: d for s, d in health.problems().items() if state["health_alerts"].get(s) != today}
    if not new:
        return
    for source in new:
        state["health_alerts"][source] = today
    outbox.send("Data check:\n" + "\n".join(health.describe(s, d) for s, d in new.items()))
