import datetime as dt
import json

import pytest

from clients.nhl_stats import SkaterGame
from model.projections import SKATER_STATS, SkaterPrior
from scripts import check_preseason as cp


def _game(pid, day, team="AAA", pts=1.0, position="C"):
    return SkaterGame(pid, f"P{pid}", position, team, "BBB", day, int(day.strftime("%m%d")) * 100 + pid,
                      stats={"g": pts}, toi=900.0, pp_toi=60.0)


def _prior(rate):
    return SkaterPrior("C", 900.0, 60.0, {s: (rate / 900.0 if s == "g" else 0.0) for s in SKATER_STATS})


def test_snapshot_dates_read_dfos_stamp():
    assert cp.snapshot_date("Sept. 23, 2026") == dt.date(2026, 9, 23)
    assert cp.snapshot_date("Oct 1, 2026") == dt.date(2026, 10, 1)
    assert cp.snapshot_date("soon") is None and cp.snapshot_date(None) is None


def test_the_preseason_file_is_the_earliest_of_the_seasons_year(tmp_path):
    (tmp_path / "2026").mkdir()
    for folder, stamp in ((tmp_path / "2026", "Sept. 23, 2026"), (tmp_path, "Nov. 2, 2026"),
                          (tmp_path, "Sept. 20, 2025")):
        (folder / f"dfo_{stamp[:4]}_{stamp[-4:]}.json").write_text(json.dumps({"updated": stamp, "skaters": []}))
    assert cp.preseason_file([tmp_path], 2026).name == "dfo_Sept_2026.json"
    assert cp.preseason_file([tmp_path / "2026"], 2026).parent.name == "2026"
    with pytest.raises(SystemExit):
        cp.preseason_file([tmp_path / "nowhere"], 2027)


def test_mae_is_games_weighted_and_differences_are_paired():
    rows = [{"pid": 1, "n": 3, "actual": 2.0, "proj": {"a": 1.0, "b": 2.5}},
            {"pid": 2, "n": 1, "actual": 4.0, "proj": {"a": 4.0, "b": 3.0}}]
    out = cp.mae_table(rows, ("a", "b"), "a")
    assert out["a"][0] == pytest.approx(0.75) and out["a"][1] == pytest.approx(-0.75)
    assert out["b"][0] == pytest.approx((3 * 0.5 + 1.0) / 4)
    assert out["b"][2] == pytest.approx(out["b"][0] - out["a"][0]) and out["a"][2:] == (0.0, 0.0)


def test_pairwise_orders_within_buckets_with_ties_at_half():
    rows = [{"pid": i, "bucket": "F", "n": 3, "actual": float(i),
             "proj": {"right": float(i), "wrong": -float(i), "flat": 1.0}} for i in range(6)]
    rows.append({"pid": 9, "bucket": "D", "n": 3, "actual": 0.0, "proj": {"right": 0, "wrong": 0, "flat": 0}})
    out = cp.pairwise_table(rows, ("right", "wrong", "flat"), "right")
    assert out["right"][:2] == (1.0, 0.0) and out["wrong"][0] == 0.0 and out["flat"][0] == 0.5
    assert out["wrong"][1] == -1.0
    # Too few games: not paired.
    assert all(v[0] != v[0] for v in cp.pairwise_table(rows, ("right",), "right", min_games=4).values())


def test_pairwise_se_grows_with_disagreement_that_varies_by_player():
    rows = [{"pid": i, "bucket": (w, "F"), "n": 2, "actual": float((i * 7 + w) % 11),
             "proj": {"base": float((i * 7 + w) % 11), "noisy": float((i * 3 + w * 5) % 11)}}
            for w in range(3) for i in range(11)]
    acc, diff, se = cp.pairwise_table(rows, ("base", "noisy"), "base")["noisy"]
    assert diff < 0 and 0 < se < abs(diff)


