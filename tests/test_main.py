import dataclasses
import datetime as dt
import json

import pytest
import requests

import main
from bot import common, daily, ingest, weekly
from clients import goalie_client, nhl_client, screenshot
from config.settings import load_settings
from engine import addprice, matchup, report
from league import parse, teams, weeks
from league.roster import RosterPlayer, active
from notify import charts, snapshot, telegram
from state import gm_state, repairs

NOW = dt.datetime(2026, 10, 1, 12, tzinfo=dt.timezone.utc)
REAL_RELAYED = telegram.get_relayed_updates


def _setup(monkeypatch, tmp_path, updates):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent, handled = [], []
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: updates)
    monkeypatch.setattr(telegram, "send_message", lambda *a, **k: sent.append(a[2]) or 1)
    monkeypatch.setattr(telegram, "mark_handled", lambda token, chat, mid, label: handled.append(label))
    monkeypatch.setattr(telegram, "answer_callback", lambda *a: None)
    settings = load_settings()
    state = gm_state.load(tmp_path / "state.json")
    state["pending"]["lineup-2026-11-10-2100"] = {
        "type": "lineup", "date": "2026-11-10", "assignment": {"1": "BN", "2": "C"}, "message_id": 7,
    }
    players = [RosterPlayer(1, "A", "BOS", ["C"], "C"), RosterPlayer(2, "B", "TOR", ["C"], "BN")]
    return settings, state, players, sent, handled


def _tap(data, chat_id=42, update_id=5):
    return {"update_id": update_id, "callback_query": {
        "id": "cb", "data": data, "message": {"message_id": 7, "chat": {"id": chat_id}}}}


def test_done_applies_the_recommended_lineup(monkeypatch, tmp_path):
    settings, state, players, _, handled = _setup(monkeypatch, tmp_path, [_tap("done:lineup-2026-11-10-2100")])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.slot for p in players] == ["BN", "C"]
    assert state["pending"] == {}
    assert state["decisions"][0]["decision"] == "done"
    assert state["telegram_offset"] == 6
    assert handled == ["Recorded: Done"]


def test_skip_leaves_the_roster_alone(monkeypatch, tmp_path):
    settings, state, players, _, handled = _setup(monkeypatch, tmp_path, [_tap("skip:lineup-2026-11-10-2100")])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.slot for p in players] == ["C", "BN"]
    assert handled == ["Recorded: Skipped"]


def test_taps_from_other_chats_are_ignored(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("done:lineup-2026-11-10-2100", chat_id=999)])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.slot for p in players] == ["C", "BN"]
    assert "lineup-2026-11-10-2100" in state["pending"]


def test_chat_id_secret_is_whitespace_tolerant(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/start"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    monkeypatch.setenv("TELEGRAM_CHAT_ID", " 42\n")
    settings = load_settings()
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert sent == [ingest.HELP]


def test_messages_from_other_chats_are_logged(monkeypatch, tmp_path, caplog):
    message = {"update_id": 9, "message": {"chat": {"id": 999}, "text": "/start"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert sent == []
    assert "chat ...999: TELEGRAM_CHAT_ID is ...42" in caplog.text


def test_roster_command_replies_with_the_roster(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/roster"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert "A (BOS, C)" in sent[0] and "/myteam" in sent[0]


def _relay(monkeypatch, updates, dispatch_error=None):
    monkeypatch.setenv("RELAY_URL", "https://relay.example/")
    monkeypatch.setenv("RELAY_TOKEN", "r")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "w")
    calls = []

    def relayed(url, token, offset):
        calls.append((url, token, offset))
        return updates, dispatch_error
    monkeypatch.setattr(telegram, "get_relayed_updates", relayed)
    return calls


def test_relay_replaces_polling_when_configured(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/help"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    calls = _relay(monkeypatch, [message])
    settings = load_settings()
    assert ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings)) is None
    assert calls == [("https://relay.example", "r", 0)]
    assert sent == [ingest.HELP]
    assert state["telegram_offset"] == 10


def test_relay_dispatch_errors_alert_once_a_day(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    _relay(monkeypatch, [], dispatch_error="GitHub 401: Bad credentials")
    settings = load_settings()
    outbox = common.Outbox(settings)
    for _ in range(2):
        problem = ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, outbox)
        ingest.report_relay(problem, state, outbox, NOW)
    assert len(sent) == 1 and "GitHub 401" in sent[0]



def _response(status, body=None):
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode() if body is not None else b""
    return resp


def test_a_relay_blip_is_tried_again(monkeypatch):
    """2026-11-04: one 500 from the relay's /updates failed a whole run."""
    answers = [_response(500), _response(200, {"ok": True, "result": [{"update_id": 3}]})]
    monkeypatch.setattr(telegram.requests, "post", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)
    assert telegram.get_relayed_updates("https://relay.example", "r", 0) == ([{"update_id": 3}], None)


def test_a_relay_refusal_is_not_tried_again(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram.requests, "post", lambda *a, **k: calls.append(1) or _response(403))
    with pytest.raises(requests.HTTPError):
        telegram.get_relayed_updates("https://relay.example", "r", 0)
    assert len(calls) == 1


def test_a_relay_that_stays_down_is_a_relay_alert_not_a_failed_run(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    _relay(monkeypatch, [])
    monkeypatch.setattr(telegram.requests, "post",
                        lambda *a, **k: _response(500, {"ok": False, "error": "D1_ERROR: Network connection lost."}))
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)
    monkeypatch.setattr(telegram, "get_relayed_updates", REAL_RELAYED)
    settings = load_settings()
    outbox = common.Outbox(settings)
    state["telegram_offset"] = 7
    for _ in range(2):
        problem = ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, outbox)
        ingest.report_relay(problem, state, outbox, NOW)
    assert state["telegram_offset"] == 7  # nothing acknowledged: the relay keeps it
    assert sent == ["Instant replies are down: the relay can't be read (HTTP 500: D1_ERROR: Network "
                    "connection lost., 3 tries), so your messages and taps wait until it's back; it keeps them all."]

def _webhook(monkeypatch, info):
    calls = []
    monkeypatch.setattr(telegram, "webhook_info", lambda token: info)
    monkeypatch.setattr(telegram, "set_webhook", lambda token, url, secret: calls.append(("set", url, secret)))
    monkeypatch.setattr(telegram, "delete_webhook", lambda token: calls.append(("delete",)))
    return calls



def test_webhook_follows_the_relay_setting(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [])
    _relay(monkeypatch, [])
    calls = _webhook(monkeypatch, {"url": ""})
    assert ingest.sync_webhook(load_settings(), NOW) is None
    assert calls == [("set", "https://relay.example/telegram", "w")]

    monkeypatch.delenv("RELAY_URL")
    calls = _webhook(monkeypatch, {"url": "https://relay.example/telegram"})
    ingest.sync_webhook(load_settings(), NOW)
    assert calls == [("delete",)]


def test_webhook_backlog_with_a_recent_error_is_a_problem(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [])
    _relay(monkeypatch, [])
    info = {"url": "https://relay.example/telegram", "pending_update_count": 2,
            "last_error_date": int(NOW.timestamp()) - 60, "last_error_message": "Connection timed out"}
    calls = _webhook(monkeypatch, info)
    assert "Connection timed out" in ingest.sync_webhook(load_settings(), NOW)
    assert calls == []

    info["last_error_date"] -= 7200  # an old error with a fresh message in flight is fine
    assert ingest.sync_webhook(load_settings(), NOW) is None


REGISTRY = [{"id": 10, "name": "Nick Suzuki", "team": "MTL", "position": "C"},
            {"id": 11, "name": "Joey Daccord", "team": "SEA", "position": "G"}]


def _message(text, update_id=9):
    return {"update_id": update_id, "message": {"chat": {"id": 42}, "text": text}}


def test_opp_then_paste_updates_this_weeks_opponent(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(
        monkeypatch, tmp_path, [_message("/opp", 9), _message("Nick SuzukiPlayer NoteMTL - C", 10)])
    monkeypatch.setattr(parse, "registry", lambda: REGISTRY)
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 1))
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [p["name"] for p in league["teams"]["Bahelin Boys"]["players"]] == ["Nick Suzuki"]
    assert state["awaiting"] is None
    assert "Bahelin Boys: 1 players saved" in sent[1]


def test_opp_with_a_team_name_in_the_playoffs_records_the_opponent(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(
        monkeypatch, tmp_path, [_message("/opp vantaa\nNick Suzuki (MTL - C)")])
    monkeypatch.setattr(parse, "registry", lambda: REGISTRY)
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2027, 3, 16))
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert state["opponents"] == {"24": "Vantaa"}
    assert "Vantaa" in league["teams"]
    assert state["week_requested"]  # the playoff week's plan follows


def test_taken_removes_a_player_from_the_free_agents(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [_message("/taken Joey Daccord")])
    monkeypatch.setattr(parse, "registry", lambda: REGISTRY)
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert league["taken"] == [11]


def test_done_on_an_add_swaps_the_players(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("done:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-01", "drop": 2, "message_id": 7,
                                 "add": {"id": 11, "name": "Joey Daccord", "team": "SEA", "positions": ["G"],
                                         "slot": None}}
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [(p.id, p.slot) for p in players] == [(1, "C"), (11, "BN")]
    assert state["decisions"][0]["type"] == "add"


def test_weekly_plan_waits_for_noon_on_the_weeks_first_day(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    morning = dt.datetime(2026, 10, 5, 7, tzinfo=dt.timezone.utc)  # 10:00 Helsinki
    weekly.weekly_step(state, players, {"teams": {}, "taken": []}, morning, False, common.Outbox(settings),
                     build_context=lambda d: 1 / 0)
    assert state["weeks"] == {} and sent == []


def test_the_daily_plan_goes_out_in_the_half_hour_before_yahoos_day_turns(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    runs = []
    monkeypatch.setattr(weekly, "run_plan", lambda *a: runs.append(a[-1]))
    utc = dt.timezone.utc
    # Tue 27 Oct: midnight Pacific (PDT) is 07:00 UTC, 09:00 Helsinki.
    assert not weekly.daily_plan_due(state, dt.datetime(2026, 10, 28, 6, 29, tzinfo=utc))
    assert weekly.daily_plan_due(state, dt.datetime(2026, 10, 28, 6, 30, tzinfo=utc))
    assert weekly.daily_plan_due(state, dt.datetime(2026, 10, 28, 6, 59, tzinfo=utc))
    assert not weekly.daily_plan_due(state, dt.datetime(2026, 10, 28, 7, 0, tzinfo=utc))  # Yahoo's new day
    # From Sun 1 Nov, Pacific standard time: 08:00 UTC, 10:00 Helsinki.
    assert not weekly.daily_plan_due(state, dt.datetime(2026, 11, 4, 7, 15, tzinfo=utc))
    assert weekly.daily_plan_due(state, dt.datetime(2026, 11, 4, 7, 45, tzinfo=utc))

    at = dt.datetime(2026, 10, 28, 6, 35, tzinfo=utc)  # Wed 09:35 Helsinki, before noon's plan
    for minutes in (0, 15):
        weekly.weekly_step(state, players, {"teams": {}, "taken": []}, at + dt.timedelta(minutes=minutes), False,
                           common.Outbox(settings), build_context=lambda d: 1 / 0)
    assert runs == ["full"] and state["daily_plan"] == "2026-10-27"
    assert "midweek" in state["weeks"]["5"]  # noon's mid-week plan has gone out with it


def test_market_command_asks_for_the_trade_market_on_this_run(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/market"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert state["market_request"] is True and sent == []


def test_trade_command_is_judged_later_in_the_run(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/trade B for Nobody"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert state["trade_request"] == "B for Nobody"
    daily.trade_step(state, players, league, NOW, common.Outbox(settings))
    assert sent == ["No rostered player called 'Nobody'."]
    assert state["trade_request"] is None


def _roster_paste(n):
    return "\n".join(f"BN\tPlayer {NAMES[i]}" for i in range(n))


NAMES = [f"{c}son" for c in "ABCDEFGHIJKLMNOPQ"]
ROSTER_REGISTRY = [{"id": 100 + i, "name": f"Player {NAMES[i]}", "team": "BOS", "position": "C"} for i in range(17)]


def test_myteam_then_paste_replaces_my_roster(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(
        monkeypatch, tmp_path, [_message("/myteam", 9), _message(_roster_paste(12), 10)])
    monkeypatch.setattr(parse, "registry", lambda: ROSTER_REGISTRY)
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.id for p in players] == list(range(100, 112))
    assert state["awaiting"] is None
    assert sent[1].startswith("Roster saved: 12 players.\nAdded: Player Ason")
    assert "Dropped: A, B" in sent[1]


def test_myteam_rejects_a_partial_paste(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [_message("/myteam\n" + _roster_paste(3))])
    monkeypatch.setattr(parse, "registry", lambda: ROSTER_REGISTRY)
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.id for p in players] == [1, 2]
    assert "Your roster is unchanged" in sent[0]


def test_no_first_briefing_after_the_window_closes(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    game = nhl_client.ScheduledGame(1, dt.datetime(2026, 10, 1, 23, tzinfo=dt.timezone.utc), "TOR", "BOS")
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [game])
    late = dt.datetime(2026, 10, 1, 17, 35, tzinfo=dt.timezone.utc)  # 20:35 Helsinki
    daily.briefing_step(state, players, late, False, common.Outbox(settings), build_context=lambda d: 1 / 0)
    assert state["briefings"] == {} and sent == []


SHOT_NAMES = ["Ason", "Bson", "Cson", "Dson", "Eson", "Fson", "Gson", "Hson", "Ison", "Json", "Kson", "Lson"]
SHOT_REGISTRY = [{"id": 200 + i, "name": f"Paul {n}", "team": "BOS", "position": "C"} for i, n in enumerate(SHOT_NAMES)]
SHOTS = {"top": [{"slot": s, "name": f"P. {n.upper()}", "team": "BOS", "positions": ["C"]}
                 for n, s in zip(SHOT_NAMES[:8], ["C", "C", "LW", "LW", "RW", "RW", "D", "D"])],
         "bottom": [{"slot": s, "name": f"P. {n.upper()}", "team": "", "positions": []}  # overlaps "top" by one
                    for n, s in zip(SHOT_NAMES[7:], ["D", "D", "G", "G", "BN"])]}


def _photo(file_id, update_id, date=1_790_000_000):
    return {"update_id": update_id, "message": {"chat": {"id": 42}, "date": date,
                                                "photo": [{"file_id": "small"}, {"file_id": file_id}]}}


def _screenshots(monkeypatch, tmp_path, updates):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, updates)
    monkeypatch.setattr(parse, "registry", lambda: SHOT_REGISTRY)
    monkeypatch.setattr(telegram, "download_file", lambda token, file_id: file_id.encode())
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "team", "rows": SHOTS[image.decode()]})
    return settings, state, players, sent


def test_two_screenshots_in_one_run_replace_my_roster(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9), _photo("bottom", 10)])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [(p.id, p.slot) for p in players][:1] == [(200, "C")] and len(players) == 12
    assert players[-1].slot == "BN"
    assert sent[0].startswith("Roster saved: 12 players.")


def test_screenshots_across_runs_wait_for_the_rest(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9)])
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [p.id for p in players] == [1, 2]
    assert "read 8 players so far" in sent[0] and "/save" in sent[0]
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_photo("bottom", 10, 1_790_000_060)])
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert len(players) == 12 and sent[1].startswith("Roster saved")


def test_a_screenshot_without_players_says_so(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9)])
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "team", "rows": []})
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert "couldn't find any players" in sent[0] and state["screenshots"] is None


OPP_NAMES = ["Aho", "Bo", "Cho", "Do", "Eho", "Fo", "Gho", "Ho", "Iho", "Jo", "Kho", "Lo"]
OPP_REGISTRY = [{"id": 300 + i, "name": f"Rick {n}", "team": "TOR", "position": "C"} for i, n in enumerate(OPP_NAMES)]
SLOTS = ["C", "C", "LW", "LW", "RW", "RW", "D", "D", "D", "D", "G", "G"]
WEEK1 = 1_790_838_000  # Thu 1 Oct 2026, 03:00 in New York: before that day's games


def _matchup_shot(rows, score=(13.4, 51.5)):
    return {"kind": "matchup", "score": score, "projected": (159.79, 164.52), "labels": ([], ["BAHELIN BOYS"]),
            "rows": rows}


def _row(i, mine=True, points=1.0, status=None):
    def player(name, team):
        return {"name": name, "team": team, "positions": ["C"], "points": points, "projected": 9.0, "status": status}
    return {"slot": SLOTS[i],
            "mine": player(f"P. {SHOT_NAMES[i].upper()}", "BOS") if mine else None,
            "theirs": player(f"R. {OPP_NAMES[i].upper()}", "TOR")}


