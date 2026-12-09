import datetime as dt
import math
import random

from scripts import check_claims as cc

T = "pastasauce"


def _at(day: dt.date, hour: int = 20) -> dt.datetime:
    """A Helsinki time on that day (20h: the same NHL day)."""
    return dt.datetime.combine(day, dt.time(hour), cc.LOCAL)


def _log(n: int, start: dt.date, weeks: int = 2, owned=()) -> list[cc.Week]:
    """n players (ids 1..n) worth n..1 points, all free but `owned` (on T)."""
    log = []
    for w in range(weeks):
        wk = cc.Week(start + dt.timedelta(days=7 * w))
        for pid in range(1, n + 1):
            wk.owner[pid] = T if pid in owned else cc.FA
            wk.value[pid] = float(n + 1 - pid)
            wk.goalie[pid] = False
            wk.pos[pid] = "C"
        log.append(wk)
    return log


def test_transaction_keys_become_adds_and_drops_the_add_first_and_trades_left_out():
    seen = {"2026-10-24T19:42|add/drop|lollothontsaajat|jwoll,sersson": "",
            "2026-10-24T16:46|trade|randy,vanillathunder|cmcavoy,dlarkin": "",
            "2026-12-08T10:02|add/drop|nicosgroovyteam|jwoll,lmerilainen": "",
            "2026-10-25T15:38|add|lazylew|cpickard": ""}
    moves = cc.parse_moves(seen)
    assert [(m.team, m.kind, m.name) for m in moves] == [
        ("lollothontsaajat", "drop", "sersson"), ("lollothontsaajat", "add", "jwoll"),
        ("lazylew", "add", "cpickard"), (cc.ME, "drop", "lmerilainen"), (cc.ME, "add", "jwoll")]
    assert moves[0].at.tzinfo is cc.LOCAL


def test_a_shared_name_goes_to_the_player_whose_owners_fit_the_move():
    names = {1: "John Smith", 2: "Jack Smith", 3: "J.J. Peterka"}
    start = dt.date(2026, 10, 5)
    log = _log(3, start)
    log[1].owner[2] = T  # Jack: free on the 5th, on T by the 12th
    keys = cc.registry_keys(names)
    moves, missed = cc.resolve([cc.Move(_at(start + dt.timedelta(days=2)), T, "add", "jsmith"),
                                cc.Move(_at(start), T, "add", "jjpeterka"),
                                cc.Move(_at(start), T, "add", "zz")], keys, log)
    assert [m.pid for m in moves] == [2, 3] and [m.name for m in missed] == ["zz"]
    assert cc.candidates("jsmi", keys) == {1, 2}  # cut off at the screen's edge


def test_owners_follow_the_moves_and_a_later_log_catches_a_move_no_screenshot_showed():
    start = dt.date(2026, 10, 5)
    log = _log(3, start, weeks=3)
    log[2].owner[1] = cc.ME  # added off a roster page between the 2nd and 3rd log: no move
    moves = [cc.Move(_at(start + dt.timedelta(days=1)), T, "add", "x", 2),
             cc.Move(_at(start + dt.timedelta(days=13)), T, "drop", "x", 2)]  # log 3 (the 19th) behind: lag
    owners = cc.Owners(moves, log)
    assert owners.at(1, _at(start + dt.timedelta(days=10))) == cc.FA
    assert owners.at(1, _at(start + dt.timedelta(days=15))) == cc.ME
    assert owners.at(2, _at(start)) == cc.FA and owners.at(2, _at(start + dt.timedelta(days=3))) == T
    assert owners.at(2, _at(start + dt.timedelta(days=15))) == cc.FA  # the move, 2 days before the log, wins
    assert owners.at(3, _at(start - dt.timedelta(days=3))) == cc.FA  # before any log: the first


