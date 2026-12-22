"""DailyFaceoff's line charts, all 32 teams, once a game day: who's on which
line and PP unit, injured or a game-time decision. DFO keeps no history, so
role and stash questions (docs/plan-2026-10-03.md) can only be tested on what
we archive from now on.

Third-party data, so not in this public repo (Nico, 2026-10-03): the workflow
checks out the private nybnic/FantasyNHLAssistantGM-data into archive/ and
pushes what this step writes there. Without that checkout (no deploy key yet,
local runs) the step does nothing."""
from __future__ import annotations

import csv
import datetime as dt
import logging
import os
from pathlib import Path

from clients import dfo_lines, dfo_projections, health, nhl_client, nhl_stats
from clients.names import normalize_name
from bot.common import NHL_TIME, _safe

logger = logging.getLogger(__name__)

ARCHIVE_DIR = Path("archive")
# After morning skates, when DFO updates the charts; earlier on days whose
# first game starts before then (judgment call).
SNAPSHOT_TIME = dt.time(13, 0)
BEFORE_FIRST_PUCK = dt.timedelta(minutes=30)
# news, news_at: DFO's latest news on an injured player (from 2026-10-13), to fit
# when players come back after the timeline it states (availability.news_back).
COLUMNS = ["date", "team", "name", "id", "group", "slot", "injury", "gtd", "news", "news_at"]
# The archive's README, kept current by the bot (its first write proved the
# deploy key can push, 2026-10-03).
README = """# FantasyNHLAssistantGM-data
Private data archive for FantasyNHLAssistantGM: third-party data, never in the public repo.
Written by the bot's GitHub Actions run; don't edit by hand.

- `dfo_lines/YYYY/DATE.csv`: DailyFaceoff line charts, all 32 teams, once a game day
  (bot/dfo_archive.py); from 2026-10-13 with DFO's latest news on each injured player
- `yahoo_matchup/YYYY/TIME.csv`: every player row of Nico's Yahoo matchup screenshots,
  with Yahoo's week projection, both teams (bot/ingest.archive_matchup)
- `screenshots/YYYY/TIME_MESSAGE_KIND.jpg|png` + `.json`: every screenshot Nico sends, as
  Telegram delivered it, and what the bot read from it (bot/ingest.archive_screenshot)
- `dfo_projections/dfo_UPDATED.json`: DFO's season projections (5v5hockey.com), each version
  as published (bot/dfo_archive.archive_projections); `dfo_Sept_23_2026.json` is the 2026-27
  preseason set the bot's priors blend in (model/projections.PROJECTION_WEIGHT)
- `nhl_stats/REPORT_SEASON_START_END.json.gz`: the NHL's game rows, 20 days a file, once settled:
  the bot restores them from here if its cache is lost (clients/nhl_stats.archive_settled)
"""


def due(now: dt.datetime, games: list, archived: str | None) -> bool:
    date = now.astimezone(NHL_TIME).date()
    if not games or archived == date.isoformat():
        return False
    at = min(dt.datetime.combine(date, SNAPSHOT_TIME, NHL_TIME), games[0].start - BEFORE_FIRST_PUCK)
    return now >= at


def rows(date: dt.date, nhl_players: list[dict]) -> list[dict]:
    """Every team's chart with NHL ids matched by name within the team (blank
    when DFO spells a name the NHL doesn't)."""
    ids = {(p["team"], normalize_name(p["name"])): p["id"] for p in nhl_players}
    out = []
    for team in sorted({p["team"] for p in nhl_players}):
        for r in _safe(dfo_lines.rows, team, default=[]):
            out.append({"date": date.isoformat(), "team": team, "name": r["name"],
                        "id": ids.get((team, normalize_name(r["name"])), ""), "group": r["group"],
                        "slot": r["slot"], "injury": r["injury"] or "", "gtd": int(r["gtd"]),
                        "news": (r.get("news") or "").strip() if r["injury"] else "",
                        "news_at": (r.get("news_at") or "") if r["injury"] else ""})
    return out


def write(date: dt.date, new_rows: list[dict], root: Path) -> Path:
    path = root / "dfo_lines" / str(date.year) / f"{date.isoformat()}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(new_rows)
    return path


def writable(root: Path = ARCHIVE_DIR) -> bool:
    """False when the workflow found it can't push to the checked-out archive
    (ARCHIVE_WRITABLE, from a dry-run push): reported in the run's data check."""
    if (root / ".git").exists() and os.environ.get("ARCHIVE_WRITABLE") == "false":
        health.report("archive", "can't push: its deploy key needs write access "
                                 "(FantasyNHLAssistantGM-data > Settings > Deploy keys)")
        return False
    return True


def archive_projections(root: Path, source: Path | None = None) -> list[Path]:
    """Copy each DFO projection version this run has (clients/dfo_projections.fetch keeps
    one file per "updated" stamp) that the archive lacks. The preseason set is what the
    priors blend in and what PROJECTION_WEIGHT and durability are checked against
    (scripts/check_preseason.py), and DFO keeps no old versions (2026-12-09)."""
    try:
        dfo_projections.fetch()  # cached a day; writes the version's file if it's new here
    except Exception as e:  # noqa: BLE001 - the line charts still get archived
        logger.warning("DFO projections not archived: %s", type(e).__name__)
    copied = []
    for path in sorted((source or dfo_projections.SNAPSHOT_DIR).glob("dfo_*.json")):
        target = root / "dfo_projections" / path.name
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
            copied.append(target)
    return copied


def archive_step(state: dict, now: dt.datetime, dry_run: bool, root: Path = ARCHIVE_DIR) -> None:
    writable(root)
    if not (root / ".git").exists() and not dry_run:
        return  # the private repo isn't checked out here
    readme = root / "README.md"
    if not dry_run and (not readme.exists() or readme.read_text(encoding="utf-8") != README):
        readme.write_text(README, encoding="utf-8")
    if not dry_run:
        archive_projections(root)
        _safe(nhl_stats.archive_settled, root / nhl_stats.ARCHIVE_DIR.name, now.date(), default=[])
    date = now.astimezone(NHL_TIME).date()
    if not due(now, nhl_client.games_on(date), state["dfo_archived"]):
        return
    new_rows = rows(date, nhl_client.current_rosters())
    if dry_run:
        print(f"----- DFO archive: {date}, {len(new_rows)} rows, "
              f"{len({r['team'] for r in new_rows})} teams (not written)")
        return
    if len({r["team"] for r in new_rows}) < 16:  # DFO mostly down: try again next run
        logger.warning("DFO archive for %s: only %d teams, not saved", date, len({r["team"] for r in new_rows}))
        return
    write(date, new_rows, root)
    state["dfo_archived"] = date.isoformat()