def _matchup(monkeypatch, tmp_path, shots, players=None, sent_at=WEEK1, games_on=lambda d: [], others=None,
             registry=()):
    updates = [_photo(name, 20 + i, sent_at + i) for i, name in enumerate(shots)]
    settings, state, _, sent, _ = _setup(monkeypatch, tmp_path, updates)
    monkeypatch.setattr(parse, "registry", lambda: SHOT_REGISTRY + OPP_REGISTRY + list(registry))
    monkeypatch.setattr(telegram, "download_file", lambda token, file_id: file_id.encode())
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: shots[image.decode()])
    monkeypatch.setattr(nhl_client, "games_on", games_on)
    players = players if players is not None else [RosterPlayer(200 + i, f"Paul {n}", "BOS", ["C"], "BN")
                                                   for i, n in enumerate(SHOT_NAMES)]
    league = {"teams": {"Bahelin Boys": {"updated": "2026-09-29", "players": [
        {"id": 300 + i, "name": f"Rick {n}", "team": "TOR", "positions": ["C"], "slot": None}
        for i, n in enumerate(OPP_NAMES[:11])] + [
        {"id": 399, "name": "Old Guy", "team": "TOR", "positions": ["C"], "slot": None}]}, **(others or {})},
              "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    return state, players, league, sent


def test_matchup_screenshots_update_both_rosters_and_the_live_score(monkeypatch, tmp_path):
    shots = {"top": _matchup_shot([_row(i) for i in range(7)]),
             "bottom": _matchup_shot([_row(i, points=0.0) for i in range(6, 12)])}
    state, players, league, sent = _matchup(monkeypatch, tmp_path, shots)
    assert [p.slot for p in players] == SLOTS  # slots from the matchup, Lson is a G here
    assert {p["id"] for p in league["teams"]["Bahelin Boys"]["players"]} == set(range(300, 312))
    assert state["live_score"]["score"] == [13.4, 51.5] and state["live_score"]["through"] == "2026-10-01"
    assert state["live_score"]["goalies"] == [0.0, 0.0]  # rows 10-11 are G, read with 0 points
    assert state["plan_check"] and state["matchup_shots"] is None
    assert sent[0].startswith("Week 1 vs Bahelin Boys: 13.40 - 51.50 (Yahoo projects 160 - 165)")
    assert "new: Rick Lo; gone: Old Guy" in sent[0]


def _evening(date: dt.date, *hours: int) -> list:
    """Games on `date` starting at these New York hours."""
    return [nhl_client.ScheduledGame(i, dt.datetime.combine(date, dt.time(h), common.NHL_TIME).astimezone(dt.timezone.utc),
                                     "BOS", "TOR") for i, h in enumerate(hours)]


def test_the_nhl_date_turns_once_the_days_last_game_has_started(monkeypatch):
    wed = dt.date(2026, 10, 14)
    monkeypatch.setattr(nhl_client, "games_on", lambda d: _evening(d, 19, 22) if d == wed else [])
    at = lambda h, m=0: dt.datetime.combine(wed, dt.time(h, m), common.NHL_TIME)  # New York time
    assert common.nhl_date(at(18)) == wed  # before the first puck
    assert common.nhl_date(at(21)) == wed  # a game still to start: a move can still play tonight
    assert common.nhl_date(at(23, 52)) == dt.date(2026, 10, 15)  # 06:52 in Helsinki: Wednesday is done
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    assert common.nhl_date(at(23, 52)) == wed  # no games: the calendar's date


def test_a_matchup_screenshot_after_the_last_puck_is_the_whole_days_score(monkeypatch, tmp_path):
    # 2026-10-15: sent 06:52 in Helsinki, 23:52 in New York, every game over:
    # the score was dropped and the plan counted the day's games as to come.
    thu = dt.date(2026, 10, 1)

    def shots(status, last="No Game"):
        return {"top": _matchup_shot([_row(i, status=status) for i in range(7)]),
                "bottom": _matchup_shot([_row(i, points=0.0, status=status) for i in range(6, 11)]
                                        + [_row(11, points=0.0, status=last)])}

    def through(status, hour, minute=0, day=thu, last="No Game"):
        sent = int(dt.datetime.combine(day, dt.time(hour, minute), common.NHL_TIME).timestamp())
        state, _, _, _ = _matchup(monkeypatch, tmp_path, shots(status, last), sent_at=sent,
                                  games_on=lambda d: _evening(d, 19, 22))
        return state["live_score"]["week"], state["live_score"]["through"], state["live_score"]["score"]

    assert through("Final (W) 5-4 vs MTL", 23, 52) == (1, "2026-10-02", [13.4, 51.5])
    assert through("No Game", 23, 52, last="3rd 12:04 2-1 vs NYI")[1] is None  # a game still going
    assert through(None, 23, 52)[1] is None  # games unread: box scores, as before
    assert through("Final (W) 5-4 vs MTL", 21, 30)[1] is None  # a game still to start
    assert through("7:00 PM vs MTL", 18)[1] == "2026-10-01"  # before the first puck, as before
    # Sunday night is still the week just played (Yahoo shows it), through Monday: Yahoo's final.
    assert through("No Game", 23, 30, day=dt.date(2026, 10, 4))[:2] == (1, "2026-10-05")
    state, _, _, _ = _matchup(monkeypatch, tmp_path, shots("No Game"), games_on=lambda d: _evening(d, 19, 22),
                              sent_at=int(dt.datetime(2026, 10, 4, 23, 30, tzinfo=common.NHL_TIME).timestamp()))
    assert state["results"]["1"]["yahoo_final"]["score"] == [13.4, 51.5]


WINGS = [{"id": 400 + i, "name": f"Wing {n}", "team": "DET", "position": "C"} for i, n in enumerate(OPP_NAMES)]


def _wings(team: str) -> dict:
    return {team: {"updated": "2026-10-01", "players": [{**{k: p[k] for k in ("id", "name", "team")},
                                                           "positions": ["C"], "slot": None} for p in WINGS]}}


def _wings_shot(status=None, score=(0.0, 0.0)):
    rows = [{**_row(i, status=status), "theirs": {"name": f"W. {OPP_NAMES[i].upper()}", "team": "DET",
                                                  "positions": ["C"], "points": 0.0, "projected": 9.0,
                                                  "status": status}} for i in range(12)]
    return {**_matchup_shot(rows, score), "labels": ([], [])}  # no team name read


def test_sunday_nights_matchup_of_the_new_week_is_next_weeks_opponent(monkeypatch, tmp_path):
    # 2026-11-30, 23:47 in New York after the last puck: Yahoo already showed week 10
    # against Lazy Lew (0 - 0, no team name read), and it was saved as week 9's
    # Bellova: Bellova's roster became Lazy Lew's, and Bellova's players free agents.
    sent_at = int(dt.datetime.combine(dt.date(2026, 10, 4), dt.time(23, 47), common.NHL_TIME).timestamp())
    state, _, league, sent = _matchup(monkeypatch, tmp_path, {"top": _wings_shot("7:00 PM vs MTL")},
                                      sent_at=sent_at, games_on=lambda d: _evening(d, 19, 22),
                                      others=_wings("Retrot Chicken Wings"), registry=WINGS)
    assert state["live_score"]["week"] == 2 and state["live_score"]["opponent"] == "Retrot Chicken Wings"
    assert state["live_score"]["through"] == "2026-10-05" and "yahoo_final" not in state["results"].get("1", {})
    assert len(league["teams"]["Bahelin Boys"]["players"]) == 12  # untouched
    assert {p["id"] for p in league["teams"]["Retrot Chicken Wings"]["players"]} == set(range(400, 412))
    assert sent[0].startswith("Week 2 vs Retrot Chicken Wings: 0.00 - 0.00")


def test_a_matchup_showing_a_third_teams_players_changes_nothing(monkeypatch, tmp_path):
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"top": _wings_shot()},
                                            others=_wings("Gwp"), registry=WINGS)
    assert state["live_score"] is None and len(league["teams"]["Bahelin Boys"]["players"]) == 12
    assert sent == ["The right side of that matchup is Gwp, not this week's Bahelin Boys: rosters and score unchanged."]


MONDAY_WEEK2 = int(dt.datetime(2026, 10, 5, 0, 17, tzinfo=common.NHL_TIME).timestamp())  # Yahoo's day: Sunday


def test_last_weeks_matchup_scrolled_down_early_monday_is_last_weeks(monkeypatch, tmp_path):
    # 2026-12-14, 00:17 in New York: the bottom of week 11's matchup (Pastasauce, no week
    # label or team name) was refused as "not this week's Gwp".
    shot = {**_matchup_shot([_row(i, status="No Game") for i in range(6, 12)], score=None), "labels": ([], [])}
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"bottom": shot}, sent_at=MONDAY_WEEK2)
    assert sent == ["Week 1 vs Bahelin Boys (a past week): its players saved; rosters and this week's score "
                    "unchanged. For Yahoo's final, send the top of it (the score)."]
    assert state["live_score"] is None and state["matchup_shots"] is None
    assert all(p.slot == "BN" for p in players) and len(league["teams"]["Bahelin Boys"]["players"]) == 12


def test_last_weeks_matchup_naming_last_weeks_opponent_is_its_final(monkeypatch, tmp_path):
    # The top of it, its "Week 1" label not read: the score is week 1's final, not week 2's live score.
    shot = _matchup_shot([_row(i, status="No Game") for i in range(6)], score=(201.5, 188.25))
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"top": shot}, sent_at=MONDAY_WEEK2)
    assert state["results"]["1"]["yahoo_final"]["score"] == [201.5, 188.25] and state["live_score"] is None
    assert sent[0].startswith("Week 1 (a past week): 201.50 - 188.25 saved as Yahoo's final.")
    assert all(p.slot == "BN" for p in players)


def test_matchup_screenshots_keep_yahoos_first_forecast_and_archive_every_players(monkeypatch, tmp_path):
    import csv
    (tmp_path / "archive" / ".git").mkdir(parents=True)
    monkeypatch.setattr(ingest, "ARCHIVE_DIR", tmp_path / "archive")
    shots = {"top": _matchup_shot([_row(i) for i in range(7)]),
             "bottom": _matchup_shot([_row(i, points=0.0) for i in range(6, 12)])}
    state, _, _, _ = _matchup(monkeypatch, tmp_path, shots)
    first = state["results"]["1"]["yahoo_first"]
    assert first["projected"] == [159.79, 164.52] and first["through"] == "2026-10-01"
    [path] = (tmp_path / "archive" / "yahoo_matchup" / "2026").iterdir()
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert len(rows) == 24  # 12 a side, each once
    assert {r["fantasy_team"] for r in rows} == {"Nico's Groovy Team", "Bahelin Boys"}
    assert rows[0]["projected"] == "9.0" and rows[0]["slot"] == "C"


def test_a_partial_matchup_saves_the_score_and_waits_for_the_rest(monkeypatch, tmp_path):
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"top": _matchup_shot([_row(i) for i in range(7)])})
    assert state["live_score"]["score"] == [13.4, 51.5]
    assert "Read 7 of your players so far" in sent[0] and state["matchup_shots"]
    assert all(p.slot == "BN" for p in players) and not state["week_requested"]


def test_someone_elses_matchup_changes_no_roster(monkeypatch, tmp_path):
    mine = [RosterPlayer(500 + i, f"Other {i}", "SEA", ["C"], "BN") for i in range(12)]
    state, players, league, sent = _matchup(monkeypatch, tmp_path,
                                            {"top": _matchup_shot([_row(i) for i in range(12)])}, players=mine)
    assert [p.id for p in players] == list(range(500, 512))
    assert "doesn't look like yours" in sent[0]


def test_yahoos_score_is_split_by_the_goalie_rows_else_by_box_scores(monkeypatch):
    monkeypatch.setattr(matchup, "_so_far", lambda roster, ctx, days, history=None: (5.0, 3.0, 1))
    assert weekly._banked(13.4, 8.2, [], None, []) == (pytest.approx(5.2), 8.2, 1)
    assert weekly._banked(13.4, None, [], None, []) == (pytest.approx(10.4), 3.0, 1)


def test_the_plan_goes_out_at_the_start_of_the_week_and_once_from_wednesday():
    mon, tue, wed, thu = (dt.date(2026, 10, d) for d in (5, 6, 7, 8))  # week 2
    assert weeks.midweek(2) == wed and weeks.midweek(1) == dt.date(2026, 9, 30)
    assert weekly.plan_due(None, mon, 2)
    assert not weekly.plan_due({"sent": "x"}, tue, 2)
    assert weekly.plan_due({"sent": "x"}, wed, 2) and weekly.plan_due({"sent": "x"}, thu, 2)
    assert not weekly.plan_due({"sent": "x", "midweek": "y"}, thu, 2)


def test_the_dashboard_writes_its_data_where_pages_publishes_it(monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(weekly, "SITE_DIR", tmp_path)
    path = weekly.write_dashboard({"week": 2, "plan": []}, dry_run=False)
    assert path == tmp_path / "data.json" and json.loads(path.read_text(encoding="utf-8")) == {"week": 2, "plan": []}

TX_REGISTRY = [{"id": 700 + i, "name": n, "team": "TOR", "position": pos} for i, (n, pos) in enumerate(
    [("Jared McCann", "C"), ("Justin Faulk", "D"), ("Dylan Cozens", "C"), ("John Tavares", "C"), ("Esa Lindell", "D")])]


def _tx(kind, when, teams_, players):
    return {"type": kind, "when": list(when), "teams": teams_,
            "players": [{"name": n, "positions": ["C"], "action": a} for n, a in players]}


def _transactions(monkeypatch, tmp_path, shots, league=None, players=None, pending=None):
    updates = [_photo(name, 40 + i, WEEK1 + i) for i, name in enumerate(shots)]
    settings, state, default_players, sent, _ = _setup(monkeypatch, tmp_path, updates)
    state["pending"].update(pending or {})
    monkeypatch.setattr(parse, "registry", lambda: TX_REGISTRY)
    monkeypatch.setattr(telegram, "download_file", lambda token, file_id: file_id.encode())
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "transactions", "rows": shots[image.decode()]})
    league = league or {"teams": {
        "Pastasauce": {"updated": "2026-09-29", "players": [
            {"id": 702, "name": "Dylan Cozens", "team": "TOR", "positions": ["C"], "slot": None},
            {"id": 701, "name": "Justin Faulk", "team": "TOR", "positions": ["D"], "slot": None}]},
        "Vanilla Thunder": {"updated": "2026-09-29", "players": [
            {"id": 703, "name": "John Tavares", "team": "TOR", "positions": ["C"], "slot": None}]}}, "taken": []}
    players = players if players is not None else default_players
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    return state, players, league, sent


def _ids(league, team):
    return {p["id"] for p in league["teams"][team]["players"]}


def test_transactions_move_players_between_teams_and_the_free_agents(monkeypatch, tmp_path):
    shot = [_tx("trade", (9, 30, 14, 4), ["Pastasauce", "Vanilla Thunder"],
                [("D. Cozens", "from:0"), ("J. Tavares", "from:1")]),
            _tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add"), ("J. Faulk", "drop")]),
            _tx("add", (9, 30, 10, 59), ["Nico's Groovy Team"], [("E. Lindell", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot})
    assert _ids(league, "Pastasauce") == {700, 703} and _ids(league, "Vanilla Thunder") == {702}
    assert 701 not in teams.rostered_ids(league)  # Faulk is a free agent again
    assert 704 in [p.id for p in players]  # my own add, onto my roster
    assert sent[0].startswith("Transactions: 3 new (Wed 30 Sep 10:59 - Wed 30 Sep 14:04).")
    assert "Pastasauce: +Jared McCann, -Justin Faulk, -Dylan Cozens, +John Tavares" in sent[0]


def test_only_suggested_adds_these_transactions_give_away_are_named_once(monkeypatch, tmp_path):
    def card(pid, name):
        return {"type": "add", "date": "2026-09-30", "add": {"id": pid, "name": name}, "drop": None}
    pending = {"a": card(700, "Jared McCann"), "b": card(700, "Jared McCann"),  # two cards, one player
               "c": card(703, "John Tavares")}  # taken long ago: not news
    shot = [_tx("add", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot}, pending=pending)
    assert "Taken since I suggested them: Jared McCann. Send /week" in sent[0]
    shot = [_tx("add", (9, 30, 14, 3), ["Nico's Groovy Team"], [("J. McCann", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot}, pending=pending)
    assert "Taken since" not in sent[0]  # my own add


def test_transactions_already_applied_are_skipped_and_a_gap_is_flagged(monkeypatch, tmp_path):
    old = [_tx("add", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"a": old, "b": old})
    assert sent == [sent[0]] and "1 new" in sent[0]
    later = [_tx("drop", (10, 3, 9, 0), ["Pastasauce"], [("J. McCann", "drop")])]
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_photo("c", 60, WEEK1 + 99)])
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "transactions", "rows": later})
    settings = load_settings()
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert "may be missing" in sent[-1] and 700 not in _ids(league, "Pastasauce")