def test_claims_count_in_the_buckets_of_the_morning_and_my_adds_leave_the_pool_without_one():
    start = dt.date(2026, 10, 5)
    log = _log(60, start)
    day2 = start + dt.timedelta(days=1)
    moves = [cc.Move(_at(start), T, "add", "a", 1),  # the top free agent, claimed on day 1
             cc.Move(_at(start), cc.ME, "add", "b", 2),  # mine: not a claim
             cc.Move(_at(day2), T, "add", "c", 3)]  # on day 2 he's the top one left
    rows = cc.fa_days(moves, log, start, day2)
    assert len([r for r in rows if r.day == start]) == 60 and len([r for r in rows if r.day == day2]) == 58
    table = cc.hazard_table(rows)
    assert table["1-5"]["claims"] == 2 and table["1-5"]["days"] == 10 and table["51+"]["claims"] == 0
    r3 = next(r for r in rows if r.day == day2 and r.pid == 3)
    assert r3.rank == 1 and r3.claimed
    assert not any(r.claimed for r in rows if r.pid == 2) and any(r.mine for r in rows if r.pid == 2)


def test_a_planted_hazard_by_rank_is_recovered():
    rng = random.Random(4)
    start, days = dt.date(2026, 10, 5), 60
    log = _log(400, start, weeks=10)
    true = {"1-5": 0.10, "6-20": 0.03, "21-50": 0.01, "51+": 0.0}
    owners_free = set(range(1, 401))
    moves, claims, exposure = [], {b: 0 for b in true}, {b: 0 for b in true}
    for d in range(days):
        day = start + dt.timedelta(days=d)
        ranked = sorted(owners_free)  # the value order is the id order
        for i, pid in enumerate(ranked, 1):
            b = cc.bucket_name(i, False)
            exposure[b] += 1
            if rng.random() < true[b]:
                moves.append(cc.Move(_at(day), T, "add", "x", pid))
                claims[b] += 1
        owners_free -= {m.pid for m in moves}
    for wk in log:  # the Monday logs saw the claims before them
        wk.owner.update({m.pid: T for m in moves if m.at < cc.snapshot_time(wk.date)})
    table = cc.hazard_table(cc.fa_days(moves, log, start, start + dt.timedelta(days=days - 1)))
    for b, h in true.items():
        t = table[b]
        assert (t["claims"], t["days"]) == (claims[b], exposure[b])  # every claim and free-agent day found
        assert t["lo"] <= h <= t["hi"] or (h == 0 and t["claims"] == 0), (b, t)


def test_exact_poisson_intervals_and_kaplan_meier():
    lo, hi = cc.poisson_interval(0, 100)
    assert lo == 0 and abs(hi - 0.03689) < 1e-4
    lo, hi = cc.poisson_interval(10, 1)
    assert abs(lo - 4.795) < 1e-2 and abs(hi - 18.39) < 1e-2
    curve = cc.kaplan_meier([(1, True), (2, False), (3, True), (4, False)])
    assert [round(s, 3) for _, s, _, _ in curve] == [0.75, 0.375]
    assert cc.km_at(curve, 2.5)[0] == 0.25 and cc.km_at(curve, 0.5) == (0.0, 0.0)
    assert math.isclose(cc.p_within(0.05, 7), 1 - math.exp(-0.35))


def test_suggestions_take_the_first_time_each_add_was_proposed_and_follow_tells_claimed_from_mine():
    state = {"decisions": [{"type": "add", "add": 7, "add_name": "Seven", "rec_id": "add-2026-10-20-0535-7"}],
             "pending": {"add-2026-10-21-0600-8": {"type": "add", "add": {"id": 8, "name": "Eight"}}},
             "move_forecasts": {"7:3": {"at": "2026-10-19T09:00+00:00"}}, "plan": None}
    first = cc.suggestions(state, None)
    assert first[7] == (dt.datetime(2026, 10, 19, 9, tzinfo=dt.timezone.utc), "Seven")
    assert first[8][0] == dt.datetime(2026, 10, 21, 6, tzinfo=dt.timezone.utc)
    log = _log(10, dt.date(2026, 10, 12))
    moves = [cc.Move(dt.datetime(2026, 10, 20, 9, tzinfo=dt.timezone.utc), T, "add", "x", 7),
             cc.Move(dt.datetime(2026, 10, 22, 6, tzinfo=dt.timezone.utc), cc.ME, "add", "x", 8)]
    out = cc.follow(moves, cc.Owners(moves, log), [(7, first[7][0]), (8, first[8][0])],
                    dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc))
    assert out[0]["claimed"] and out[0]["hours"] == 24
    assert out[1]["claimed"] is False and out[1]["status"] == "added by me"
