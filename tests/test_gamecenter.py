"""The stats API's fallback: game rows rebuilt from the game center (clients/nhl_gamecenter)."""
import datetime as dt

from clients import cache, health, nhl_gamecenter, nhl_stats


def _play(kind, period, clock, code, order, **details):
    return {"typeDescKey": kind, "periodDescriptor": {"number": period, "periodType": "REG" if period < 4 else "OT"},
            "timeInPeriod": clock, "situationCode": code, "sortOrder": order, "details": details}


def _game():
    """CHI (away, id 16) at OTT (home, id 9), 2-1 CHI: a CHI power play from 05:00 of the first,
    ended by 1's goal at 06:00 (from 2 and 3); OTT's goal by 4 at even strength; CHI's winner by
    2 (from 3) in the second."""
    box = {
        "id": 2026020560, "gameDate": "2026-12-18", "gameOutcome": {"lastPeriodType": "REG"},
        "awayTeam": {"id": 16, "abbrev": "CHI", "score": 2}, "homeTeam": {"id": 9, "abbrev": "OTT", "score": 1},
        "playerByGameStats": {
            "awayTeam": {
                "forwards": [
                    {"playerId": 1, "name": {"default": "A. One"}, "position": "C", "goals": 1, "assists": 0,
                     "plusMinus": 0, "pim": 0, "hits": 2, "sog": 3, "blockedShots": 1, "toi": "18:30"},
                    {"playerId": 2, "name": {"default": "B. Two"}, "position": "L", "goals": 1, "assists": 1,
                     "plusMinus": 1, "pim": 2, "hits": 0, "sog": 2, "blockedShots": 0, "toi": "15:00"},
                    {"playerId": 9, "name": {"default": "S. Cratch"}, "position": "R", "toi": "00:00"},
                ],
                "defense": [{"playerId": 3, "name": {"default": "C. Three"}, "position": "D", "goals": 0,
                             "assists": 1, "plusMinus": 1, "pim": 0, "hits": 4, "sog": 1, "blockedShots": 3,
                             "toi": "22:10"}],
                "goalies": [{"playerId": 30, "name": {"default": "G. Win"}, "toi": "60:00", "starter": True,
                             "decision": "W", "goalsAgainst": 1, "saves": 29, "shotsAgainst": 30}],
            },
            "homeTeam": {
                "forwards": [{"playerId": 4, "name": {"default": "D. Four"}, "position": "C", "goals": 1,
                              "assists": 0, "plusMinus": -1, "pim": 0, "hits": 1, "sog": 4, "blockedShots": 0,
                              "toi": "19:00"}],
                "defense": [],
                "goalies": [{"playerId": 31, "name": {"default": "G. Loss"}, "toi": "59:00", "starter": True,
                             "decision": "L", "goalsAgainst": 2, "saves": 20, "shotsAgainst": 22},
                            {"playerId": 32, "name": {"default": "G. Bench"}, "toi": "00:00", "starter": False}],
            },
        },
    }
    plays = [
        _play("faceoff", 1, "00:00", "1551", 1, winningPlayerId=1, losingPlayerId=4),
        _play("penalty", 1, "05:00", "1551", 2, eventOwnerTeamId=9),
        _play("faceoff", 1, "05:00", "1541", 3, winningPlayerId=4, losingPlayerId=1),
        _play("goal", 1, "06:00", "1541", 4, eventOwnerTeamId=16, scoringPlayerId=1, assist1PlayerId=2,
              assist2PlayerId=3),
        _play("faceoff", 1, "06:00", "1551", 5, winningPlayerId=1, losingPlayerId=4),
        _play("goal", 1, "12:00", "1551", 6, eventOwnerTeamId=9, scoringPlayerId=4),
        _play("goal", 2, "03:00", "1551", 7, eventOwnerTeamId=16, scoringPlayerId=2, assist1PlayerId=3),
        _play("game-end", 3, "20:00", "1551", 8),
    ]
    roster = [{"playerId": p, "firstName": {"default": f}, "lastName": {"default": l}, "positionCode": pos}
              for p, f, l, pos in ((1, "Alpha", "One", "C"), (2, "Bravo", "Two", "L"), (3, "Charlie", "Three", "D"),
                                   (4, "Delta", "Four", "C"), (30, "Gus", "Win", "G"))]
    shifts = [
        {"typeCode": 517, "duration": "01:30", "teamId": 16, "playerId": 1, "period": 1, "startTime": "04:30",
         "endTime": "06:00"},  # 60 s of the power play (05:00-06:00)
        {"typeCode": 517, "duration": "02:00", "teamId": 16, "playerId": 3, "period": 1, "startTime": "05:00",
         "endTime": "07:00"},  # the PP ends at the goal, 06:00: 60 s
        {"typeCode": 505, "duration": None, "teamId": 16, "playerId": 1, "period": 1, "startTime": "06:00",
         "endTime": "06:00"},  # a goal marker, not a shift
    ]
    return box, {"rosterSpots": roster, "plays": plays}, shifts