def test_a_name_cut_off_at_the_screens_edge_is_the_move_already_seen(monkeypatch, tmp_path):
    # 2026-11-05: Viktorios' "A. Gritsyuk, W. Smith" read in full, then as "W. Smi" on a later
    # screenshot: "Couldn't place" for a move the bot already had.
    full = [_tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add"), ("J. Faulk", "drop")])]
    cut = [_tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCa", "add"), ("J. Fau", "drop")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"a": full, "b": cut})
    assert len(sent) == 1 and "1 new" in sent[0] and "Couldn't place" not in sent[0]
    assert _ids(league, "Pastasauce") == {700, 702} and league["waivers"] == {"701": "2026-10-02"}
    assert ingest._same_names(("afaulk", "jmcca"), ("jfaulk", "jmccann")) is False  # another initial
    assert ingest._same_names(("jmc",), ("jmccann",)) is False  # too little of it shows


def test_transactions_reaching_back_carry_every_roster_forward(monkeypatch, tmp_path):
    old = [_tx("add", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"a": old})
    assert league["moves_through"] == "2026-10-01T10:00"  # sent Thu 1 Oct 03:00 New York
    assert teams.updated(league, "Vanilla Thunder") == "2026-10-01" and state["transaction_rows_at"] is None

    def send(rows, date):
        monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_photo("c", 60 + date, date)])
        monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "transactions", "rows": rows})
        settings = load_settings()
        ingest.process_updates(settings, state, players, league, common.Outbox(settings))

    later = [_tx("drop", (10, 3, 9, 0), ["Pastasauce"], [("J. McCann", "drop")])]
    send(later, WEEK1 + 3 * 86400)  # doesn't reach back: moves in between may be missing
    assert league["moves_through"] == "2026-10-01T10:00"
    send(later + old, WEEK1 + 4 * 86400)  # now it does, from the top of the list
    assert league["moves_through"] == "2026-10-05T10:00"
    send(old, WEEK1 + 5 * 86400)  # only older moves: the newest aren't in view
    assert league["moves_through"] == "2026-10-05T10:00"


def test_transactions_that_cant_be_right_change_nothing(monkeypatch, tmp_path):
    shot = [_tx("add", (9, 30, 14, 3), ["Vanilla Thunder"], [("J. Faulk", "add")]),  # Pastasauce has him
            _tx("add", (9, 30, 14, 2), ["Pastasauce"], [("D. Cozens", "add")]),  # already theirs
            _tx("drop", (9, 30, 14, 1), ["Vanilla Thunder"], [("J. McCann", "drop")])]  # never theirs
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot})
    assert _ids(league, "Pastasauce") == {701, 702} and _ids(league, "Vanilla Thunder") == {703}
    assert state["league_adds"] == {} and league["waivers"] == {"700": "2026-10-02"}
    assert "Couldn't place: Justin Faulk: Vanilla Thunder's add, but I have him on Pastasauce" in sent[0]
    assert "+Dylan Cozens" not in sent[0] and "-Jared McCann" not in sent[0]


def test_notmine_takes_a_misread_player_off_my_roster_and_undoes_his_add(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [_message("/notmine Lindell", 9),
                                                                       _message("/notmine Tavares", 10)])
    monkeypatch.setattr(parse, "registry", lambda: TX_REGISTRY)
    players.append(RosterPlayer(704, "Esa Lindell", "TOR", ["D"], "BN"))
    state["adds"] = [{"id": 704, "name": "Esa Lindell", "date": "2026-09-30", "source": "transactions"}]
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [p.id for p in players] == [1, 2] and state["adds"] == []
    assert sent == ["Removed from your roster: Esa Lindell. Add undone: 36 left.",
                    "Tavares: not on the roster I have. Send /roster to see it."]


def test_dtd_tags_a_player_of_mine_until_his_team_plays_and_dfo_news_wins(monkeypatch, tmp_path):
    """2026-11-27: Yahoo had Guhle day-to-day, DFO's chart nothing, so the plan had him
    at 0.97. /dtd Guhle counts him day-to-day (DFO's curve) until MTL have played."""
    from clients import dfo_lines
    from clients.dfo_lines import LineInfo
    from types import SimpleNamespace

    from engine import availability
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [_message("/dtd Guhle", 9),
                                                                       _message("/out Pionk", 10)])
    players += [RosterPlayer(87, "Kaiden Guhle", "MTL", ["D"], "D"), RosterPlayer(45, "Neal Pionk", "WPG", ["D"], "D")]
    fri, sat, sun = dt.date(2026, 11, 27), dt.date(2026, 11, 28), dt.date(2026, 11, 29)
    games = {sat: [SimpleNamespace(home="MTL", away="BOS", start=dt.datetime(2026, 11, 29, 0, tzinfo=dt.timezone.utc))]}
    monkeypatch.setattr(nhl_client, "games_on", lambda d: games.get(d, []))
    monkeypatch.setattr(common, "nhl_date", lambda now: fri)
    monkeypatch.setattr(ingest, "nhl_date", lambda now: fri)
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert state["injury_tags"]["87"] == {"name": "Kaiden Guhle", "team": "MTL", "status": "dtd", "date": "2026-11-27"}
    assert state["injury_tags"]["45"]["status"] == "out" and state["plan_check"]
    assert sent[0].startswith("Kaiden Guhle: day-to-day, from you, until MTL play next")
    charts = {"MTL": {"kaiden guhle": LineInfo(groups={"d2"}), "other": LineInfo(groups={"f1"})},
              "WPG": {"neal pionk": LineInfo(groups={"d1"}, injury="dtd")}}
    monkeypatch.setattr(dfo_lines, "team_lines", lambda t: {k: LineInfo(v.groups, injury=v.injury)
                                                           for k, v in charts.get(t, {}).items()})
    lines = common.team_lines(["MTL", "WPG", "BOS"], state, fri)
    assert availability.skater(lines["MTL"]["kaiden guhle"], True).prob == availability.DOUBTFUL_PLAY
    assert lines["MTL"]["kaiden guhle"].groups == {"d2"} and lines["MTL"]["other"].injury is None
    assert lines["WPG"]["neal pionk"].injury == "dtd"  # DFO's own news wins over the tag
    assert lines["WPG"]["neal pionk"].yahoo_tag == "out"  # but the tag still decides his IR slot
    assert lines["BOS"] == {}
    # 2026-12-21: Yahoo O (illness), DFO a game-time decision: DFO's news wins, the tag keeps the slot
    state["injury_tags"]["46"] = {"name": "Spencer Knight", "team": "CHI", "status": "out", "date": "2026-11-27"}
    charts["CHI"] = {"spencer knight": LineInfo(groups={"g"}, goalie_depth=2, game_time_decision=True)}
    monkeypatch.setattr(dfo_lines, "team_lines", lambda t: dict(charts.get(t, {})))
    knight = common.team_lines(["CHI"], state, fri)["CHI"]["spencer knight"]
    assert knight.injury is None and knight.game_time_decision and knight.yahoo_tag == "out"
    monkeypatch.setattr(dfo_lines, "team_lines", lambda t: {k: LineInfo(v.groups, injury=v.injury)
                                                           for k, v in charts.get(t, {}).items()})
    del state["injury_tags"]["46"]
    assert common.team_lines(["MTL"], state, sat)["MTL"]["kaiden guhle"].injury == "dtd"  # MTL play tonight
    assert common.team_lines(["MTL"], state, sun)["MTL"]["kaiden guhle"].injury is None  # they've played: lapsed
    assert "87" not in state["injury_tags"]


def test_a_matchup_screenshots_injury_tags_count_for_both_teams(monkeypatch, tmp_path):
    """Roadmap item 10: Yahoo's tags beside the names (2026-11-27: Guhle DTD in Yahoo, nothing
    on DFO's chart) go into the injury tags, mine and the opponent's, and the reply says so."""
    rows = [_row(i) for i in range(12)]
    rows[0]["mine"]["tag"], rows[1]["theirs"]["tag"], rows[2]["mine"]["tag"] = "DTD", "O", "NA"
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"all": _matchup_shot(rows)})
    tags = state["injury_tags"]
    assert {k: (t["name"], t["status"], t["source"]) for k, t in tags.items()} == {
        "200": ("Paul Ason", "dtd", "yahoo"), "301": ("Rick " + OPP_NAMES[1], "out", "yahoo")}
    assert "Paul Ason: day-to-day, from Yahoo." in sent[-1] and f"Rick {OPP_NAMES[1]}: out, from Yahoo." in sent[-1]


def test_a_player_shown_untagged_loses_yahoos_tag_but_keeps_nicos():
    from league.parse import Found
    state = {"injury_tags": {
        "1": {"name": "A", "team": "BOS", "status": "dtd", "date": "2026-11-26", "source": "yahoo"},
        "2": {"name": "B", "team": "BOS", "status": "dtd", "date": "2026-11-26"},  # /dtd B
        "3": {"name": "C", "team": "BOS", "status": "dtd", "date": "2026-11-26", "source": "yahoo"}}}
    found = Found(players=[RosterPlayer(1, "A", "BOS", ["C"]), RosterPlayer(2, "B", "BOS", ["C"]),
                           RosterPlayer(3, "C", "BOS", ["C"])], injury={3: "O"})
    lines = ingest.note_yahoo_tags(state, found, dt.date(2026, 11, 27))
    assert lines == ["A: no longer tagged in Yahoo.", "C: out, from Yahoo."]
    assert set(state["injury_tags"]) == {"2", "3"} and state["injury_tags"]["3"]["date"] == "2026-11-27"
    assert ingest.note_yahoo_tags(state, found, dt.date(2026, 11, 28)) == []  # the same again: nothing new to say
    assert state["injury_tags"]["3"]["date"] == "2026-11-28"  # but still tagged today


def test_healthy_clears_a_tag(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [_message("/healthy Guhle", 9),
                                                                       _message("/healthy Guhle", 10)])
    players.append(RosterPlayer(87, "Kaiden Guhle", "MTL", ["D"], "D"))
    state["injury_tags"] = {"87": {"name": "Kaiden Guhle", "team": "MTL", "status": "dtd", "date": "2026-11-27"}}
    monkeypatch.setattr(ingest, "nhl_date", lambda now: dt.date(2026, 11, 27))
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert state["injury_tags"] == {}
    assert sent[0].startswith("Kaiden Guhle: your tag cleared") and sent[1].startswith("Kaiden Guhle had no tag")


def test_team_names_misread_in_small_text_still_find_their_team():
    league = {"teams": {t: {"players": []} for t in ("Pastasauce", "Bahelin Boys", "Bellova", "Vantaa")}}
    # As read from Nico's zoomed-out website screenshot of 2026-10-05.
    assert [ingest._league_team(t, league) for t in ("Pastasau", "Bahein Boys", "Belova", "Beliora")] == [
        "Pastasauce", "Bahelin Boys", "Bellova", "Bellova"]
    assert ingest._league_team("Jattilaisentie Giants", league) == "Jättiläisentie Giants"
    assert ingest._league_team("Free Agent", league) is None and ingest._league_team("Waivers", league) is None


def test_every_screenshot_is_archived_with_what_was_read(monkeypatch, tmp_path):
    import json
    (tmp_path / "archive" / ".git").mkdir(parents=True)
    monkeypatch.setattr(ingest, "ARCHIVE_DIR", tmp_path / "archive")
    rows = [_tx("add", (9, 30, 14, 3), ["Pastasau"], [("J. McCann", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": rows})
    assert 700 in _ids(league, "Pastasauce")
    [image, read] = sorted((tmp_path / "archive" / "screenshots" / "2026").iterdir())
    assert image.name == "2026-10-01T070000Z_0_transactions.jpg" and image.read_bytes() == b"t"
    assert json.loads(read.read_text(encoding="utf-8"))["read"]["rows"][0]["teams"] == ["Pastasau"]

    def unreadable(image, now=None):
        raise screenshot.ScreenshotError("that isn't an image I can open")
    monkeypatch.setattr(screenshot, "read", unreadable)
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_photo("u", 70, WEEK1 + 9)])
    settings = load_settings()
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert (tmp_path / "archive" / "screenshots" / "2026" / "2026-10-01T070009Z_0_unread.jpg").exists()


def test_the_plan_asks_for_transactions_when_league_moves_are_old():
    from bot import messages
    mon = dt.date(2026, 10, 5)
    stale = messages.league_warning(dt.date(2026, 10, 2), "2026-10-02", mon)
    assert stale.startswith("League moves known through Fri 02 Oct: send League > Transactions")
    assert messages.league_warning(dt.date(2026, 10, 4), "2026-10-04", mon) == ""
    assert messages.league_warning(None, "2026-09-29", mon).startswith("Their roster is from 29 Sep")


def test_a_move_seen_in_the_app_then_the_website_or_chat_is_applied_once(monkeypatch, tmp_path):
    app = [_tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add"), ("J. Faulk", "drop")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"a": app})
    # The website's full names, and the chat's time: that of the first message sent with it.
    chat = [_tx("add/drop", (9, 30, 13, 50), ["Pastasauce"], [("Jared McCann", "add"), ("Justin Faulk", "drop")]),
            _tx("add", (9, 30, 13, 50), ["Nico'sGroovyTeam"], [("EsaLindell", "add")])]
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_photo("c", 60, WEEK1 + 99)])
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: {"kind": "transactions", "rows": chat})
    settings = load_settings()
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert sent[-1].startswith("Transactions: 1 new") and "may be missing" not in sent[-1]
    assert "Nico's Groovy Team: +Esa Lindell" in sent[-1] and 704 in [p.id for p in players]


def test_taken_marks_the_suggested_player_and_asks_for_the_next_best(monkeypatch, tmp_path):
    settings, state, players, _, handled = _setup(monkeypatch, tmp_path, [_tap("taken:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-01", "add": {"id": 900}, "drop": None, "message_id": 7}
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert league["taken"] == [900] and state["plan_check"]
    assert state["decisions"][-1]["decision"] == "taken" and handled == ["Taken: finding the next best"]


def test_free_agents_take_yahoos_positions_once_a_screenshot_showed_them(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [])
    monkeypatch.setattr(nhl_client, "current_rosters", lambda: [
        {"id": 800, "name": "Jack McBain", "team": "UTA", "position": "C"},
        {"id": 801, "name": "Nobody Seen", "team": "UTA", "position": "C"}])
    common.learn_positions([RosterPlayer(800, "Jack McBain", "UTA", ["C", "LW"])])
    pool = {p.id: p.positions for p in common.free_agents([], {"teams": {}, "taken": []})}
    assert pool == {800: ["C", "LW"], 801: ["C"]}


def test_my_adds_count_once_however_they_are_learned(monkeypatch, tmp_path):
    shot = [_tx("add", (9, 30, 10, 59), ["Nico's Groovy Team"], [("E. Lindell", "add")]),
            _tx("add", (10, 5, 2, 30), ["Nico's Groovy Team"], [("J. McCann", "add")]),  # Sunday night in New York
            _tx("trade", (10, 5, 9, 0), ["Nico's Groovy Team", "Pastasauce"],
                [("D. Cozens", "from:1")])]  # a trade costs no add
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot})
    assert [(a["id"], a["date"], a["source"]) for a in state["adds"]] == [
        (704, "2026-09-30", "transactions"), (700, "2026-10-04", "transactions")]
    # A day later Nico taps Done on the bot's recommendation of that same add: still one add.
    state["pending"]["add-1"] = {"type": "add", "date": "2026-09-30", "drop": None, "message_id": 7, "add": {
        "id": 704, "name": "Esa Lindell", "team": "TOR", "positions": ["D"], "slot": None}}
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 1))
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_tap("done:add-1", update_id=99)])
    settings = load_settings()
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert len(state["adds"]) == 2


def test_an_add_counts_in_the_week_it_was_made_not_the_week_it_was_suggested(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("done:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-04", "drop": None, "message_id": 7,  # Sun, week 1
                                 "add": {"id": 11, "name": "Joey Daccord", "team": "SEA", "positions": ["G"],
                                         "slot": None}}
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 5))  # made on Monday, week 2
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert matchup.adds_used(state["adds"], weeks.days(2)) == (1, 1)


def test_new_players_on_my_team_page_count_as_adds_unless_another_team_had_them(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9), _photo("bottom", 10)])
    players[:] = [RosterPlayer(200 + i, f"Paul {n}", "BOS", ["C"], "BN") for i, n in enumerate(SHOT_NAMES[:10])]
    players.append(RosterPlayer(290, "Old Guy", "BOS", ["C"], "BN"))
    league = {"teams": {"Bellova": {"updated": "2026-09-29", "players": [
        {"id": 211, "name": "Paul Lson", "team": "BOS", "positions": ["C"], "slot": None}]}}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [(a["id"], a["source"]) for a in state["adds"]] == [(210, "roster")]
    assert league["teams"]["Bellova"]["players"] == []  # he's mine now, by trade or not
    assert "Counted as adds: Paul Kson (35 left)." in sent[0]
    assert "Not counted as adds, since another team had them (a trade?): Paul Lson (Bellova)" in sent[0]


def test_a_roster_update_with_many_new_players_counts_no_adds(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9), _photo("bottom", 10)])
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert state["adds"] == [] and "12 players are new to me, too many to be adds" in sent[0]


