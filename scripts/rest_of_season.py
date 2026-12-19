"""Rest of season: every week left, my current roster vs that week's opponent's,
no moves (the dashboard's Season tab, weekly.rest_of_season). Win % as the weeks
ahead read it (margin shrunk by MARGIN_REALIZES_AHEAD); playoff weeks against
the strongest other teams, averaged.

    python -m scripts.rest_of_season          # a table
    python -m scripts.rest_of_season --json   # then the view as JSON, on one line
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import json

from bot import common, weekly
from league import roster as roster_mod
from league import teams, weeks
from model import context
from state import gm_state


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    date = common.nhl_date(dt.datetime.now(dt.timezone.utc))
    week = weeks.week_of(date)
    state, players, league = gm_state.load(), roster_mod.load(), teams.load()
    opponent = common.current_opponent(state, week)
    wk = weekly.week_inputs(date, week, players, league, state, functools.lru_cache(maxsize=None)(context.build),
                            opponent)
    view = weekly.rest_of_season(state, players, league, week, wk)
    print(f"{'Wk':>3} {'Opponent':<24} {'Win':>5} {'Pts':>13} {'Games':>11}")
    for r in view["rows"]:
        opp = r["opponent"] or ("playoffs (weighted)" if r.get("weighted") else f"top {view['contenders']} (avg)")
        print(f"{r['week']:>3} {opp:<24} {r['win']:>5.0%} {r['points'][0]:>6.0f}-{r['points'][1]:<6.0f} "
              f"{r['games'][0]:>5}-{r['games'][1]:<5g}")
    print(f"Expected wins, regular season: {view['expected_wins']:.1f} of {view['regular_weeks']}; "
          f"favored in {view['favored']}")
    for r in view["rows"]:
        if r.get("opponents"):
            print(f"Week {r['week']}: I play it in {r['playing'] or 0:.0%}; " + ", ".join(
                f"{o['team']} {o['p']:.0%} (win {o['win']:.0%}, games {o['games'][0]}-{o['games'][1]})" for o in r["opponents"]))
    if args.json:
        print(json.dumps(view, ensure_ascii=False))


if __name__ == "__main__":
    main()