def test_a_game_is_rebuilt_as_the_stats_api_rows():
    rows = nhl_gamecenter.game_rows(*_game())
    summary = {r["playerId"]: r for r in rows["skater/summary"]}
    assert set(summary) == {1, 2, 3, 4}  # the scratch (no ice time) left out
    one = summary[1]
    assert (one["skaterFullName"], one["positionCode"], one["teamAbbrev"], one["opponentTeamAbbrev"]) == \
        ("Alpha One", "C", "CHI", "OTT")
    assert (one["ppGoals"], one["ppPoints"], one["gameWinningGoals"], one["shots"]) == (1, 1, 0, 3)
    assert (summary[2]["ppPoints"], summary[2]["ppGoals"], summary[2]["gameWinningGoals"]) == (1, 0, 1)
    assert summary[3]["ppPoints"] == 1 and summary[4]["ppPoints"] == 0
    fow = {r["playerId"]: r["totalFaceoffWins"] for r in rows["skater/faceoffwins"]}
    assert fow[1] == 2 and fow[4] == 1
    toi = {r["playerId"]: r for r in rows["skater/timeonice"]}
    assert toi[1]["timeOnIce"] == 1110 and toi[1]["ppTimeOnIce"] == 60 and toi[3]["ppTimeOnIce"] == 60
    real = {r["playerId"]: r for r in rows["skater/realtime"]}
    assert (real[3]["hits"], real[3]["blockedShots"]) == (4, 3)
    goalies = {r["playerId"]: r for r in rows["goalie/summary"]}
    assert set(goalies) == {30, 31}  # the backup who didn't play left out
    assert (goalies[30]["wins"], goalies[30]["gamesStarted"], goalies[30]["homeRoad"], goalies[30]["shutouts"]) == \
        (1, 1, "R", 0)
    assert goalies[31]["wins"] == 0 and goalies[31]["goalieFullName"] == "G. Loss"  # no roster spot: the box's name


def test_an_extra_attacker_is_not_a_power_play():
    assert nhl_gamecenter.strengths("0651") == (5, 5)  # away goalie pulled at 5 on 5
    assert nhl_gamecenter.strengths("0641") == (5, 4)  # pulled during a power play: still one
    assert nhl_gamecenter.strengths("1451") == (4, 5)


def test_no_winner_in_a_shootout():
    box, pbp, shifts = _game()
    box["gameOutcome"] = {"lastPeriodType": "SO"}
    rows = nhl_gamecenter.game_rows(box, pbp, shifts)
    assert all(r["gameWinningGoals"] == 0 for r in rows["skater/summary"])