def test_played_share_follows_a_trade_and_counts_players_who_never_played():
    d = [dt.date(2026, 10, i) for i in range(1, 11)]
    team_dates = {"AAA": d, "BBB": d[1:]}
    games = [_game(1, d[0], "AAA"), _game(1, d[2], "AAA"), _game(1, d[6], "BBB"), _game(1, d[8], "BBB")]
    # AAA's games through his last AAA game's team up to the trade (Oct 1-6: 6), BBB's from Oct 7 (4).
    assert cp.played_share(games, team_dates, "AAA") == (4, 10)
    assert cp.played_share([], team_dates, "BBB") == (0, 9)
    assert cp.played_share([], team_dates, None) == (0, 0)


def test_calibration_and_bins():
    pairs = [(0.6, 0.5), (0.8, 0.7), (0.9, 0.8), (0.97, 0.87)]
    b, se, a = cp.calibration(pairs)
    assert b == pytest.approx(1.0) and se == pytest.approx(0.0, abs=1e-9) and a == pytest.approx(-0.1)
    bins = cp.durability_bins(pairs, edges=(0.0, 0.85, 1.01))
    assert [(n, round(mx, 3), zero) for _, _, n, mx, _, _, zero in bins] == [(2, 0.7, 0), (2, 0.935, 0)]
    assert cp.bot_expects(0.5) == pytest.approx(0.5) and cp.bot_expects(1.0) == pytest.approx(cp.HEALTHY_SHARE)


def test_cutoffs_are_opening_night_then_mondays_with_a_full_window():
    first = dt.date(2026, 9, 29)  # a Tuesday
    assert cp.cutoffs(first, dt.date(2026, 10, 20), 7) == [first, dt.date(2026, 10, 5), dt.date(2026, 10, 12)]
    assert cp.cutoffs(first, dt.date(2026, 10, 20), 28) == []


def test_inseason_rows_split_weights_newcomers_and_the_band(monkeypatch):
    monkeypatch.setattr(cp, "BAND", (2, 2))
    days = [dt.date(2026, 10, 1) + dt.timedelta(days=i) for i in range(20)]
    by_player = {pid: [_game(pid, d, pts=pts) for d in days] for pid, pts in ((1, 1.0), (2, 0.5), (3, 2.0))}
    priors = {w: {1: _prior(1.0 + w), 3: _prior(2.0)} for w in cp.WEIGHTS}
    data = {"by_player": by_player, "rows": {1: {}, 2: {}}, "history": {1, 3}, "priors": priors,
            "fallback": {"F": _prior(0.2), "D": _prior(0.2)},
            "newcomer": {2: {"dfo whole": _prior(0.5), "dfo, no implied pp": _prior(0.5), "fallback": _prior(0.2)}}}
    blended, new, env = cp.inseason_records(data, dt.date(2026, 10, 21), 7)
    assert {r["pid"] for r in blended} == {1} and {r["pid"] for r in new} == {2}  # 3 has no DFO row
    first = blended[0]
    assert first["cut"] == days[0] and first["n"] == 7 and first["actual"] == pytest.approx(4.0)
    assert first["proj"][0.0] < first["proj"][1.0]  # the weight moves only his prior
    # Opening night: the pool is everyone with a DFO row (1 first, 2 second); a Monday
    # after: everyone active (3 first, 1 second).
    assert not first["band"] and new[0]["band"]
    assert blended[1]["cut"] == dt.date(2026, 10, 5) and blended[1]["band"] and not new[1]["band"]
    pred, actual = env[(10, "g")]
    assert actual == pytest.approx(sum(sum(g.stats["g"] for g in gs if d0 <= g.date < d0 + dt.timedelta(days=7))
                                       for gs in by_player.values() for d0 in {r["cut"] for r in blended}))
    assert env[(10, "_games")][1] == sum(r["n"] for r in blended + new) + 7 * len({r["cut"] for r in blended})
