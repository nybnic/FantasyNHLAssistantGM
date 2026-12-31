"""DailyFaceoff team line combinations: lines, PP units, goalie depth, injuries.

Each /teams/{slug}/line-combinations page embeds __NEXT_DATA__ JSON
(verified Sep 2026). `combinations.players` lists every player once per
group he's in: f1..f4, d1..d4, g (slot g1/g2), pp1/pp2, pk1/pk2, ir. Each
has name, injuryStatus ("out", "dtd", "ir" or None) and gameTimeDecision.
No NHL player ids: callers match by name within a team.

`teams()` is also how the other DailyFaceoff readers map team names to NHL
codes. DFO's `shortName` is the NHL code except for the eight in
DFO_TO_NHL. Matching on names instead is fragile: the NHL still calls Utah
"Utah Hockey Club" while DFO says "Utah Mammoth".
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
    # Yahoo's injury tag as the bot last saw it ("ir", "out", "dtd": bot/common.team_lines),
    # whatever DFO says: Yahoo alone decides who fits its IR and IR+ slots (engine/ir.py).
    yahoo_tag: str | None = None


def _page_props(path: str) -> dict:
    text = get(f"{BASE_URL}{path}").text
    return json.loads(_NEXT_DATA_RE.search(text).group(1))["props"]["pageProps"]


# DFO's team slugs -> NHL codes: since Dec 2026 its team list (`nhlTeams`) has only slugs and names.
SLUG_TO_NHL = {
    "anaheim-ducks": "ANA", "boston-bruins": "BOS", "buffalo-sabres": "BUF", "calgary-flames": "CGY",
    "carolina-hurricanes": "CAR", "chicago-blackhawks": "CHI", "colorado-avalanche": "COL",
    "columbus-blue-jackets": "CBJ", "dallas-stars": "DAL", "detroit-red-wings": "DET", "edmonton-oilers": "EDM",
    "florida-panthers": "FLA", "los-angeles-kings": "LAK", "minnesota-wild": "MIN", "montreal-canadiens": "MTL",
    "nashville-predators": "NSH", "new-jersey-devils": "NJD", "new-york-islanders": "NYI",
    "new-york-rangers": "NYR", "ottawa-senators": "OTT", "philadelphia-flyers": "PHI",
    "pittsburgh-penguins": "PIT", "san-jose-sharks": "SJS", "seattle-kraken": "SEA", "st-louis-blues": "STL",
    "tampa-bay-lightning": "TBL", "toronto-maple-leafs": "TOR", "utah-mammoth": "UTA", "vancouver-canucks": "VAN",
    "vegas-golden-knights": "VGK", "washington-capitals": "WSH", "winnipeg-jets": "WPG",
}


def _team_list(props: dict) -> list[dict]:
    """The page's team list as {code, name, slug}: the old `sortedTeams` (with DFO's short
    names) or, since Dec 2026, `nhlTeams` (slugs and names only)."""
    if "sortedTeams" in props:
        return [{"code": DFO_TO_NHL.get(t["shortName"], t["shortName"]), "name": t["name"], "slug": t["slug"]}
                for t in props["sortedTeams"]]
    found = [{"code": SLUG_TO_NHL.get(t["slug"]), "name": t["name"], "slug": t["slug"]} for t in props["nhlTeams"]]
    if missing := [t["slug"] for t in found if not t["code"]]:
        raise ValueError(f"DFO teams without an NHL code: {missing}")
    return found


def teams() -> list[dict]:
    """DFO's 32 teams: code (NHL), name ("Utah Mammoth"), slug."""

    def fetch() -> list[dict]:
        return _team_list(_page_props("/teams/colorado-avalanche/line-combinations"))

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


def team_lines(team: str, today: dt.date | None = None) -> dict[str, LineInfo]:
    """Normalized player name -> LineInfo for one NHL team code. Day-to-day in the
    injured section with news of a return date still ahead reads as "out": DFO's
    status is a stock label then (2026-12-31, Husso "dtd", "out for the next 4-6
    weeks"). The archive's 20 such players to 30 Dec played 8% of the games before
    that date and 54% after; as day-to-day the bot had them at 95% and 97%."""
    today = today or dt.date.today()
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
            if row["injury"] == "dtd" and row["group"] == "ir" and info.out_until and info.out_until > today:
                info.injury = "out"
    return out