def test_a_down_stats_api_is_filled_from_box_scores(tmp_path, monkeypatch):
    """Dec 18 2026 on: every game query "Unsupported request (SEASON)", and the bot kept
    the copy through Dec 17 for three days. The games since come from the game center."""
    import json
    import requests
    health.clear()
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    folder = tmp_path / "nhl_stats"
    folder.mkdir()
    copy = [{"gameDate": "2026-12-15", "gameId": 1, "playerId": 7}, {"gameDate": "2026-12-16", "gameId": 2, "playerId": 7}]
    (folder / "goalie_summary_20262027_2026-12-14_2026-12-17.json").write_text(json.dumps(copy), encoding="utf-8")

    def refused(*a, **k):
        raise requests.HTTPError("400 Unsupported request (SEASON)")
    monkeypatch.setattr(nhl_stats, "get", refused)
    days = {dt.date(2026, 12, 16): [2], dt.date(2026, 12, 18): [3]}
    monkeypatch.setattr(nhl_gamecenter, "final_games", lambda d: days.get(d, []))
    monkeypatch.setattr(nhl_gamecenter, "rows_for_game", lambda g, d: {
        "goalie/summary": [{"gameDate": d.isoformat(), "gameId": g, "playerId": 7}]})
    today = dt.date(2026, 12, 20)
    rows = nhl_stats._report_rows("goalie/summary", 20262027, dt.date(2026, 12, 14), today, today)
    assert [r["gameId"] for r in rows] == [1, 2, 3]  # game 2 from the copy, not twice
    assert "box scores" in " ".join(health.problems()["NHL stats"])
    health.clear()


