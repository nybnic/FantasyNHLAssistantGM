from league.roster import RosterPlayer, active
import pytest

from scripts import explain_week
from scripts.explain_week import mark_ir


def test_mark_ir_moves_a_player_off_the_active_roster():
    players = [RosterPlayer(id=1, name="Macklin Celebrini", team="SJS", positions=["C"], slot="C"),
               RosterPlayer(id=2, name="Mark Scheifele", team="WPG", positions=["C"], slot="C")]
    assert mark_ir(players, ["macklin celebrini", "Nobody Here"]) == ["Nobody Here"]
    assert [p.name for p in active(players)] == ["Mark Scheifele"]


def test_a_rate_what_if_scales_every_stat_of_that_skater():
    from types import SimpleNamespace

    from model.projections import SkaterProjection
    proj = SkaterProjection(9, "Matthew Knies", "LW", "TOR", 30, 17.0, 2.0, {"g": 0.3, "a": 0.4, "sog": 2.5})
    other = SkaterProjection(8, "Other Guy", "C", "TOR", 30, 17.0, 2.0, {"g": 0.3})
    ctx = SimpleNamespace(skater=lambda pid, pos, before=None: proj if pid == 9 else other)
    built = explain_week.rated(lambda: ctx, {"matthew knies": 0.5 * proj.xfp})()
    assert built.skater(9, "LW").xfp == pytest.approx(0.5 * proj.xfp)
    assert built.skater(9, "LW").per_game["sog"] == pytest.approx(1.25)
    assert built.skater(8, "C") is other
    assert explain_week.rated(context_build := object(), {}) is context_build