def test_a_weekly_plan_that_fails_stays_due_for_the_next_run(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    noon = dt.datetime(2026, 10, 5, 9, 30, tzinfo=dt.timezone.utc)  # Monday 12:30 Helsinki
    state["week_requested"] = True
    with pytest.raises(ZeroDivisionError):  # e.g. the NHL API down
        weekly.weekly_step(state, players, {"teams": {}, "taken": []}, noon, False, common.Outbox(settings),
                         build_context=lambda d: 1 / 0)
    assert state["weeks"] == {} and state["week_requested"] and sent == []


def test_a_failing_step_doesnt_stop_the_ones_after_it():
    ran = []
    failures = main.run_steps([("trade", lambda: 1 / 0), ("briefing", lambda: ran.append("briefing"))])
    assert ran == ["briefing"] and [(name, type(e)) for name, e in failures] == [("trade", ZeroDivisionError)]


def test_a_failure_alerts_once_a_day_without_the_token(monkeypatch, tmp_path):
    settings, state, _, sent, _ = _setup(monkeypatch, tmp_path, [])
    settings.telegram_bot_token = "123:secret"
    failures = [("weekly plan", RuntimeError("GET https://api.telegram.org/bot123:secret/x failed")),
                ("briefing", ValueError("x"))]
    main.alert_failure(failures, settings, state, common.Outbox(settings), NOW)
    main.alert_failure(failures, settings, state, common.Outbox(settings), NOW)
    assert sent == ["Assistant GM run failed in weekly plan (and 1 more step): "
                    "RuntimeError: GET https://api.telegram.org/bot<token>/x failed"]


def test_a_dropped_player_is_on_waivers_until_a_claim_can_play(monkeypatch, tmp_path):
    shot = [_tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add"), ("J. Faulk", "drop")]),
            _tx("trade", (9, 30, 14, 4), ["Pastasauce", "Vanilla Thunder"],
                [("D. Cozens", "from:0"), ("J. Tavares", "from:1")])]  # traded players skip waivers
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot})
    assert league["waivers"] == {"701": "2026-10-02"}  # dropped Wed 30 Sep, plays for a claimer from Fri
    pool = [RosterPlayer(701, "Justin Faulk", "TOR", ["D"]), RosterPlayer(704, "Esa Lindell", "TOR", ["D"])]
    assert weekly.waiver_days(pool, league, dt.date(2026, 10, 1)) == {701: dt.date(2026, 10, 2)}
    assert weekly.waiver_days(pool, league, dt.date(2026, 10, 2)) == {} and league["waivers"] == {}


def test_my_drop_on_done_goes_on_waivers(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("done:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-01", "drop": 2, "message_id": 7,
                                 "add": {"id": 11, "name": "Joey Daccord", "team": "SEA", "positions": ["G"],
                                         "slot": None}}
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 1))
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert league["waivers"] == {"2": "2026-10-03"}


