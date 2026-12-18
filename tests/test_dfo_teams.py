import pytest

from clients import cache, dfo_lines


def _pages(monkeypatch, tmp_path, props_by_path):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(dfo_lines, "_page_props", lambda path: props_by_path(path))


def test_teams_read_their_codes_from_each_team_page(monkeypatch, tmp_path):
    """Dec 2026: DFO's pages list the teams as `nhlTeams` (slug and name, no
    `sortedTeams` with its shortName), so every plan run with no cached team
    list failed with KeyError 'sortedTeams'."""
    names = [(f"team-{i}", f"Team {i}", f"T{i:02d}") for i in range(30)]
    names += [("los-angeles-kings", "Los Angeles Kings", "LAK"), ("utah-mammoth", "Utah Mammoth", "UTA")]
    codes = {f"/teams/{slug}/line-combinations": code for slug, _, code in names}

    def props(path):
        out = {"combinations": {"teamAbbreviation": codes.get(path, "COL")}}
        if path == "/teams/colorado-avalanche/line-combinations":
            out["nhlTeams"] = [{"slug": slug, "name": name} for slug, name, _ in names]
        return out

    _pages(monkeypatch, tmp_path, props)
    teams = {t["name"]: t for t in dfo_lines.teams()}
    assert teams["Utah Mammoth"] == {"code": "UTA", "name": "Utah Mammoth", "slug": "utah-mammoth"}
    assert teams["Los Angeles Kings"]["code"] == "LAK"


def test_teams_still_read_the_old_page(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, lambda path: {"sortedTeams": [
        {"shortName": "LA", "name": "Los Angeles Kings", "mascot": "Kings", "slug": "los-angeles-kings"}]})
    assert dfo_lines.teams() == [{"code": "LAK", "name": "Los Angeles Kings", "slug": "los-angeles-kings"}]


def test_a_short_team_list_is_not_cached(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, lambda path: {"nhlTeams": [{"slug": "a", "name": "A"}],
                                                "combinations": {"teamAbbreviation": "AAA"}})
    with pytest.raises(RuntimeError):
        dfo_lines.teams()
