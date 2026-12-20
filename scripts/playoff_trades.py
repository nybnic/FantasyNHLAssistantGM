"""Playoff-schedule swaps on today's rosters: equal value now, more games in weeks 24-26.

    python -m scripts.playoff_trades            # the swaps, each valued in points and in the prize pool

`engine/trade.playoff_swaps` finds 1-for-1 skater trades at about equal value whose incoming
player's team plays 2+ more games in the fantasy playoffs, which the other manager wouldn't see
as a loss; each is valued in full over the next 6 weeks and the playoff weeks. Here each is also
read in the prize pool (`season.prize_change`: the regular-season change every week left, the
playoff change each playoff week, on the same simulated seasons as the season odds), with the
latest strengths and standings (site/data.json, state).
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from bot import common
from bot.common import NHL_TIME, free_agents
from bot.daily import add_price
from clients import nhl_client
from config.league import MY_TEAM, PLAYOFF_WEEKS
from engine import season, trade
from league import draft, teams, weeks
from league import roster as roster_mod
from model import context
from state import gm_state


def main() -> None:
    state = gm_state.load()
    players = roster_mod.load()
    league = teams.load()
    date = dt.datetime.now(dt.timezone.utc).astimezone(NHL_TIME).date()
    week = weeks.week_of(date)
    others = {t: teams.players(league, t) for t in league["teams"] if t != MY_TEAM}
    schedule = {d: nhl_client.games_on(d) for d in trade.horizon(date) if weeks.week_of(d)}
    playoffs = {d: nhl_client.games_on(d) for w in PLAYOFF_WEEKS for d in weeks.days(w)}
    lines = common.team_lines(nhl_client.current_teams(), state, date)
    ctx = context.build(date)
    swaps = trade.playoff_swaps(players, others, free_agents(players, league), ctx, schedule, playoffs, lines,
                                draft.rounds(), add_price())
    header = json.loads(Path("site/data.json").read_text(encoding="utf-8"))["header"]["season"]
    strengths = {t: tuple(v) for t, v in header["strengths"].items()}
    standings = (state.get("standings") or {}).get("teams")
    print(f"Week {week}: {len(swaps)} swaps (value within {trade.SWAP_VALUE} a game, {trade.SWAP_GAMES}+ playoff games)")
    print("  pts a week: next 6 weeks / playoff weeks (you; them); pool: my expected share of the prize, in points")
    for s in swaps:
        worth = season.prize_change(strengths, MY_TEAM, week, 0.5, s["me"], (s["me_playoffs"],) * len(PLAYOFF_WEEKS),
                                    standings)
        print(f"  {s['give']} ({s['give_team']}, {s['give_value']:.2f} a game, {s['give_games']} playoff games) for "
              f"{s['get']} ({s['get_team']}, {s['get_value']:.2f}, {s['get_games']}) from {s['partner']}: "
              f"{s['me']:+.1f} / {s['me_playoffs']:+.1f} ({s['them']:+.1f} / {s['them_playoffs']:+.1f}); "
              f"pool {100 * worth['prize']:+.2f}, title {100 * worth['title']:+.1f}%, playoffs {100 * worth['playoffs']:+.1f}%")


if __name__ == "__main__":
    main()