def test_a_new_window_with_the_api_down_comes_from_box_scores(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    def refused(*a, **k):
        raise requests.HTTPError("400")
    monkeypatch.setattr(nhl_stats, "get", refused)
    monkeypatch.setattr(nhl_gamecenter, "final_games", lambda d: [5] if d == dt.date(2027, 1, 3) else [])
    monkeypatch.setattr(nhl_gamecenter, "rows_for_game", lambda g, d: {"goalie/summary": [{"gameId": g}]})
    today = dt.date(2027, 1, 4)
    assert nhl_stats._report_rows("goalie/summary", 20262027, dt.date(2027, 1, 3), today, today) == [{"gameId": 5}]
    monkeypatch.setattr(nhl_gamecenter, "final_games", lambda d: [])
    import pytest
    with pytest.raises(requests.HTTPError):  # nothing anywhere: the failure stands
        nhl_stats._report_rows("goalie/summary", 20262027, dt.date(2027, 1, 3), today, today)


def test_birth_dates_come_from_the_rosters_when_the_bios_fail(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(nhl_stats.nhl_client, "current_teams", lambda: ["BOS", "UTA"])

    class _Resp:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    def get(url, params=None):
        if "stats/rest" in url or "/ARI/" in url:
            raise requests.HTTPError("400")
        return _Resp({"forwards": [{"id": 1, "birthDate": "2000-01-02"}], "defensemen": [{"id": 2}],
                      "goalies": [{"id": 3, "birthDate": "1990-01-01"}]})
    monkeypatch.setattr(nhl_stats, "get", get)
    assert nhl_stats.skater_birth_dates(20252026) == {1: dt.date(2000, 1, 2)}  # skaters with a date


def test_an_empty_shift_chart_is_unknown_power_play_time_not_zero():
    """Every game of Nov 15 and Dec 10 2026: the NHL's shift chart has no rows."""
    box, pbp, _ = _game()
    assert {r["ppTimeOnIce"] for r in nhl_gamecenter.game_rows(box, pbp, [])["skater/timeonice"]} == {None}


def test_unknown_power_play_time_is_his_usual_share(monkeypatch):
    def rows(report, *a):
        out = []
        for game, toi, pp in ((1, 1000, 200), (2, 1200, None)):
            out.append({"playerId": 7, "gameId": game, "gameDate": f"2026-10-0{game}", "skaterFullName": "A", "positionCode": "C",
                        "teamAbbrev": "BOS", "opponentTeamAbbrev": "TOR", "timeOnIce": toi, "ppTimeOnIce": pp,
                        **{k: 0 for k in ("goals", "assists", "plusMinus", "penaltyMinutes", "ppGoals", "ppPoints",
                                          "shGoals", "shPoints", "gameWinningGoals", "shots", "hits", "blockedShots",
                                          "totalFaceoffWins")}})
        return out
    monkeypatch.setattr(nhl_stats, "_report_rows", rows)
    games = nhl_stats.skater_games(20262027, end=dt.date(2026, 10, 5), today=dt.date(2026, 10, 5))
    assert [g.pp_toi for g in games] == [200, 240]


def test_one_bad_game_does_not_cost_the_others(monkeypatch):
    def rows_for_game(g, d):
        if g == 2:
            raise KeyError("playerByGameStats")
        return {"goalie/summary": [{"gameId": g}]}
    monkeypatch.setattr(nhl_gamecenter, "final_games", lambda d: [1, 2, 3])
    monkeypatch.setattr(nhl_gamecenter, "rows_for_game", rows_for_game)
    day = dt.date(2026, 12, 18)
    assert nhl_gamecenter.report_rows("goalie/summary", day, day) == ([{"gameId": 1}, {"gameId": 3}], "1 game")


def test_the_data_check_gives_the_apis_reason_but_not_a_blip(tmp_path, monkeypatch):
    import json
    import requests
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    (tmp_path / "nhl_stats").mkdir()
    (tmp_path / "nhl_stats" / "goalie_summary_20262027_2026-12-14_2026-12-19.json").write_text(
        json.dumps([{"gameDate": "2026-12-15", "gameId": 1, "playerId": 7}]), encoding="utf-8")
    resp = requests.Response()
    resp.status_code, resp._content = 400, b'{"message":"Unsupported request (SORT)"}'
    today = dt.date(2026, 12, 20)
    for exc, said in ((requests.ConnectionError("reset"), False), (requests.HTTPError("400", response=resp), True)):
        def fail(*a, exc=exc, **k):
            raise exc
        monkeypatch.setattr(nhl_stats, "get", fail)
        health.clear()
        assert len(nhl_stats._report_rows("goalie/summary", 20262027, dt.date(2026, 12, 14), today, today)) == 1
        assert ("400 Unsupported request (SORT)" in str(health.problems())) is said
    health.clear()


def test_the_goalies_dressed_come_from_the_box_scores_once(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from clients import cache
    from model.context import ModelContext
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    asked = []

    def get(url, params=None):
        asked.append(url)
        if "/2/" in url:
            raise ValueError("down")
        side = lambda team, ids: [{"playerId": i} for i in ids]
        box = {"awayTeam": {"abbrev": "CHI"}, "homeTeam": {"abbrev": "OTT"},
               "playerByGameStats": {"awayTeam": {"goalies": side("CHI", [10, 12])},
                                     "homeTeam": {"goalies": side("OTT", [20, 21])}}}
        return SimpleNamespace(json=lambda: box)
    monkeypatch.setattr(nhl_gamecenter, "get", get)
    d1, d2 = dt.date(2026, 12, 18), dt.date(2026, 12, 20)
    games = [SimpleNamespace(date=d1, game_id=1), SimpleNamespace(date=d1, game_id=1), SimpleNamespace(date=d2, game_id=2)]
    dressed = nhl_gamecenter.dressed_goalies(games)
    assert dressed == {"CHI": {d1: {10, 12}}, "OTT": {d1: {20, 21}}}  # the game that failed is left out
    nhl_gamecenter.dressed_goalies(games[:2])
    assert sum("/1/" in u for u in asked) == 1  # kept

    starts = [(dt.date(2026, 12, 12), 11), (d1, 10), (d2, 10)]
    ctx = SimpleNamespace(team_starts={"CHI": starts}, dressed=dressed, projected_starts={11: 56})
    assert ModelContext.own_starts(ctx, 11, "CHI") == [starts[0], starts[2]]  # ill on the 18th; the 20th unknown
    assert ModelContext.own_starts(ctx, 12, "CHI") == starts  # no projection: a call-up's absences count
