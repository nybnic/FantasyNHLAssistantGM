"""Rest of season: every week left, my current roster vs that week's opponent's, no moves.
Win % as the dashboard's weeks ahead (margin shrunk by MARGIN_REALIZES_AHEAD); playoff weeks
against the 7 strongest other teams, averaged. Prints JSON between ROS-JSON markers.

    python -m scripts.rest_of_season
"""
import datetime as dt, functools, json, math, sys
from bot import common, weekly
from bot.weekly import MY_TEAM
from engine import matchup
from league import roster as roster_mod, teams, weeks
from model import context
from state import gm_state
from config.league import PLAYOFF_WEEKS

now = dt.datetime.now(dt.timezone.utc)
date = common.nhl_date(now)
week = weeks.week_of(date)
state, players, league = gm_state.load(), roster_mod.load(), teams.load()
bc = functools.lru_cache(maxsize=None)(context.build)
opp = common.current_opponent(state, week)
wk = weekly.week_inputs(date, week, players, league, state, bc, opp)

rows = [{"week": week, "opponent": opp, "win": matchup.win_prob(wk.me, wk.them),
         "me": wk.me.expected, "them": wk.them.expected, "me_games": wk.me.player_games,
         "them_games": wk.them.player_games, "me_g": wk.me.goalie_starts_left, "them_g": wk.them.goalie_starts_left,
         "so_far": [wk.me.so_far, wk.them.so_far], "days": len(wk.days), "live": True}]
seeds = sorted((wk.season_strengths or wk.strengths).items(), key=lambda kv: -kv[1][0])
contenders = [t for t, _ in seeds if t != MY_TEAM][:7]
for w in range(week + 1, weeks.LAST_WEEK + 1):
    sched = {d: g for d, g in wk.future.items() if weeks.week_of(d) == w}
    mine = matchup.project(MY_TEAM, players, wk.ctx, sched, wk.lines, wk.starters, True)
    o = common.current_opponent(state, w)
    row = {"week": w, "days": len(sched), "me": mine.expected, "me_games": mine.player_games,
           "me_g": mine.goalie_starts_left, "playoff": w in PLAYOFF_WEEKS}
    if o and teams.players(league, o):
        th = matchup.project(o, teams.players(league, o), wk.ctx, sched, wk.lines, wk.starters, True)
        a = matchup.week_ahead(w, sched, mine, th, o, w - week)
        row |= {"opponent": o, "win": matchup._phi(a.margin / a.sd), "them": th.expected,
                "them_games": th.player_games, "them_g": th.goalie_starts_left}
    else:  # playoffs: vs each of the 7 strongest other teams, averaged
        ps, gs, es, ggs = [], [], [], []
        for t in contenders:
            th = matchup.project(t, teams.players(league, t), wk.ctx, sched, wk.lines, wk.starters, True)
            a = matchup.week_ahead(w, sched, mine, th, t, w - week)
            ps.append(matchup._phi(a.margin / a.sd)); gs.append(th.player_games); es.append(th.expected); ggs.append(th.goalie_starts_left)
        n = len(ps)
        row |= {"opponent": "Top-7 avg", "win": sum(ps) / n, "them": sum(es) / n, "them_games": sum(gs) / n,
                "them_g": sum(ggs) / n}
    rows.append(row)
    print(w, row.get("opponent"), round(row["win"], 3), row["me_games"], row["them_games"], file=sys.stderr)
print("ROS-JSON-START"); print(json.dumps({"date": str(date), "contenders": contenders, "rows": rows})); print("ROS-JSON-END")
