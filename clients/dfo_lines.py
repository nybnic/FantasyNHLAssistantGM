"""DailyFaceoff team line combinations: lines, PP units, goalie depth, injuries.

Each /teams/{slug}/line-combinations page embeds __NEXT_DATA__ JSON
(verified Sep 2026). `combinations.players` lists every player once per
group he's in: f1..f4, d1..d4, g (slot g1/g2), pp1/pp2, pk1/pk2, ir. Each
has name, injuryStatus ("out", "dtd", "ir" or None) and gameTimeDecision.
No NHL player ids: callers match by name within a team.

`teams()` is also how the other DailyFaceoff readers map team names to NHL
codes. DFO's `shortName` is the NHL code except for the eight in
DFO_TO_NHL. Matching on names instead is fragile: the NHL still calls Utah
"Utah Hockey Club" while DFO says "Utah Mammoth". By Dec 2026 the pages list
the teams as `nhlTeams` (slug and name only, no `sortedTeams`), so the code
is read from each team's own page (`combinations.teamAbbreviation`, the NHL
code: LAK, UTA).
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field

from clients import injury_news
from clients.cache import DAY, HOUR, cached_json, get
from clients.names import normalize_name

BASE_URL = "https://www.dailyfaceoff.com"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
# DFO short names that differ from NHL codes (all 32 teams checked Sep 2026).
DFO_TO_NHL = {"LA": "LAK", "MON": "MTL", "NAS": "NSH", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "VEG": "VGK", "WAS": "WSH"}


@dataclass
class LineInfo:
    groups: set[str] = field(default_factory=set)  # e.g. {"f1", "pp1"}, {"g"}, {"ir"}
    goalie_depth: int | None = None  # 1 for g1, 2 for g2
    injury: str | None = None  # "out", "dtd", "ir"
    game_time_decision: bool = False
    # The first day an injured player could be back by DFO's latest news
    # (clients/injury_news.py; SEASON: out for the season), else None.
    out_until: dt.date | None = None


def _page_props(path: str) -> dict:
    text = get(f"{BASE_URL}{path}").text
    return json.loads(_NEXT_DATA_RE.search(text).group(1))["props"]["pageProps"]


def teams() -> list[dict]:
    """DFO's 32 teams: code (NHL), name ("Utah Mammoth"), slug."""

    def fetch() -> list[dict]:
        props = _page_props("/teams/colorado-avalanche/line-combinations")
        if "sortedTeams" in props:  # the page as it was until late 2026
            return [{"code": DFO_TO_NHL.get(t["shortName"], t["shortName"]), "name": t["name"], "slug": t["slug"]}
                    for t in props["sortedTeams"]]
        out = []
        for t in props["nhlTeams"]:
            code = _page_props(f"/teams/{t['slug']}/line-combinations")["combinations"]["teamAbbreviation"]
            out.append({"code": DFO_TO_NHL.get(code, code), "name": t["name"], "slug": t["slug"]})
        if len(out) != 32:
            raise RuntimeError(f"DailyFaceoff lists {len(out)} teams, not 32")
        return out

    return cached_json("dfo_teams", 30 * DAY, fetch)


def rows(team: str) -> list[dict]:
    """One NHL team's chart as DFO lists it: {name, group, slot, injury, gtd},
    a row per group a player is in ([] for an unknown team)."""
    slug = next((t["slug"] for t in teams() if t["code"] == team), None)
    if not slug:
        return []

    def fetch() -> list[dict]:
        combos = _page_props(f"/teams/{slug}/line-combinations")["combinations"]
        return [
            {
                "name": p["name"],
                "group": p["groupIdentifier"],
                "slot": p["positionIdentifier"],
                "injury": p.get("injuryStatus"),
                "gtd": bool(p.get("gameTimeDecision")),
                "news": (p.get("latestNews") or {}).get("details"),
                "news_at": ((p.get("latestNews") or {}).get("createdAt") or "")[:10] or None,
            }
            for p in combos["players"]
        ]

    # An hour: injuries and line changes reach the plan and the breakout watch
    # (bot/watch.py) within one or two runs (was 3 hours).
    return cached_json(f"dfo_lines_v2/{team}", HOUR, fetch)  # v2: with the news (2026-10-13)


def team_lines(team: str) -> dict[str, LineInfo]:
    """Normalized player name -> LineInfo for one NHL team code."""
    out: dict[str, LineInfo] = {}
    for row in rows(team):
        info = out.setdefault(normalize_name(row["name"]), LineInfo())
        info.groups.add(row["group"])
        if row["group"] == "g" and row["slot"] in ("g1", "g2"):
            info.goalie_depth = int(row["slot"][1])
        info.injury = info.injury or row["injury"]
        info.game_time_decision = info.game_time_decision or row["gtd"]
        if row["injury"] and row.get("news") and row.get("news_at"):
            info.out_until = injury_news.out_until(row["news"], dt.date.fromisoformat(row["news_at"]))
    return out