def test_todays_rosters_are_kept_until_the_first_puck(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    first_puck = dt.datetime(2026, 10, 1, 23, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [nhl_client.ScheduledGame(1, first_puck, "BOS", "TOR")])
    league = {"teams": {"Bahelin Boys": {"updated": "2026-09-29", "players": [
        {"id": 300, "name": "Rick Aho", "team": "TOR", "positions": ["C"], "slot": None}]}}, "taken": []}
    weekly.snapshot_rosters(state, players, league, NOW)
    saved = state["day_rosters"]["2026-10-01"]
    assert [p["id"] for p in saved["me"]] == [1, 2] and saved["them"]["team"] == "Bahelin Boys"
    players.append(RosterPlayer(9, "Late Add", "NYR", ["C"], "BN"))
    weekly.snapshot_rosters(state, players, league, first_puck)  # games have started: no change
    assert [p["id"] for p in state["day_rosters"]["2026-10-01"]["me"]] == [1, 2]


def test_each_days_roster_keeps_dropped_players_and_leaves_out_later_adds(tmp_path):
    state = gm_state.load(tmp_path / "none.json")
    state["day_rosters"] = {"2026-09-30": {"me": [
        {"id": 1, "name": "A", "team": "BOS", "positions": ["C"], "slot": "C"},
        {"id": 5, "name": "Dropped Thu", "team": "BOS", "positions": ["D"], "slot": "D"}]}}
    current = [RosterPlayer(1, "A", "BOS", ["C"], "C"), RosterPlayer(9, "Added Thu", "NYR", ["C"], "BN"),
               RosterPlayer(7, "Missed by the snapshot", "TOR", ["LW"], "LW")]
    days = [dt.date(2026, 9, 29), dt.date(2026, 9, 30), dt.date(2026, 10, 1)]
    by_day = weekly.rosters_by_day(state, "me", current, days, dt.date(2026, 10, 1), {9: dt.date(2026, 10, 1)})
    assert sorted(p.id for p in by_day[dt.date(2026, 9, 30)]) == [1, 5, 7]
    assert sorted(p.id for p in by_day[dt.date(2026, 9, 29)]) == [1, 7]  # no snapshot: today's, less the add
    assert dt.date(2026, 10, 1) not in by_day  # today isn't banked yet


def test_done_on_an_add_into_an_ir_spot_makes_the_ir_move(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("done:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-01", "drop": None, "message_id": 7,
                                 "ir": {"2": "IR+"}, "add": {"id": 11, "name": "Joey Daccord", "team": "SEA",
                                                             "positions": ["G"], "slot": None}}
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert [(p.id, p.slot) for p in players] == [(1, "C"), (2, "IR+"), (11, "BN")]


def test_the_briefing_mentions_each_ir_move_once(monkeypatch, tmp_path):
    from clients.dfo_lines import LineInfo
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    lines = {"TOR": {"b": LineInfo(groups={"f2"}, injury="out")}}
    assert "move B to IR+" in daily._new_ir_note(state, players, None, lines)
    assert daily._new_ir_note(state, players, None, lines) == ""  # said already
    assert daily._new_ir_note(state, players, None, {}) == "" and state["ir_noted"] == []  # healed: forgotten
    assert "move B to IR+" in daily._new_ir_note(state, players, None, lines)  # out again: said again
    # Back from IR: the drop is the plan's (cheapest to lose, schedule in), not a second guess.
    players[1] = dataclasses.replace(players[1], slot="IR+")
    state["plan"] = {"activations": [{"back": players[1].id, "drop": players[0].id, "drop_name": players[0].name}]}
    note = daily._new_ir_note(state, players, None, {"TOR": {"b": LineInfo(groups={"f2"})}})
    assert "B is back in TOR's lineup" in note and f"the plan drops {players[0].name}." in note


def test_a_weeks_plans_are_logged_first_and_latest(tmp_path):
    from engine import matchup
    state = gm_state.load(tmp_path / "none.json")
    assert state["results"]["1"]["first"]["win"] == 0.476  # week 1, from before the log
    me, them = matchup.TeamWeek("me", 10, 150, 400, 20, 1, 3, 1.0), matchup.TeamWeek("t", 5, 140, 500, 20, 1, 3, 1.0)
    weekly.record_plan(state, 2, "Retrot Chicken Wings", me, them, NOW)
    me.expected = 160
    weekly.record_plan(state, 2, "Retrot Chicken Wings", me, them, NOW + dt.timedelta(days=2))
    week = state["results"]["2"]
    assert week["first"]["expected"] == [150, 140] and week["last"]["expected"] == [160, 140]
    assert week["first"]["sd"] == [20.0, pytest.approx(22.36)] and week["opponent"] == "Retrot Chicken Wings"

def test_the_weeks_first_plan_keeps_each_nights_forecast_for_the_race(tmp_path):
    state = gm_state.load(tmp_path / "none.json")
    mon, tue = dt.date(2026, 10, 19), dt.date(2026, 10, 20)
    me = matchup.TeamWeek("me", 0, 30, 400, 20, 1, 3, 1.0, by_day={mon: 10.0, tue: 20.0})
    them = matchup.TeamWeek("t", 0, 20, 400, 20, 1, 3, 1.0, by_day={mon: 5.0, tue: 15.0})
    weekly.record_plan(state, 4, "Giants", me, them, NOW)
    weekly.record_plan(state, 4, "Giants", me, them, NOW + dt.timedelta(days=2))
    week = state["results"]["4"]
    assert week["first"]["by_day"] == [{"2026-10-19": 10.0, "2026-10-20": 20.0}, {"2026-10-19": 5.0, "2026-10-20": 15.0}]
    assert week["first"]["final"] == [29.0, 21.0] and "by_day" not in week["last"]
    # Week 4's, logged before: filled in from the board of its first plan.
    state["results"]["4"] = {"first": {"at": "2026-10-19T05:26+00:00", "so_far": [0.0, 0.0],
                                       "expected": [215.62, 196.28]}}
    repairs._week_4_forecast_by_day(state, [], {})
    first = state["results"]["4"]["first"]
    assert sum(first["by_day"][0].values()) == pytest.approx(215.64) and first["final"] == [213.69, 198.21]


def test_the_week_8_standings_repair_adds_my_row_once_and_keeps_newer_ones():
    from config.league import MY_TEAM
    state = {"standings": {"week": 8, "at": "2026-11-23", "teams": {"Gwp": {"w": 4, "l": 4, "t": 0, "pf": 1524.7}}},
             "league_weeks": {"8": {"pairs": [], "scores": {}, "points_for": {"Gwp": 1524.7}}}}
    repairs._week_8_standings(state, [], {})
    assert len(state["standings"]["teams"]) == 16
    assert state["standings"]["teams"][MY_TEAM] == {"w": 4, "l": 4, "t": 0, "pf": 1863.0}
    assert state["league_weeks"]["8"]["points_for"][MY_TEAM] == 1863.0
    newer = {"week": 9, "at": "2026-11-30", "teams": {}}
    state["standings"] = newer
    repairs._week_8_standings(state, [], {})
    assert state["standings"] is newer


def test_the_toews_repair_puts_him_back_on_lazy_lew_unless_rostered():
    league = {"teams": {"Lazy Lew": {"updated": "2026-11-29", "players": []}}, "taken": []}
    repairs._toews_to_lazy_lew({}, [], league)
    assert [p["id"] for p in league["teams"]["Lazy Lew"]["players"]] == [repairs.TOEWS] and not league["taken"]
    moved = {"teams": {"Lazy Lew": {"players": []}, "Randy": {"players": [{"id": repairs.TOEWS}]}}, "taken": []}
    repairs._toews_to_lazy_lew({}, [], moved)
    assert moved["teams"]["Lazy Lew"]["players"] == []


def test_tarasov_and_middleton_leave_the_teams_that_dropped_them():
    state = {"transactions_seen": {"2026-12-22T03:30|drop|hcbulju|dtarasov": "",
                                   "2026-11-18T21:53|add/drop|randy|wborgen,jmiddleton": ""}}
    def on(player_id):
        return {"players": [{"id": player_id, "name": "X", "team": "DET", "positions": ["G"], "slot": None}]}
    league = {"teams": {"HC Bulju": on(repairs.TARASOV), "Randy": on(repairs.MIDDLETON)}, "taken": [],
              "moves_through": "2026-12-20T19:58"}
    repairs._tarasov_off_hc_bulju(state, [], league)
    repairs._middleton_off_randy(state, [], league)
    assert not league["teams"]["HC Bulju"]["players"] and not league["teams"]["Randy"]["players"]
    assert league["waivers"] == {str(repairs.TARASOV): "2026-12-23"} and state["plan_check"]
    assert league["moves_through"] == "2026-12-22T06:45"


def test_boeser_moves_to_vanilla_thunder_once():
    boeser = {"id": repairs.BOESER, "name": "Brock Boeser", "team": "VAN", "positions": ["LW", "RW"], "slot": None}
    state = {"transactions_seen": {"2026-12-28T17:57|add|vanillathunder|bboeser": "2026-12-28T17:57"},
             "league_adds": {"Vanilla Thunder": ["2026-12-28"]}}  # Eberle's
    league = {"teams": {"Bottom three": {"players": [boeser]}, "Vanilla Thunder": {"players": []}}, "taken": [],
              "moves_through": "2026-12-28T13:20"}
    for _ in range(2):
        repairs._boeser_to_vanilla_thunder(state, [], league)
    assert league["teams"]["Bottom three"]["players"] == []
    assert league["teams"]["Vanilla Thunder"]["players"] == [boeser]
    assert state["league_adds"]["Vanilla Thunder"] == ["2026-12-28"] * 2 and state["plan_check"]
    assert league["moves_through"] == "2026-12-28T18:00"


def test_last_weeks_result_goes_out_monday_noon_once(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    view = {"week": 1, "opponent": "Bahelin Boys", "finished": True, "final": [170.0, 160.0],
            "goalie_min": [True, True], "source": "box scores"}
    monkeypatch.setattr(weekly, "week_result", lambda *a: view)
    monkeypatch.setattr(report, "result_text", lambda v: "Week 1 result")
    monkeypatch.setattr(charts, "result_chart", lambda v: None)
    monkeypatch.setattr(snapshot, "card_png", lambda *a, **k: None)
    morning, noon = (dt.datetime(2026, 10, 5, h, tzinfo=dt.timezone.utc) for h in (7, 9))  # 10:00, 12:00 Helsinki
    weekly.report_step(state, players, {"teams": {}, "taken": []}, morning, common.Outbox(settings), lambda d: None)
    assert sent == []
    weekly.report_step(state, players, {"teams": {}, "taken": []}, noon, common.Outbox(settings), lambda d: None)
    weekly.report_step(state, players, {"teams": {}, "taken": []}, noon, common.Outbox(settings), lambda d: None)
    assert sent == ["Week 1 result"] and state["results"]["1"]["final"]["score"] == [170.0, 160.0]
    # A result from box scores alone is reported again after the 2026-11-02 repair, once.
    state["results"]["5"] = {"final": {"score": [229.8, 290.5], "source": "box scores"}, "value": {}}
    repairs._week_5_from_yahoo(state, [], {})
    assert state["results"]["5"] == {"corrects": [229.8, 290.5]}
    state["results"]["1"]["corrects"] = [1.0, 2.0]
    del state["results"]["1"]["final"]
    weekly.report_step(state, players, {"teams": {}, "taken": []}, noon, common.Outbox(settings), lambda d: None)
    assert len(sent) == 2 and "corrects" not in state["results"]["1"]


def test_a_weeks_result_scores_each_day_with_that_days_roster(monkeypatch, tmp_path):
    from dataclasses import dataclass

    @dataclass
    class Log:
        date: dt.date
        stats: dict
        started: bool = True

    class Ctx:
        today = dt.date(2026, 10, 5)
        skater_games = {1: [Log(dt.date(2026, 9, 30), {"g": 1})], 5: [Log(dt.date(2026, 9, 29), {"a": 1})],
                        300: [Log(dt.date(2026, 10, 2), {"g": 2})]}
        goalie_games = {}

        def skater(self, pid, position):
            return type("P", (), {"xfp": 2.0})()

    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["day_rosters"] = {"2026-09-29": {"me": [{"id": 5, "name": "Dropped", "team": "BOS", "positions": ["C"],
                                                   "slot": "C"}]}}
    league = {"teams": {"Bahelin Boys": {"updated": "2026-09-29", "players": [
        {"id": 300, "name": "Rick Aho", "team": "TOR", "positions": ["C"], "slot": None}]}}, "taken": []}
    view = weekly.week_result(state, 1, players, league, Ctx())
    assert view["final"] == [2.75 + 4.0, 8.0] and view["finished"]
    assert view["goalie_min"] == [False, False]  # nobody's goalies played: goalie points (none) zeroed
    # Yahoo's final, from a past week's matchup screenshot, decides the result: box scores
    # guess the opponent's lineup (week 4 2026: a win reported as a loss).
    state["results"]["1"] = {"opponent": "Bahelin Boys", "yahoo_final": {"score": [9.0, 7.5], "at": "x"}}
    view = weekly.week_result(state, 1, players, league, Ctx())
    assert view["final"] == [9.0, 7.5] and view["source"] == "yahoo"
    assert sum(view["mine"]) == pytest.approx(9.0) and sum(view["theirs"]) == pytest.approx(7.5)
    # Without Yahoo's final, its latest score from a matchup screenshot decides, and the box
    # scores add only the days after it (week 5 2026: the opponent 53 pts high by Saturday).
    state["results"]["1"] = {"opponent": "Bahelin Boys", "corrects": [6.75, 8.0], "live": [
        {"through": "2026-10-01", "yahoo": [3.0, 0.0]}, {"through": "2026-10-03", "yahoo": [5.0, 2.0]}]}
    view = weekly.week_result(state, 1, players, league, Ctx())
    assert view["source"] == "yahoo through 2026-10-02"
    assert view["final"] == pytest.approx([5.0, 2.0])  # no box-score points after Fri 2 Oct
    assert view["theirs"][:4] == pytest.approx([0.0, 0.0, 0.0, 2.0])  # Fri's 8 box pts scaled to Yahoo's 2
    assert view["mine"][:4] == pytest.approx([3 * 2.75 / 6.75, 3 * 4 / 6.75, 1.0, 1.0])  # evenly where box shows 0
    text = report.result_text(view)
    assert "Yahoo's score through Fri, Sat and Sun from box scores" in text
    assert "Corrected: the first report had 7 - 8 from box scores alone." in text


def test_a_tap_on_an_add_records_its_players(monkeypatch, tmp_path):
    settings, state, players, _, _ = _setup(monkeypatch, tmp_path, [_tap("skip:add-1")])
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-01", "drop": 2, "drop_name": "B", "message_id": 7,
                                 "add": {"id": 11, "name": "Joey Daccord", "team": "SEA", "positions": ["G"],
                                         "slot": None}}
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    d = state["decisions"][-1]
    assert (d["decision"], d["add"], d["add_name"], d["drop"], d["drop_name"]) == ("skip", 11, "Joey Daccord", 2, "B")


def _check_setup(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    first_puck = dt.datetime(2026, 10, 7, 23, tzinfo=dt.timezone.utc)  # Wed 7 Oct, week 2
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [nhl_client.ScheduledGame(1, first_puck, "BOS", "TOR")])
    calls = []
    monkeypatch.setattr(weekly, "run_plan", lambda *a: calls.append(a[-1]))
    state["opponents"] = {}
    return settings, state, players, sent, calls


def test_the_plan_is_checked_once_an_evening_and_says_only_a_change(monkeypatch, tmp_path):
    settings, state, players, sent, calls = _check_setup(monkeypatch, tmp_path)
    evening = dt.datetime(2026, 10, 7, 16, 45, tzinfo=dt.timezone.utc)  # 19:45 Helsinki
    weekly.plan_check_step(state, players, {"teams": {}, "taken": []}, evening, common.Outbox(settings))
    weekly.plan_check_step(state, players, {"teams": {}, "taken": []}, evening, common.Outbox(settings))
    assert calls == ["quiet"]


def test_a_screenshot_or_tap_checks_the_plan_right_away_but_a_plan_day_has_no_evening_check(monkeypatch, tmp_path):
    settings, state, players, sent, calls = _check_setup(monkeypatch, tmp_path)
    evening = dt.datetime(2026, 10, 7, 16, 45, tzinfo=dt.timezone.utc)
    state["weeks"]["2"] = {"sent": "2026-10-05T09:00+00:00", "midweek": "2026-10-07T09:00+00:00"}
    weekly.plan_check_step(state, players, {"teams": {}, "taken": []}, evening, common.Outbox(settings))
    assert calls == []
    state["plan_check"] = True
    morning = dt.datetime(2026, 10, 7, 6, tzinfo=dt.timezone.utc)
    weekly.plan_check_step(state, players, {"teams": {}, "taken": []}, morning, common.Outbox(settings))
    assert calls == ["check"] and not state["plan_check"]


def test_other_drop_records_the_add_then_asks_who_went(monkeypatch, tmp_path):
    settings, state, players, sent, handled = _setup(monkeypatch, tmp_path, [_tap("other:add-1")])
    monkeypatch.setattr(parse, "registry", lambda: [{"id": 2, "name": "Bobby Bee", "team": "TOR", "position": "C"}])
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 6))
    state["pending"]["add-1"] = {"type": "add", "date": "2026-10-06", "drop": 1, "drop_name": "A", "message_id": 7,
                                 "add": {"id": 11, "name": "Joey Daccord", "team": "SEA", "positions": ["G"],
                                         "slot": None}}
    league = {"teams": {}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [p.id for p in players] == [1, 2, 11] and state["awaiting_drop"] == "add-1"  # not the suggested drop
    assert sent == ["Who did you drop for Joey Daccord? Send the name."] and handled == ["Recorded: Done, which drop?"]
    assert [a["id"] for a in state["adds"]] == [11]
    monkeypatch.setattr(telegram, "get_updates", lambda token, offset: [_message("Bobby Bee", 12)])
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [p.id for p in players] == [1, 11] and league["waivers"] == {"2": "2026-10-08"}
    d = state["decisions"][-1]
    assert (d["decision"], d["drop"], d["drop_name"]) == ("done", 2, "B") and sent[-1] == "Noted: you dropped B."


def test_a_plan_on_a_matchup_screenshot_logs_yahoos_score_next_to_the_box_scores(monkeypatch, tmp_path):
    from engine import matchup
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["live_score"] = {"week": 1, "opponent": "Bahelin Boys", "through": "2026-10-01", "score": [13.4, 51.5],
                           "projected": [160.0, 165.0], "goalies": [None, None], "at": "2026-10-01T07:15+00:00"}
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(nhl_client, "current_rosters", lambda: [])
    monkeypatch.setattr(goalie_client, "get_starters", lambda d: {})
    monkeypatch.setattr(matchup, "_so_far", lambda roster, ctx, days, history=None: (10.0, 2.0, 1))

    class Ctx:
        today = dt.date(2026, 10, 1)
    league = {"teams": {}, "taken": []}
    wk = weekly.week_inputs(dt.date(2026, 10, 1), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.live and wk.live_check == {"through": "2026-10-01", "yahoo": [13.4, 51.5], "box": [12.0, 12.0],
                                         "yahoo_projected": [160.0, 165.0]}


def test_a_days_old_matchup_screenshot_still_sets_the_banked_score(monkeypatch, tmp_path):
    """Nico, 2026-11-21: Yahoo's screenshots are the main source of the score. A
    screenshot through Thursday, read on Saturday: Yahoo's points for Mon-Wed plus
    the box scores of Thu and Fri only (the box scores alone had banked 3-0)."""
    from engine import matchup
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["live_score"] = {"week": 1, "opponent": "Bahelin Boys", "through": "2026-10-01", "score": [149.45, 119.55],
                           "projected": [238.0, 203.0], "goalies": [18.45, 11.7], "at": "2026-10-01T06:39+00:00"}
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(nhl_client, "current_rosters", lambda: [])
    monkeypatch.setattr(goalie_client, "get_starters", lambda d: {})
    asked = []

    def box(roster, ctx, days, history=None):
        asked.append([d for d in days if d < ctx.today])
        return 1.0 * len([d for d in days if d < ctx.today]), 0.5, 1

    monkeypatch.setattr(matchup, "_so_far", box)

    class Ctx:
        today = dt.date(2026, 10, 3)
    league = {"teams": {}, "taken": []}
    wk = weekly.week_inputs(dt.date(2026, 10, 3), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    oct_1, oct_2 = dt.date(2026, 10, 1), dt.date(2026, 10, 2)
    assert wk.so_far == (149.45 - 18.45 + 2.0, 18.45 + 0.5, 2)  # Thu and Fri from box scores
    assert [oct_1, oct_2] in asked and not wk.live and wk.live_check is None and wk.yahoo_projected is None


def test_a_mid_games_screenshot_keeps_the_last_yahoo_score_as_the_anchor(monkeypatch, tmp_path):
    """2026-11-27: a matchup screenshot taken while games were on (through None) made
    the box scores alone bank 103.9 against Yahoo's 89.85. The week's last dated Yahoo
    score (results[week]["live"]) stays the anchor; box scores add the days since."""
    from engine import matchup
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["live_score"] = {"week": 1, "opponent": "Bahelin Boys", "through": None, "score": [96.15, 109.4],
                           "projected": [220.0, 235.0], "goalies": [1.4, 0.0], "at": "2026-10-02T18:33+00:00"}
    state["results"]["1"] = {"opponent": "Bahelin Boys", "live": [
        {"through": "2026-09-30", "yahoo": [23.75, 48.6], "box": [23.75, 48.6]},
        {"through": "2026-10-01", "yahoo": [89.85, 108.0], "box": [103.9, 108.0]}]}
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(nhl_client, "current_rosters", lambda: [])
    monkeypatch.setattr(goalie_client, "get_starters", lambda d: {})
    monkeypatch.setattr(matchup, "_so_far", lambda roster, ctx, days, history=None:
                        (1.0 * len([d for d in days if d < ctx.today]), 0.5, 1))

    class Ctx:
        today = dt.date(2026, 10, 2)
    league = {"teams": {}, "taken": []}
    wk = weekly.week_inputs(dt.date(2026, 10, 2), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (89.85 - 0.5 + 1.0, 0.5 + 0.5, 2)  # Yahoo's through Wed, goalies split by box; Thu by box
    assert not wk.live and wk.live_check is None
    state["results"]["1"]["opponent"] = "Viktorios"  # another matchup's checkpoints don't count
    wk = weekly.week_inputs(dt.date(2026, 10, 2), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (1.0 * 3, 0.5, 1)


def test_a_mid_games_score_from_a_day_already_planned_past_is_a_floor(monkeypatch, tmp_path):
    """2026-12-01, 23:04 in New York: Yahoo said 71.65 - 65.75 with Tuesday's late games
    on, the plan had turned to Wednesday, and Monday's Yahoo score plus Tuesday's box
    scores (its finished games only) banked 69.1 - 43.85. Yahoo's score is the floor."""
    from engine import matchup
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["live_score"] = {"week": 1, "opponent": "Bahelin Boys", "through": None, "score": [71.65, 65.75],
                           "projected": [296.0, 234.0], "goalies": [0.0, 0.0], "at": "2026-10-01T03:04:00+00:00"}
    state["results"]["1"] = {"opponent": "Bahelin Boys", "live": [
        {"through": "2026-09-30", "yahoo": [46.4, 38.0], "box": [47.6, 39.15]}]}
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(nhl_client, "current_rosters", lambda: [])
    monkeypatch.setattr(goalie_client, "get_starters", lambda d: {})
    tuesday = dt.date(2026, 9, 30)
    box = {tuesday: 10.0, dt.date(2026, 10, 1): 4.0}  # Tuesday's partial box scores; Wednesday's, when done

    class Ctx:
        today = dt.date(2026, 10, 1)
    monkeypatch.setattr(matchup, "_so_far", lambda roster, ctx, days, history=None:
                        (sum(box.get(d, 0.0) for d in days if d < ctx.today), 0.0, 0))
    league = {"teams": {}, "taken": []}
    wk = weekly.week_inputs(dt.date(2026, 10, 1), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (71.65, 0.0, 0)  # not 46.4 + 10
    Ctx.today = dt.date(2026, 10, 2)  # a day on: Yahoo's floor plus Wednesday's box scores
    wk = weekly.week_inputs(dt.date(2026, 10, 2), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (75.65, 0.0, 0)
    box[tuesday] = 40.0  # Tuesday's finished box scores beat the mid-games score: they stand
    wk = weekly.week_inputs(dt.date(2026, 10, 2), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (46.4 + 40.0 + 4.0, 0.0, 0)
    Ctx.today = dt.date(2026, 9, 30)  # taken on the plan's own day: today's games are still to come
    wk = weekly.week_inputs(dt.date(2026, 9, 30), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.so_far == (46.4, 0.0, 0)


def test_with_this_weeks_adds_spent_free_agents_join_on_monday(monkeypatch, tmp_path):
    from engine import matchup
    _, state, players, _, _ = _setup(monkeypatch, tmp_path, [])
    state["adds"] = [{"id": 90 + i, "date": "2026-09-30"} for i in range(2)]  # week 1's two
    pool = [RosterPlayer(7, "Free", "SEA", ["C"]), RosterPlayer(8, "Waived", "BOS", ["D"])]
    monkeypatch.setattr(weekly, "free_agents", lambda players, league: pool)
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(goalie_client, "get_starters", lambda d: {})
    monkeypatch.setattr(matchup, "_so_far", lambda roster, ctx, days, history=None: (10.0, 2.0, 1))

    class Ctx:
        today = dt.date(2026, 10, 2)
    league = {"teams": {}, "taken": [], "waivers": {"8": "2026-10-06"}}
    wk = weekly.week_inputs(dt.date(2026, 10, 2), 1, players, league, state, lambda d: Ctx(), "Bahelin Boys")
    assert wk.max_moves == 0
    assert wk.available_from == {7: dt.date(2026, 10, 5), 8: dt.date(2026, 10, 6)}  # Monday, or a later waiver day
    # Monday's moves are still priced: by the budget, whatever this week's candidates.
    assert weekly.add_price(1, wk).lam == addprice.pacing_price(36 - wk.season_used, 1)


def test_other_teams_adds_are_logged_from_transactions(monkeypatch, tmp_path):
    shot = [_tx("add/drop", (9, 30, 14, 3), ["Pastasauce"], [("J. McCann", "add"), ("J. Faulk", "drop")]),
            _tx("add", (9, 30, 10, 59), ["Nico's Groovy Team"], [("E. Lindell", "add")])]
    state, players, league, sent = _transactions(monkeypatch, tmp_path, {"t": shot})
    assert state["league_adds"] == {"Pastasauce": ["2026-09-30"]}  # mine go to the adds ledger instead


def test_a_totals_view_row_without_a_slot_is_a_dropped_player_not_mine(monkeypatch, tmp_path):
    rows = [_row(i) for i in range(12)]
    rows.append({"slot": None, "mine": {"name": "P. ASON", "team": "BOS", "positions": ["C"], "points": 3.0,
                                         "projected": 0.0}, "theirs": None})
    rows[0]["mine"] = {"name": "P. LSON", "team": "BOS", "positions": ["C"], "points": 1.0, "projected": 9.0}
    players = [RosterPlayer(200 + i, f"Paul {n}", "BOS", ["C"], "BN") for i, n in enumerate(SHOT_NAMES[1:], 1)]
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"all": _matchup_shot(rows)}, players)
    assert 200 not in {p.id for p in players} and state["adds"] == []  # Ason: dropped earlier, listed slotless


def test_screenshots_that_miss_a_player_keep_him(monkeypatch, tmp_path):
    shots = {"top": _matchup_shot([_row(i) for i in range(11)])}  # Lson's row wasn't reached
    state, players, league, sent = _matchup(monkeypatch, tmp_path, shots)
    assert 211 in {p.id for p in players} and len(players) == 12
    assert "Not in these screenshots, so kept: Paul Lson. If you dropped him, send League > Transactions" in sent[0]


def test_a_player_mine_lately_coming_back_is_a_correction_not_an_add(tmp_path):
    state = gm_state.load(tmp_path / "s.json")
    state["seen_mine"] = {"9": "2026-09-25"}
    players = [RosterPlayer(1, "A", "BOS", ["C"], "C"), RosterPlayer(9, "Murashov", "PIT", ["G"], "BN")]
    lines = ingest.count_new_players(state, {"teams": {}, "taken": []}, {1}, players, dt.date(2026, 10, 1))
    assert state["adds"] == [] and lines == ["Back on your roster, not counted as adds (yours within 30 days): "
                                             "Murashov."]
    common.remember_mine(state, players, dt.date(2026, 10, 1))
    assert state["seen_mine"] == {"1": "2026-10-01", "9": "2026-10-01"}


def test_the_2026_10_01_repair_undoes_the_totals_view_damage_once(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["adds"] = [{"id": None, "name": None, "date": "2026-10-01", "source": "done"},
                     {"id": 8475170, "name": "Brayden Schenn", "date": "2026-10-01", "source": "roster"}]
    players = [RosterPlayer(8480855, "Jack McBain", "UTA", ["C", "LW"], "C"),
               RosterPlayer(8475170, "Brayden Schenn", "NYI", ["C", "LW"], None)]
    league = {"teams": {}, "taken": []}
    repairs.apply(state, players, league)
    players.append(RosterPlayer(8483703, "Sergei Murashov", "PIT", ["G"], "BN"))  # re-added later: stays
    repairs.apply(state, players, league)  # each repair runs once
    assert [a["id"] for a in state["adds"]] == [None]
    assert [(p.name, p.slot) for p in players] == [("Jack McBain", "C"), ("Sergei Murashov", "BN")]
    assert league["waivers"] == {"8483703": "2026-10-03"} and len(state["repairs_done"]) == len(repairs.REPAIRS)


def test_the_2026_10_13_repair_restores_the_lineup_the_screenshots_cleared(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-13 forsberg slot unread"]
    players = [RosterPlayer(pid, str(pid), "TOR", ["C"], None) for pid in repairs.LINEUP_OCT_13]
    repairs.apply(state, players, {"teams": {}, "taken": []})
    assert {p.id: p.slot for p in players} == repairs.LINEUP_OCT_13


def test_the_2026_11_21_repair_forgets_the_box_score_read_off_one_page(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-11-21 stats api one page"]
    state["results"]["8"] = {"live": [{"through": "2026-11-19", "box": [74.0, 64.3], "yahoo": [74.8, 64.3]},
                                      {"through": "2026-11-20", "box": [0.0, 0.0], "yahoo": [149.45, 119.55]}]}
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert [c["box"] for c in state["results"]["8"]["live"]] == [[74.0, 64.3], None]


def test_the_2026_10_17_repair_dates_the_score_only_if_still_undated(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-17 no game unread"]
    state["live_score"] = {"at": "2026-10-17T03:47:39+00:00", "through": None, "score": [203.15, 196.85]}
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["live_score"]["through"] == "2026-10-17"
    state["repairs_done"].pop()
    state["live_score"] = {"at": "2026-10-17T09:00:00+00:00", "through": None, "score": [210.0, 200.0]}  # a newer one
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["live_score"]["through"] is None


def test_the_2026_10_18_repair_saves_week_2_standings_unless_newer_ones_came(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-18 week 2 standings"]
    state["standings"] = {"week": 1, "at": "2026-10-05", "teams": {"Nico's Groovy Team": {"w": 0, "l": 1, "t": 0, "pf": 163.85}}}
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["standings"]["week"] == 2 and len(state["standings"]["teams"]) == 16
    assert state["standings"]["teams"]["Nico's Groovy Team"] == {"w": 0, "l": 2, "t": 0, "pf": 369.35}
    assert state["results"]["2"]["yahoo_final"]["score"] == [205.50, 252.10]
    state["repairs_done"].pop()
    state["standings"] = {"week": 3, "at": "2026-10-19", "teams": {}}  # a newer screenshot: kept
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["standings"]["week"] == 3

def test_the_2026_10_05_repair_takes_stolarz_off_and_puts_misread_moves_back(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-05 stolarz misread"]
    state["adds"] = [{"id": 8476902, "name": "Esa Lindell", "date": "2026-10-01", "source": "done"},
                     {"id": 8476932, "name": "Anthony Stolarz", "date": "2026-09-30", "source": "transactions"}]
    state["league_adds"] = {"Gwp": ["2026-09-30", "2026-10-02", "2026-10-01"], "Lazy Lew": ["2026-10-02"] * 2}
    state["transactions_seen"] = {k: k[:16] for k in repairs.MISREAD_MOVES + ["2026-10-01T10:32|drop|gwp|astolarz"]}
    players = [RosterPlayer(pid, str(pid), "TOR", ["C"], None) for pid in repairs.LINEUP_OCT_5]
    players.append(RosterPlayer(8476932, "Anthony Stolarz", "TOR", ["G"], None))
    entry = lambda pid: {"id": pid, "name": str(pid), "team": "CAR", "positions": ["D"], "slot": None}
    league = {"teams": {"Gwp": {"players": [entry(8482100)]}, "Lazy Lew": {"players": [entry(8477496)]},
                        "Bottom three": {"players": []}}, "taken": []}
    repairs.apply(state, players, league)
    assert {p.id: p.slot for p in players} == repairs.LINEUP_OCT_5
    assert [a["name"] for a in state["adds"]] == ["Esa Lindell"]
    assert state["league_adds"] == {"Gwp": ["2026-09-30", "2026-10-02"], "Lazy Lew": ["2026-10-02"]}
    assert list(state["transactions_seen"]) == ["2026-10-01T10:32|drop|gwp|astolarz"]
    assert {t: [p["id"] for p in e["players"]] for t, e in league["teams"].items()} == {
        "Gwp": [8477496], "Lazy Lew": [], "Bottom three": [8482100]}


def test_the_2026_10_05_repair_saves_week_1_standings_unless_newer_ones_came(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-05 week 1 standings"]
    state["standings"] = {"week": 0, "at": "2026-10-03", "teams": {}}
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["standings"]["week"] == 1 and len(state["standings"]["teams"]) == 16
    assert state["standings"]["teams"]["Lazy Lew"] == {"w": 1, "l": 0, "t": 0, "pf": 244.5}
    assert state["results"]["1"]["yahoo_final"]["score"] == [163.85, 189.40]
    newer = {"week": 2, "at": "2026-10-12", "teams": {}}
    state["standings"], state["repairs_done"] = newer, state["repairs_done"][:-1]
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["standings"] is newer


def test_the_2026_10_03_repair_rebuilds_other_teams_adds_from_the_log(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = ["2026-10-01 totals view", "2026-10-01 murashov dropped"]
    state["transactions_seen"] = {
        "2026-09-30T22:30|add|bottomthree|anikishin": "2026-09-30T22:30",
        "2026-10-02T10:21|add/drop|lazylew|vpodkolzin,mwood": "2026-10-02T10:21",
        "2026-10-01T18:48|add/drop|nicosgroovyteam|jmcbain,bschenn": "2026-10-01T18:48",
        "2026-09-30T14:04|trade|pastasauce,vanillathunder|dcozens,jtavares": "2026-09-30T14:04",
        "2026-10-02T11:31|drop|bottomthree|ichernyshov": "2026-10-02T11:31",
        "2026-10-03T03:00|add|bottomthree|lcagnoni": "2026-10-03T03:00",  # Helsinki night: NHL date the 2nd
    }
    state["league_adds"] = {"Lazy Lew": ["2026-10-02"]}
    league = {"teams": {t: {"updated": "2026-09-29", "players": []} for t in ("Bottom three", "Lazy Lew")},
              "taken": []}
    repairs.apply(state, [], league)
    assert state["league_adds"] == {"Bottom three": ["2026-09-30", "2026-10-02"], "Lazy Lew": ["2026-10-02"]}
    assert league["moves_through"] == "2026-10-03T03:00" and teams.updated(league, "Lazy Lew") == "2026-10-03"


def test_done_on_a_stash_puts_him_in_his_ir_slot():
    players = [RosterPlayer(1, "Starter", "BOS", ["C"], "C")]
    rec = {"add": {"id": 11, "name": "Star", "team": "PIT", "positions": ["C"]}, "drop": None, "add_slot": "IR"}
    ingest.apply_add(players, rec)
    assert [(p.id, p.slot) for p in players] == [(1, "C"), (11, "IR")]
    ingest.apply_add(players, {"add": {"id": 12, "name": "Streamer", "team": "NYR", "positions": ["C"]},
                               "drop": None})
    assert players[-1].slot == "BN"


def test_the_season_odds_read_every_full_week_left_not_next_week_alone(monkeypatch):
    # 23 Nov 2026: next week's 53 player-games put me at 287 a week (league ~220),
    # and that one week stood in for the whole season: playoffs 100%, title 59%.
    from config.league import MY_TEAM
    heavy, light, partial = weeks.days(10), weeks.days(11), weeks.days(12)[:3]
    future = {d: [] for d in heavy + light + partial}
    spans = []

    def project(name, roster, ctx, span, lines, starters, long_run=False, **kw):
        spans.append(sorted(span))
        points = sum(40.0 if d in heavy else 30.0 for d in span)
        return matchup.TeamWeek(name, 0, points, 2 * points, 0, 0, 0, 1.0)

    monkeypatch.setattr(matchup, "project", project)
    players = [RosterPlayer(i, f"P{i}", "NYR", ["C"], "C") for i in range(14)]
    out = weekly.season_strengths(players, {"teams": {}}, None, future, {}, {})
    assert spans == [heavy + light]  # the partial week is left out
    assert out[MY_TEAM][0] == pytest.approx(7 * 35.0)  # the two weeks' average, not week 10's 280
    assert out[MY_TEAM][1] == pytest.approx((2 * 7 * 35.0) ** 0.5)

    from types import SimpleNamespace
    from config.league import SCHEDULE
    team = matchup.TeamWeek("t", 0, 200.0, 900.0, 40, 0, 4, 1.0)
    even = {t: (200.0, 30.0) for t in [*set(SCHEDULE), MY_TEAM]}
    skewed = {**even, MY_TEAM: (300.0, 30.0)}
    wk = SimpleNamespace(strengths=skewed, season_strengths=even, me=team, them=team)
    odds, _ = weekly.season_odds({"standings": None}, wk, 3)
    assert odds.playoffs < 0.9  # read from the season's strengths, not next week's


def test_the_plan_gives_the_season_odds_and_how_old_the_standings_are():
    from types import SimpleNamespace
    from config.league import MY_TEAM, SCHEDULE
    team = matchup.TeamWeek("t", 0, 200.0, 900.0, 40, 0, 4, 1.0)
    wk = SimpleNamespace(strengths={t: (200.0, 30.0) for t in [*set(SCHEDULE), MY_TEAM]}, me=team, them=team)
    state = {"standings": None}
    odds, note = weekly.season_odds(state, wk, 3)
    assert 0 < odds.playoffs < 1 and "No standings yet: everyone starts even" in note
    state["standings"] = {"week": 1, "teams": {MY_TEAM: {"w": 1, "l": 0, "t": 0, "pf": 210.0}}}
    assert "Standings through week 1: send a new screenshot" in weekly.season_odds(state, wk, 3)[1]
    state["standings"]["week"] = 2
    assert weekly.season_odds(state, wk, 3)[1] == ""
    assert weekly.season_odds(state, SimpleNamespace(strengths={}, me=team, them=team), 3)[0] is None


def _league_shots(monkeypatch, tmp_path, shots):
    updates = [_photo(name, 70 + i, WEEK1 + i) for i, name in enumerate(shots)]
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, updates)
    monkeypatch.setattr(telegram, "download_file", lambda token, file_id: file_id.encode())
    monkeypatch.setattr(screenshot, "read", lambda image, now=None: shots[image.decode()])
    league = {"teams": {t: {"updated": "2026-09-29", "players": []}
                        for t in ("Bahelin Boys", "Jättiläisentie Giants", "HAN-NES", "HC Bulju")}, "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    return state, sent


def test_standings_screenshots_are_saved_for_the_season_odds(monkeypatch, tmp_path):
    rows = [{"team": "Jattilaisentie Giants", "w": 2, "l": 1, "t": 0, "pf": 512.3},
            {"team": "Nico's Groovy Team", "w": 1, "l": 2, "t": 0, "pf": 430.15},
            {"team": "Nobody", "w": 0, "l": 3, "t": 0, "pf": 1.0}]
    state, sent = _league_shots(monkeypatch, tmp_path, {"s": {"kind": "standings", "rows": rows}})
    assert state["standings"]["week"] == 3
    assert state["standings"]["teams"]["Jättiläisentie Giants"] == {"w": 2, "l": 1, "t": 0, "pf": 512.3}
    assert sent[0].startswith("Standings saved: 2 of 16 teams, 3 weeks played. You: 1-2-0, 430.15 points for.")
    assert "Scroll down and send the rest" in sent[0] and "Couldn't match: Nobody" in sent[0]


def test_all_matchups_screenshots_save_the_weeks_pairings_and_scores(monkeypatch, tmp_path):
    def shot(teams, pairs):
        return {"kind": "scoreboard", "week": 1, "pairs": pairs,
                "teams": [{"team": t, "score": 90.0 + i, "projected": 170.0} for i, t in enumerate(teams)]}
    shots = {"a": shot(["Nico's Groovy Team", "Bahelin Boys", "HAN-NES"], [(0, 1)]),
             "b": shot(["HAN-NES", "HC Bulju"], [(0, 1)])}  # scrolled on: HAN-NES paired now
    state, sent = _league_shots(monkeypatch, tmp_path, shots)
    week = state["league_weeks"]["1"]
    assert week["pairs"] == [["Bahelin Boys", "Nico's Groovy Team"], ["HAN-NES", "HC Bulju"]]
    assert week["scores"]["HC Bulju"]["score"] == 91.0 and len(week["scores"]) == 4
    # The latest score, and the first one seen kept for checking Yahoo's forecast.
    assert week["scores"]["HAN-NES"]["score"] == 90.0 and week["scores"]["HAN-NES"]["first"]["score"] == 92.0
    assert sent == ["Week 1 matchups: 2 of 8 pairings, 4 of 16 scores saved."]


def test_the_week_1_board_repair_names_every_team_once(tmp_path):
    from config.league import MY_TEAM, SCHEDULE
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-03 week 1 board and standings"]
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert {t for pair in state["league_weeks"]["1"]["pairs"] for t in pair} == set(SCHEDULE) | {MY_TEAM}
    assert len(state["league_weeks"]["1"]["scores"]) == 16 and state["standings"]["week"] == 0


def test_the_weeks_first_plan_records_our_projection_of_every_team_once(monkeypatch, tmp_path):
    from types import SimpleNamespace
    team_week = lambda name, e: matchup.TeamWeek(name=name, so_far=0.0, expected=e, variance=400.0, player_games=40,
                                                  goalie_games_so_far=0, goalie_starts_left=5.0,
                                                  goalie_min_prob=0.9, by_day={}, lineups={})
    monkeypatch.setattr(matchup, "project", lambda name, *a, **k: team_week(name, 180.0))
    wk = SimpleNamespace(me=team_week("me", 227.1), them=team_week("Retrot Chicken Wings", 194.0), ctx=None,
                         schedule={}, lines={}, starters={})
    league = {"teams": {"Retrot Chicken Wings": {"players": []}, "Gwp": {"players": []}}, "taken": []}
    state = gm_state.load(tmp_path / "s.json")
    now = dt.datetime(2026, 10, 5, 9, 0, tzinfo=dt.timezone.utc)
    weekly.record_league(state, league, 2, "Retrot Chicken Wings", wk, now)
    ours = state["league_weeks"]["2"]["ours"]
    assert ours["teams"]["Nico's Groovy Team"] == {"expected": 227.1, "sd": 20.0, "so_far": 0.0}
    assert ours["teams"]["Retrot Chicken Wings"]["expected"] == 194.0 and ours["teams"]["Gwp"]["expected"] == 180.0
    wk.me = team_week("me", 250.0)  # Wednesday's plan doesn't overwrite Monday's forecast
    weekly.record_league(state, league, 2, "Retrot Chicken Wings", wk, now + dt.timedelta(days=2))
    assert state["league_weeks"]["2"]["ours"]["teams"]["Nico's Groovy Team"]["expected"] == 227.1


def test_a_matchup_of_another_week_changes_no_roster_or_score(monkeypatch, tmp_path):
    shot = {**_matchup_shot([_row(i) for i in range(12)]), "week": 2}  # the picker on next week
    state, players, league, sent = _matchup(monkeypatch, tmp_path, {"top": shot})
    assert all(p.slot == "BN" for p in players) and state["live_score"] is None
    assert sent == ["Those screenshots show week 2, not this week (1): rosters and score unchanged."]


def test_a_past_weeks_matchup_is_kept_as_yahoos_final_only(monkeypatch):
    from types import SimpleNamespace
    state = {"results": {}, "matchup_shots": {}}
    sent = []
    draft = {"week": 1, "labels": ["BAHELIN BOYS"], "score": (62.0, 118.0), "at": "2026-10-05T07:00:00+00:00",
             "rows": []}
    ingest.other_week(state, draft, None, 2, SimpleNamespace(send=sent.append))
    assert state["results"]["1"]["yahoo_final"]["score"] == [62.0, 118.0]
    assert state["results"]["1"]["opponent"] == "Bahelin Boys" and state["matchup_shots"] is None
    assert sent[0].startswith("Week 1 (a past week): 62.00 - 118.00 saved as Yahoo's final.")


def test_yahoos_final_after_the_report_corrects_the_result(monkeypatch):
    from types import SimpleNamespace
    from state import repairs
    box = {"score": [221.45, 222.65], "goalie_min": [True, True], "at": "2026-10-26T10:00+00:00",
           "source": "box scores"}
    state = {"results": {"4": {"opponent": "Jättiläisentie Giants", "final": dict(box),
                               "value": {"actual": 221.45, "added": 27.7, "margin": -1.2}}}, "matchup_shots": {}}
    sent = []
    draft = {"week": 4, "labels": ["JÄTTILÄISENTIE GIANTS"], "score": (221.6, 209.65),
             "at": "2026-10-26T04:49:07+00:00", "rows": []}
    ingest.other_week(state, draft, None, 5, SimpleNamespace(send=sent.append))
    week = state["results"]["4"]
    assert week["final"]["score"] == [221.6, 209.65] and week["final"]["source"] == "yahoo"
    assert week["value"]["margin"] == 11.95
    assert sent[0].startswith("Week 4 (a past week): 221.60 - 209.65 saved as Yahoo's final: you won. "
                              "Monday's report had 221 - 223 from box scores; corrected.")
    # The repair does the same for a final saved before the report read it.
    state = {"results": {"4": {"final": dict(box), "yahoo_final": {"score": [221.6, 209.65], "at": "x"}},
                         "5": {"opponent": "Viktorios"}}}
    repairs._yahoo_finals(state, [], {})
    assert state["results"]["4"]["final"]["score"] == [221.6, 209.65] and "final" not in state["results"]["5"]


def test_scrolled_all_matchups_take_the_week_of_the_labeled_one(monkeypatch, tmp_path):
    def shot(week, teams):
        return {"kind": "scoreboard", "week": week, "pairs": [(0, 1)],
                "teams": [{"team": t, "score": 100.0, "projected": 170.0} for t in teams]}
    shots = {"a": shot(1, ["Nico's Groovy Team", "Bahelin Boys"]), "b": shot(None, ["HAN-NES", "HC Bulju"])}
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 6))  # week 2 now; these are week 1
    state, _ = _league_shots(monkeypatch, tmp_path, shots)
    assert set(state["league_weeks"]["1"]["scores"]) == {"Nico's Groovy Team", "Bahelin Boys", "HAN-NES", "HC Bulju"}
    assert "2" not in state["league_weeks"]


def test_older_standings_dont_replace_newer_ones(monkeypatch, tmp_path):
    rows = [{"team": "Bahelin Boys", "w": 1, "l": 0, "t": 0, "pf": 200.0},
            {"team": "HAN-NES", "w": 0, "l": 1, "t": 0, "pf": 150.0},
            {"team": "HC Bulju", "w": 1, "l": 0, "t": 0, "pf": 180.0}]
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    state["standings"] = {"week": 2, "teams": {"Bahelin Boys": {"w": 2, "l": 0, "t": 0, "pf": 400.0}}, "at": "x"}
    state["standings_rows"] = rows
    ingest.finish_standings(state, {"teams": {t: {} for t in ("Bahelin Boys", "HAN-NES", "HC Bulju")}},
                            common.Outbox(settings))
    assert state["standings"]["week"] == 2 and "kept the newer ones" in sent[0]


def test_a_team_page_sent_without_opp_goes_to_the_team_whose_players_it_shows(monkeypatch, tmp_path):
    settings, state, players, sent = _screenshots(monkeypatch, tmp_path, [_photo("top", 9), _photo("bottom", 10)])
    shown = {p["id"] for p in SHOT_REGISTRY}
    league = {"teams": {"Bahelin Boys": {"updated": "2026-09-29", "players": [
        {"id": i, "name": "x", "team": "BOS", "positions": ["C"], "slot": None} for i in sorted(shown)[:10]]}},
        "taken": []}
    ingest.process_updates(settings, state, players, league, common.Outbox(settings))
    assert [p.id for p in players] == [1, 2]  # mine untouched
    assert len(league["teams"]["Bahelin Boys"]["players"]) == 12 and state["adds"] == []


def test_the_websites_orig_proj_is_saved_for_its_week_any_time(monkeypatch, tmp_path):
    shot = {"kind": "web_matchup", "teams": ("Nico'sGroovy Team", "BahelinBoys"), "score": (87.4, 114.25),
            "orig": (188.2, 165.01), "live": (175.62, 166.68), "week": None}
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 6))  # week 2: Bahelin Boys were week 1's
    state, sent = _league_shots(monkeypatch, tmp_path, {"w": shot})
    assert state["results"]["1"]["yahoo_orig"] == [188.2, 165.01]
    assert state["league_weeks"]["1"]["scores"]["Bahelin Boys"] == {"orig_proj": 165.01, "live_proj": 166.68}
    assert sent == ["Week 1: Yahoo's original projection saved, Nico's Groovy Team 188.20 - Bahelin Boys 165.01."]


def test_the_week_1_orig_proj_repair(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-03 week 1 orig proj"]
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert state["results"]["1"]["yahoo_orig"] == [188.2, 165.01]
    assert state["league_weeks"]["1"]["scores"]["Nico's Groovy Team"]["orig_proj"] == 188.2


def test_week_1s_rebuilt_forecast_is_marked_retro(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-03 week 1 retro forecast"]
    repairs.apply(state, [], {"teams": {}, "taken": []})
    ours = state["league_weeks"]["1"]["ours"]
    assert len(ours["teams"]) == 16 and ours["retro"].startswith("rebuilt")
    assert ours["teams"]["Nico's Groovy Team"]["expected"] == 160.91
    assert state["results"]["1"]["retro"]["win"] == pytest.approx(0.509, abs=0.001)


def test_later_points_weigh_a_typical_week_not_the_days_left():
    from config.league import MY_TEAM
    strengths = {MY_TEAM: (300.0, 30.0), "A": (290.0, 30.0), "B": (280.0, 40.0), "C": (310.0, 20.0)}
    # Mine and an average team's full-week spread: sqrt(30^2 + (30^2 + 40^2 + 20^2) / 3).
    assert weekly.typical_sigma(strengths, 25.8) == pytest.approx((900 + 2900 / 3) ** 0.5)
    assert weekly.typical_sigma({MY_TEAM: (300.0, 30.0)}, 25.8) == 25.8  # rosters unknown: the days left's


def test_a_player_back_from_ir_takes_the_spot_cheapest_to_lose_before_any_add():
    from engine import matchup as m
    roster = [RosterPlayer(i, f"P{i}", "SJS", ["C"], "C") for i in range(1, 13)]
    roster += [RosterPlayer(13, "G13", "SJS", ["G"], "G"), RosterPlayer(14, "G14", "SJS", ["G"], "G")]
    roster.append(RosterPlayer(99, "Macklin Celebrini", "SJS", ["C"], "IR+"))
    seen = []

    def costs(r):  # matchup.cut_costs: here P5 is the cheapest skater, the goalies cheaper still
        seen.append(sorted(p.id for p in m.active(r)))
        return {p.id: (0.0 if p.is_goalie else 1.0 if p.id == 5 else 2.0) for p in m.active(r)}

    planned, steps = weekly.activate_returns(roster, [roster[-1]], costs)
    assert [(b.name, d.name) for b, d in steps] == [("Macklin Celebrini", "P5")]  # never a goalie of two
    assert 99 in seen[0]  # judged with him back in the lineup
    assert len(planned) == m.ACTIVE_SPOTS and next(p for p in planned if p.id == 99).slot == "BN"
    _, steps = weekly.activate_returns(roster[1:], [roster[-1]], costs)  # an open spot: no drop
    assert steps[0][1] is None


def test_the_2026_10_12_repair_puts_eriksson_ek_on_the_opponents_roster_unless_placed(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-12 eriksson ek unread"]
    league = {"teams": {"Löllöt Höntsääjät": {"players": []}, "Gwp": {"players": []}}, "taken": [8478493]}
    repairs.apply(state, [], league)  # marked taken (Nico's /taken), on no roster
    assert [p["name"] for p in league["teams"]["Löllöt Höntsääjät"]["players"]] == ["Joel Eriksson Ek"]
    assert league["taken"] == []
    state["repairs_done"].pop()
    gwp = {"id": 8478493, "name": "Joel Eriksson Ek", "team": "MIN", "positions": ["C"], "slot": None}
    league = {"teams": {"Löllöt Höntsääjät": {"players": []}, "Gwp": {"players": [gwp]}}, "taken": []}
    repairs.apply(state, [], league)  # a later read put him elsewhere: left alone
    assert league["teams"]["Löllöt Höntsääjät"]["players"] == []


def test_why_command_answers_from_the_latest_board(monkeypatch, tmp_path):
    message = {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/why Kelly"}}
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [message])
    from bot import board, messages
    monkeypatch.setattr(board, "load", lambda: {"board": 1})
    monkeypatch.setattr(messages, "why_text", lambda b, q: f"why {q} from {b}")
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert sent == ["why Kelly from {'board': 1}"]
    message["message"]["text"] = "/why"
    sent.clear()
    ingest.process_updates(settings, state, players, {"teams": {}, "taken": []}, common.Outbox(settings))
    assert sent[0].startswith("Who? Send /why")


def test_new_standings_keep_each_weeks_points_for(monkeypatch, tmp_path):
    rows = [{"team": "Bahelin Boys", "w": 1, "l": 0, "t": 0, "pf": 200.0},
            {"team": "HAN-NES", "w": 0, "l": 1, "t": 0, "pf": 150.0}]
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    state["standings_rows"] = rows
    ingest.finish_standings(state, {"teams": {t: {} for t in ("Bahelin Boys", "HAN-NES")}}, common.Outbox(settings))
    assert state["league_weeks"]["1"]["points_for"] == {"Bahelin Boys": 200.0, "HAN-NES": 150.0}


def test_the_2026_10_21_repairs_backfill_the_scoreboard_and_points_for(tmp_path):
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if not name.startswith("2026-10-21")]
    state["my_days"] = {"2026-10-20": [1, 2]}  # recorded by the bot itself: kept
    state["standings"] = {"week": 3, "at": "2026-10-19", "teams": {"Lazy Lew": {"w": 3, "l": 0, "t": 0, "pf": 736.45}}}
    repairs.apply(state, [], {"teams": {}, "taken": []})
    assert len(state["draft_roster"]) == 14 and state["draft_roster"][10]["name"] == "Brayden Schenn"
    days = state["my_days"]
    assert len(days) == 22 and days["2026-10-20"] == [1, 2]
    assert 8480807 not in days["2026-09-29"] and 8475170 in days["2026-09-30"]  # Samuelsson on IR+, Schenn drafted
    assert 8481596 in days["2026-10-07"] and 8484801 not in days["2026-10-07"]  # Pinto in, Celebrini on IR
    assert 8476455 in days["2026-10-19"] and 8485406 not in days["2026-10-19"]  # Landeskog for Martone
    assert all(str(i) in state["my_players"] for ids in days.values() for i in ids if i > 2)
    pf = {w: v["points_for"] for w, v in state["league_weeks"].items()}
    assert pf["1"]["Lazy Lew"] == 244.5 and pf["2"]["Lazy Lew"] == 488.2 and pf["3"]["Lazy Lew"] == 736.45


def test_the_2026_10_22_repair_saves_hc_buljus_team_page(tmp_path):
    from league import positions
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-22 hc bulju team page"]
    league = {"teams": {"HC Bulju": {"updated": "2026-09-29", "players": [
                  {"id": 8480893, "name": "Kirill Marchenko", "team": "CBJ", "positions": ["RW"], "slot": None}]},
                        "Gwp": {"updated": "2026-09-29", "players": [
                  {"id": 8476958, "name": "Jaccob Slavin", "team": "CAR", "positions": ["D"], "slot": None}]}},
              "taken": [8478469]}
    repairs.apply(state, [], league)
    bulju = league["teams"]["HC Bulju"]
    assert bulju["updated"] == "2026-10-22" and len(bulju["players"]) == 15
    assert all(p["slot"] is None for p in bulju["players"])  # other teams' slots aren't kept
    marchenko = next(p for p in bulju["players"] if p["id"] == 8480893)
    assert marchenko["team"] == "TOR" and marchenko["positions"] == ["LW", "RW"]
    assert league["teams"]["Gwp"]["players"] == [] and league["taken"] == []  # Slavin and Chabot are HC Bulju's
    assert positions.load()[8476389] == ["C", "RW"]  # Trocheck's RW learned


def test_my_roster_is_recorded_each_day_for_the_scoreboard(monkeypatch, tmp_path):
    settings, state, players, sent, _ = _setup(monkeypatch, tmp_path, [])
    monkeypatch.setattr(nhl_client, "games_on", lambda d: [])
    weekly.snapshot_rosters(state, players, {"teams": {}, "taken": []}, NOW)
    assert state["my_days"]["2026-10-01"] == [1, 2]
    assert state["my_players"]["2"] == {"name": "B", "team": "TOR", "positions": ["C"]}


def test_the_drafted_rosters_forecast_is_kept_only_with_the_weeks_first_plan(monkeypatch, tmp_path):
    state = gm_state.load(tmp_path / "s.json")
    state["draft_roster"] = [{"id": 1, "name": "A", "team": "BOS", "positions": ["C"]}]
    me = matchup.TeamWeek("me", 0.0, 200.0, 900.0, 30, 0, 4.0, 0.95)
    them = matchup.TeamWeek("them", 0.0, 190.0, 900.0, 30, 0, 4.0, 0.95)
    projected = []
    monkeypatch.setattr(matchup, "project", lambda name, roster, *a, **k: projected.append(roster) or
                        dataclasses.replace(me, expected=185.0))
    wk = type("Wk", (), {"ctx": None, "schedule": {}, "lines": {}, "starters": {}})()
    weekly.record_plan(state, 2, "R", me, them, NOW)
    weekly.record_drafted(state, 2, wk)
    assert state["results"]["2"]["first"]["drafted"] == 185.0 and [p.id for p in projected[0]] == [1]
    state["results"]["3"] = {}
    weekly.record_plan(state, 3, "R", me, them, NOW)
    weekly.record_plan(state, 3, "R", me, them, NOW + dt.timedelta(days=2))  # a later plan: no forecast
    weekly.record_drafted(state, 3, wk)
    assert "drafted" not in state["results"]["3"]["first"]


def test_the_2026_10_28_repair_gives_cooley_yahoos_c_lw(tmp_path):
    from league import positions
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-28 cooley positions"]
    league = {"teams": {"Bottom three": {"players": [{"id": repairs.COOLEY, "name": "Logan Cooley", "team": "UTA",
                                                      "positions": ["C"], "slot": None}]}}, "taken": []}
    repairs.apply(state, [], league)
    assert league["teams"]["Bottom three"]["players"][0]["positions"] == ["C", "LW"]
    assert positions.load()[repairs.COOLEY] == ["C", "LW"]


def test_the_2026_10_30_repair_saves_randys_team_page(tmp_path):
    from league import positions
    from state import repairs
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-30 randy team page"]
    league = {"teams": {"Randy": {"updated": "2026-09-29", "players": [
        {"id": 8482259, "name": "Bobby McMann", "team": "SEA", "positions": ["LW", "RW"], "slot": None}]}},
        "taken": [8483521]}
    repairs.apply(state, [], league)
    randy = league["teams"]["Randy"]
    assert randy["updated"] == "2026-10-30" and len(randy["players"]) == 15
    assert 8482259 not in {p["id"] for p in randy["players"]} and league["taken"] == []
    assert positions.load()[8483521] == ["D"] and positions.load()[8476883] == ["G"]


def test_a_team_page_with_another_teams_players_sends_its_missing_players_there(monkeypatch):
    monkeypatch.setattr(common, "nhl_today", lambda: dt.date(2026, 10, 28))
    sent = []
    outbox = type("Out", (), {"send": lambda self, text, *a, **k: sent.append(text)})()
    p = lambda i, name: {"id": i, "name": name, "team": "PIT", "positions": ["C"], "slot": None}
    league = {"teams": {"Viktorios": {"updated": "2026-09-29", "players": [p(1, "Sidney Crosby"), p(2, "Leo Carlsson")]},
                        "Bellova": {"updated": "2026-09-29", "players": [p(3, "Matthew Tkachuk"), p(4, "Robert Thomas")]}},
              "taken": []}
    shown = [RosterPlayer(2, "Leo Carlsson", "ANA", ["C"], None), RosterPlayer(3, "Matthew Tkachuk", "FLA", ["LW"], None)]
    ingest.save_team("Viktorios", parse.Found(players=shown), league, outbox)
    assert {q["id"] for q in league["teams"]["Bellova"]["players"]} == {1, 4}
    assert "A trade with Bellova? Matthew Tkachuk came from them, so Sidney Crosby went to them" in sent[0]
    # Only players new from nowhere (adds): the missing ones were dropped, free agents.
    league["teams"]["Viktorios"]["players"].append(p(5, "Boone Jenner"))
    ingest.save_team("Viktorios", parse.Found(players=shown + [RosterPlayer(6, "X Y", "WSH", ["C"], None)]),
                     league, outbox)
    assert 5 not in teams.rostered_ids(league) and "trade" not in sent[1]


def test_the_2026_10_31_repair_gives_crosby_back_to_bellova(tmp_path):
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-10-31 crosby to bellova"]
    league = {"teams": {"Bellova": {"updated": "2026-09-29", "players": []}}, "taken": []}
    repairs.apply(state, [], league)
    assert [q["name"] for q in league["teams"]["Bellova"]["players"]] == ["Sidney Crosby"]
    assert repairs.CROSBY in teams.rostered_ids(league)


def test_a_matchup_keeps_the_opponents_ir_players_and_flags_a_trade():
    # 2026-11-01: Yahoo's matchup view leaves out IR slots, so Morrissey (IR+) read as a free
    # agent; Viktorios showed Cooley and Dubois, Bottom three's, and Bedard, gone to them, too.
    p = lambda i, name: {"id": i, "name": name, "team": "ANA", "positions": ["C"], "slot": None}
    league = {"teams": {"Viktorios": {"updated": "2026-10-31", "players": [
                  p(1, "Leo Carlsson"), p(2, "Connor Bedard"), p(3, "Josh Morrissey")]},
                        "Bottom three": {"updated": "2026-10-31", "players": [p(4, "Logan Cooley"), p(5, "Jack Eichel")]}},
              "taken": []}
    shown = [RosterPlayer(1, "Leo Carlsson", "ANA", ["C"], "C"), RosterPlayer(4, "Logan Cooley", "UTA", ["C"], "BN")]
    lines = ingest.save_opponent(league, "Viktorios", shown, dt.date(2026, 11, 1))
    viktorios = {q["id"]: q for q in league["teams"]["Viktorios"]["players"]}
    assert set(viktorios) == {1, 2, 3, 4} and viktorios[4]["slot"] is None  # none of them a free agent
    assert [q["id"] for q in league["teams"]["Bottom three"]["players"]] == [5]
    assert lines[0] == "Viktorios: new: Logan Cooley."
    assert "kept (Yahoo's matchup leaves out IR slots): Connor Bedard, Josh Morrissey" in lines[1]
    assert "Logan Cooley came from Bottom three: a trade? Send Viktorios's team page" in lines[2]
    # More missing than the two IR slots: not a matter of slots, so they're gone.
    league["teams"]["Viktorios"]["players"] += [p(6, "A B"), p(7, "C D")]
    lines = ingest.save_opponent(league, "Viktorios", shown, dt.date(2026, 11, 1))
    assert {q["id"] for q in league["teams"]["Viktorios"]["players"]} == {1, 4} and "gone: " in lines[0]
    # No trade: one in IR, one dropped for the new one (an add/drop keeps the count).
    league = {"teams": {"Viktorios": {"updated": "2026-10-31", "players": [p(1, "Leo Carlsson"), p(3, "Josh Morrissey"),
                                                                           p(8, "Dropped Guy")]}},
              "taken": [], "waivers": {"8": "2026-10-31"}}
    shown = [RosterPlayer(1, "Leo Carlsson", "ANA", ["C"], "C"), RosterPlayer(9, "New Guy", "ANA", ["C"], "BN")]
    lines = ingest.save_opponent(league, "Viktorios", shown, dt.date(2026, 11, 1))
    assert {q["id"] for q in league["teams"]["Viktorios"]["players"]} == {1, 3, 9}  # the drop known from waivers
    assert lines[0] == "Viktorios: new: New Guy; gone: Dropped Guy." and "trade" not in " ".join(lines)


def test_a_matchup_keeps_the_opponents_ir_slot():
    # 2026-12-07: Pastasauce's Sherwood was shown in IR, but every slot was cleared, so he
    # was projected for 16.7 points he can't score.
    p = lambda i, name: {"id": i, "name": name, "team": "SJS", "positions": ["LW"], "slot": None}
    league = {"teams": {"Pastasauce": {"updated": "2026-12-01", "players": [p(1, "Will Cuylle"), p(2, "Kiefer Sherwood")]}},
              "taken": []}
    shown = [RosterPlayer(1, "Will Cuylle", "NYR", ["LW"], "RW"), RosterPlayer(2, "Kiefer Sherwood", "SJS", ["LW"], "IR")]
    ingest.save_opponent(league, "Pastasauce", shown, dt.date(2026, 12, 7))
    slots = {q["id"]: q["slot"] for q in league["teams"]["Pastasauce"]["players"]}
    assert slots == {1: None, 2: "IR"}
    assert [q.id for q in active(teams.players(league, "Pastasauce"))] == [1]


def test_sherwood_in_ir_repair():
    from state import repairs
    league = {"teams": {"Pastasauce": {"updated": "2026-12-01", "players": [
        {"id": repairs.SHERWOOD, "name": "Kiefer Sherwood", "team": "SJS", "positions": ["LW", "RW"], "slot": None}]}}}
    state = {}
    repairs._sherwood_in_ir(state, [], league)
    assert league["teams"]["Pastasauce"]["players"][0]["slot"] == "IR" and state["plan_check"]


def test_other_teams_players_follow_nhl_trades(monkeypatch):
    from bot import daily
    monkeypatch.setattr(daily.nhl_client, "current_rosters", lambda: [{"id": 8476945, "team": "NJD"}])
    league = {"teams": {"Vantaa": {"players": [{"id": 8476945, "name": "Connor Hellebuyck", "team": "WPG"},
                                               {"id": 9, "name": "Unlisted", "team": "BOS"}]}}}
    mine = [RosterPlayer(8476945, "Connor Hellebuyck", "WPG", ["G"], "G")]
    daily.sync_teams(mine, league)
    assert mine[0].team == "NJD" and [q["team"] for q in league["teams"]["Vantaa"]["players"]] == ["NJD", "BOS"]


def test_saved_rosters_take_the_yahoo_positions_shown_since():
    # 2026-11-25: Bellova's Granlund saved as C only; positions.json knew C,LW, but the
    # plan read the saved roster and benched him behind two Cs (their week 17 points low).
    from bot import daily
    league = {"teams": {"Bellova": {"players": [
        {"id": 8475798, "name": "Mikael Granlund", "team": "ANA", "positions": ["C"], "slot": None},
        {"id": 5, "name": "Never Shown", "team": "BOS", "positions": ["D"], "slot": None}]}}}
    mine = [RosterPlayer(7, "Mine", "WPG", ["RW"], "RW")]
    known = {8475798: ["C", "LW"], 7: ["LW", "RW"]}
    assert daily.sync_positions(mine, league, known) == ["Mine RW -> LW/RW", "Mikael Granlund C -> C/LW"]
    assert mine[0].positions == ["LW", "RW"]
    assert [q["positions"] for q in league["teams"]["Bellova"]["players"]] == [["C", "LW"], ["D"]]
    assert daily.sync_positions(mine, league, known) == []


def test_the_2026_11_01_repair_puts_back_the_players_read_as_free_agents(tmp_path):
    state = gm_state.load(tmp_path / "s.json")
    state["repairs_done"] = [name for name, _ in repairs.REPAIRS if name != "2026-11-01 league rosters oct 31"]
    gwp = [{"id": 8477933, "name": "Sam Reinhart", "team": "FLA", "positions": ["RW"], "slot": None}]
    vantaa = [{"id": 8476945, "name": "Connor Hellebuyck", "team": "WPG", "positions": ["G"], "slot": None}]
    league = {"teams": {t: {"updated": "2026-10-31", "players": []} for t, *_ in repairs.LEAGUE_OCT_31_MISSING}
              | {"Gwp": {"updated": "2026-09-29", "players": gwp}, "Vantaa": {"updated": "2026-09-29", "players": vantaa}},
              "taken": [8484144]}
    repairs.apply(state, [], league)
    assert [q["name"] for q in league["teams"]["Jättiläisentie Giants"]["players"]] == ["Bowen Byram", "Owen Tippett"]
    assert league["taken"] == [] and 8484144 in {q["id"] for q in league["teams"]["Bottom three"]["players"]}
    assert gwp[0]["positions"] == ["C", "RW"] and vantaa[0]["team"] == "NJD"
    from league import positions
    assert positions.load()[8475172] == ["C", "LW", "RW"] and positions.load()[8477504] == ["D"]


def test_the_lazy_lew_screenshot_taken_for_bellova_is_put_back():
    from state import repairs
    p = lambda i, name: {"id": i, "name": name, "team": "CHI", "positions": ["C"], "slot": None}
    league = {"teams": {"Bellova": {"updated": "2026-11-30", "players": [p(repairs.NAZAR, "Frank Nazar")]},
                        "Lazy Lew": {"updated": "2026-11-29", "players": [p(8480012, "Elias Pettersson")]}},
              "taken": []}
    live = {"at": repairs.LAZY_LEW_SHOT, "week": 9, "opponent": "Bellova", "through": None,
            "score": [0.0, 0.0], "projected": [294.07, 233.52], "goalies": [0.0, 0.0]}
    state = {"live_score": live, "results": {"10": {"first": {"at": "2026-11-30T04:48+00:00"}}},
             "league_weeks": {}, "move_forecasts": {"1:2": {"at": "2026-11-30T04:48+00:00"}},
             "pending": {"add-2026-11-30-0448-8480801": {}},
             "plan": {"at": "2026-11-30T04:48+00:00", "moves": [{"key": "8480801:8476483"}]}}
    repairs._lazy_lew_as_bellova(state, [], league)
    assert {q["name"] for q in league["teams"]["Lazy Lew"]["players"]} == {"Frank Nazar", "Elias Pettersson"}
    assert len(league["teams"]["Bellova"]["players"]) == 14
    assert state["live_score"]["week"] == 10 and state["live_score"]["opponent"] == "Lazy Lew"
    assert state["results"]["9"]["yahoo_final"]["score"] == [219.4, 241.6]
    assert "first" not in state["results"]["10"] and not state["move_forecasts"] and not state["pending"]
    assert state["plan"]["moves"] == [] and state["week_requested"]


def test_yahoos_ir_tags_read_as_ir_not_out():
    """2026-12-18: Samuelsson, IR in Yahoo, was read as "out" (Yahoo's O, IR+ only), so the
    empty IR slot looked closed to him. Yahoo's IR tags now read as DFO's "ir": IR-slot eligible
    and on the IR return curve; O and SUSP stay "out"."""
    from clients.dfo_lines import LineInfo
    from engine import availability, ir
    from league.parse import Found
    state = {"injury_tags": {}}
    found = Found(players=[RosterPlayer(i, n, "BUF", ["D"]) for i, n in enumerate(["A", "B", "C", "D"], 1)],
                  injury={1: "IR", 2: "IR-LT", 3: "O", 4: "SUSP"})
    lines = ingest.note_yahoo_tags(state, found, dt.date(2026, 12, 18))
    assert [state["injury_tags"][str(i)]["status"] for i in range(1, 5)] == ["ir", "ir", "out", "out"]
    assert lines[0] == "A: on IR, from Yahoo."
    tagged = LineInfo(injury=state["injury_tags"]["1"]["status"])  # as common.team_lines lays it over the chart
    assert ir.likely_status(tagged) == "IR" and availability._injured(tagged) == "IR"
    assert ir.slot_for(ir.likely_status(tagged), ["IR", "IR+"]) == "IR"
    assert ir.slot_for(ir.likely_status(LineInfo(injury="out")), ["IR"]) is None


def test_samuelssons_out_tag_is_repaired_to_ir():
    state = {"injury_tags": {"8480807": {"name": "Mattias Samuelsson", "team": "BUF", "status": "out",
                                         "date": "2026-12-18", "source": "yahoo"}}}
    repairs._samuelsson_ir_tag(state, [], {})
    assert state["injury_tags"]["8480807"]["status"] == "ir" and state["plan_check"]
    repairs._samuelsson_ir_tag({"injury_tags": {}}, [], {})  # already lapsed: nothing to do


def test_the_trade_market_goes_out_once_a_week_on_tuesday_afternoons_until_the_deadline():
    utc = dt.timezone.utc
    state = {"trade_market": {}}
    tue = dt.datetime(2026, 12, 22, 10, 30, tzinfo=utc)  # Tue 12:30 Helsinki
    assert daily.market_due(state, tue)
    assert not daily.market_due(state, tue - dt.timedelta(hours=1))  # before noon
    assert not daily.market_due(state, tue + dt.timedelta(days=1))  # Wednesday
    state["trade_market"]["sent_week"] = weeks.week_of(dt.date(2026, 12, 22))
    assert not daily.market_due(state, tue + dt.timedelta(hours=2))  # sent this week
    assert not daily.market_due({}, dt.datetime(2027, 3, 9, 10, 30, tzinfo=utc))  # past the deadline


def test_the_trade_market_step_keeps_plain_json_and_sends_once(monkeypatch):
    utc = dt.timezone.utc
    monkeypatch.setattr(daily.nhl_client, "games_on", lambda d: [])
    monkeypatch.setattr(daily.nhl_client, "current_teams", lambda: [])
    monkeypatch.setattr(daily.common, "team_lines", lambda *a: {})
    monkeypatch.setattr(daily, "free_agents", lambda players, league: [])
    monkeypatch.setattr(daily, "add_price", lambda: None)
    monkeypatch.setattr(daily.draft, "rounds", lambda: {})
    monkeypatch.setattr(daily, "playoff_swaps", lambda *a: [{"give": "C", "get": "D", "give_games": 9, "get_games": 11,
                                                             "partner": "Them", "me": 0.5, "me_playoffs": 3.6,
                                                             "pool": 0.012}])
    monkeypatch.setattr(daily.trade, "market", lambda *a: {
        "trades": [{"partner": "Them", "give": [{"name": "A", "pace": None, "proj": None, "playoff_games": 9}],
                    "get": [{"name": "B", "pace": None, "proj": None, "playoff_games": 11}],
                    "me": 2.0, "them": -0.5, "win_even": 0.55, "my_adds": []}],
        "sell_high": [], "buy_low": [], "horizon_weeks": 6, "playoff_games_max": 11})
    sent = []

    class _Outbox:
        def send(self, text, **kw):
            sent.append(text)

    state = {"trade_market": {}}
    league = {"teams": {}, "moves_through": "2026-12-20T11:15"}
    tue = dt.datetime(2026, 12, 22, 10, 30, tzinfo=utc)
    for minutes in (0, 30):
        daily.trade_market_step(state, [], league, tue + dt.timedelta(minutes=minutes), _Outbox(), lambda d: None)
    assert len(sent) == 1 and "A</b>  ➕ <b>B" in sent[0]
    sun = dt.datetime(2026, 12, 27, 18, tzinfo=utc)
    daily.trade_market_step(state, [], league, sun, _Outbox(), lambda d: None)
    assert len(sent) == 1  # not due on a Sunday
    state["market_request"] = True  # /market
    daily.trade_market_step(state, [], league, sun, _Outbox(), lambda d: None)
    daily.trade_market_step(state, [], league, sun, _Outbox(), lambda d: None)
    assert len(sent) == 2 and state["market_request"] is False  # answered once
    state["market_request"] = True
    daily.trade_market_step(state, [], league, dt.datetime(2027, 3, 5, 12, tzinfo=utc), _Outbox(), lambda d: None)
    assert sent[-1] == "The trade deadline was 03 Mar."
    assert "➖ C (9 games) ➕ D (11), Them: +0.5 a week now, +3.6 a week in the playoffs, +1.2 pts of the pool." in sent[0]
    assert state["trade_market"]["latest"]["rosters_through"] == "2026-12-20"
    assert [e["get"] for e in state["trade_market"]["log"]] == [["B"], ["B"]]  # each market sent
    json.dumps(state)  # saved with the state


def test_all_play_counts_its_own_weeks_and_names_the_seasons_wins(monkeypatch):
    monkeypatch.setattr(weekly, "MY_TEAM", "me")
    state = {"league_weeks": {"1": {"points_for": {"me": 200.0, "x": 100.0}}},  # week 2: no standings
             "results": {"1": {"final": {"score": [200.0, 100.0]}}, "2": {"final": {"score": [150.0, 120.0]}}},
             "standings": {"teams": {"me": {"w": 2}}}}
    view = weekly.all_play_view(state, 3)
    assert view["weeks"] == [1] and view["actual_wins"] == 1 and view["season_wins"] == 2


def test_playoff_swaps_are_listed_by_what_they_add_to_the_pool(monkeypatch):
    swaps = [{"get": "small", "me": 0.0, "me_playoffs": 0.5}, {"get": "big", "me": 0.0, "me_playoffs": 4.0},
             {"get": "costly", "me": -6.0, "me_playoffs": 3.0}]
    monkeypatch.setattr(daily.trade, "playoff_swaps", lambda *a: swaps)
    monkeypatch.setattr(daily.board, "load", lambda: {"header": {"season": {"strengths": {"x": [200, 30]}}}})
    monkeypatch.setattr(daily.season, "prize_change", lambda st, me, w, p, reg, po, standings: {
        "prize": 0.004 * po[0] + 0.003 * reg, "title": 0.0, "playoffs": 0.0})
    out = daily.playoff_swaps({}, [], {}, [], None, {}, {}, {}, {}, None, 12)
    assert [s["get"] for s in out] == ["big"] and out[0]["pool"] == 0.016  # 0.002 and -0.006 under the bar
    monkeypatch.setattr(daily.board, "load", lambda: None)
    assert daily.playoff_swaps({}, [], {}, [], None, {}, {}, {}, {}, None, 12) == []  # no strengths yet


def test_week_14s_cut_off_row_repair_restores_yahoos_score():
    from state import repairs
    state = {"live_score": {"week": 14, "through": "2026-12-29", "score": [0.0, 0.0], "projected": [34.45, 35.35]},
             "results": {"14": {"yahoo_first": {"score": [19.2, 18.06]},
                                "live": [{"through": "2026-12-28", "yahoo": [19.2, 18.06]},
                                         {"through": "2026-12-29", "yahoo": [0.0, 0.0]}]}}}
    repairs._week_14_cut_off_row(state, [], {})
    assert state["live_score"]["score"] == [34.45, 35.35] and state["live_score"]["projected"] == []
    assert [m["yahoo"] for m in state["results"]["14"]["live"]] == [[0.0, 0.0], [34.45, 35.35]]
    assert state["results"]["14"]["yahoo_first"]["score"] == [0.0, 0.0] and state["plan_check"]
    newer = {"live_score": {"week": 14, "through": "2026-12-30", "score": [80.0, 70.0]}, "results": {}}
    repairs._week_14_cut_off_row(newer, [], {})
    assert newer["live_score"]["score"] == [80.0, 70.0] and "plan_check" not in newer


def test_my_ir_players_tags_read_as_out_are_ir_again():
    tag = {"name": "x", "team": "PIT", "status": "out", "date": "2027-01-02", "source": "yahoo"}
    state = {"injury_tags": {str(repairs.RAKELL): dict(tag), str(repairs.SAMUELSSON): {**tag, "date": "2027-01-03"}}}
    repairs._ir_tags_read_as_out(state, [], {})
    assert state["injury_tags"][str(repairs.RAKELL)]["status"] == "ir" and state["plan_check"]
    assert state["injury_tags"][str(repairs.SAMUELSSON)]["status"] == "out"  # a newer screenshot's stands
